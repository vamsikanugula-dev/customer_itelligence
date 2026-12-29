"""U4 tests: B-cubed, fail-closed threshold, correlated fields, merge undo."""

from uuid import uuid4

from conftest import APP_URL, NOW
from memory import (
    AccountRepo,
    Database,
    IdentityDecisionRepo,
    IdentityLinkRepo,
    PersonRepo,
    RawItemRepo,
    tenant_tx,
)
from memory.claims import ClaimsRepo
from memory.identity_clusters import (
    b_cubed,
    choose_auto_link_threshold,
    evaluate_identity_clusters,
    one_sided_lower_bound,
)
from memory.identity_policy import account_fuzzy_score
from memory.identity_service import IdentityService


def test_b_cubed_perfect_and_imperfect():
    truth = {"m1": "c1", "m2": "c1", "m3": "c2"}
    perfect = b_cubed(dict(truth), truth)
    assert perfect["b_cubed_precision"] == 1.0
    assert perfect["b_cubed_recall"] == 1.0
    merged = b_cubed({"m1": "c1", "m2": "c1", "m3": "c1"}, truth)
    assert merged["b_cubed_precision"] < 1.0
    assert merged["b_cubed_recall"] == 1.0
    predicted = {"m1": "c1", "m2": "c1", "m3": "c2", "extra": "c1"}
    scores = b_cubed(predicted, truth)
    assert scores["b_cubed_precision"] == 1.0
    assert "extra" in predicted
    assert "__unpredicted__" not in " ".join(predicted.values())


def test_worked_check_sample_size_boundaries():
    assert one_sided_lower_bound(149, 149) >= 0.98
    assert one_sided_lower_bound(148, 148) < 0.98
    assert one_sided_lower_bound(235, 236) >= 0.98
    assert one_sided_lower_bound(234, 236) < 0.98
    assert one_sided_lower_bound(311, 313) >= 0.98
    assert one_sided_lower_bound(310, 313) < 0.98


def test_identity_threshold_fails_closed_when_goldset_small():
    links = [{"confidence": 0.99, "correct": True} for _ in range(10)]
    decision = choose_auto_link_threshold(links)
    assert decision.auto_link_enabled is False
    assert decision.threshold is None
    assert "insufficient identity gold set" in decision.reason


def test_identity_threshold_fails_closed_on_low_precision():
    links = [{"confidence": 0.9, "correct": True} for _ in range(320)]
    links += [{"confidence": 0.9, "correct": False} for _ in range(30)]
    decision = choose_auto_link_threshold(links)
    assert decision.auto_link_enabled is False
    assert "route all non-exact matches to review" in decision.reason


def test_identity_threshold_enabled_with_enough_precise_labels():
    links = [{"confidence": 0.99, "correct": True} for _ in range(320)]
    links += [{"confidence": 0.5, "correct": False} for _ in range(50)]
    decision = choose_auto_link_threshold(links)
    assert decision.auto_link_enabled is True
    assert decision.threshold == 0.99
    assert decision.precision_lower >= 0.98
    two_qualifying = [{"confidence": 0.95, "correct": True} for _ in range(320)]
    two_qualifying += [{"confidence": 0.99, "correct": True} for _ in range(320)]
    lowest = choose_auto_link_threshold(two_qualifying)
    assert lowest.auto_link_enabled is True
    assert lowest.threshold == 0.95


def test_correlated_fields_are_one_composite_comparison():
    both = account_fuzzy_score(name_score=1.0, domain_match=True, has_domain=True)
    name_only = account_fuzzy_score(name_score=1.0, domain_match=False, has_domain=True)
    # One composite score, never exceeds 1.0 (no additive double counting).
    assert both == 1.0
    assert name_only < both
    assert 0.0 <= name_only <= 1.0


def test_identity_cluster_report_flags_insufficient(tmp_path):
    dataset = tmp_path / "clusters.jsonl"
    dataset.write_text(
        '{"cluster_id":"c1","truth":{"m1":"a1","m2":"a1"},'
        '"predicted":{"m1":"a1","m2":"a1"}}\n',
        encoding="utf-8",
    )
    report = evaluate_identity_clusters(dataset)
    assert report["insufficient_gold_set"] is True
    assert report["gates"]["sample_size"] is False
    assert report["gates"]["entity_disjoint"] is True
    assert report["auto_link_disabled"] is True


def test_identity_cluster_gate_checks_entity_disjoint(tmp_path):
    dataset = tmp_path / "clusters.jsonl"
    dataset.write_text(
        '{"cluster_id":"c1","truth":{"m1":"a1"},'
        '"predicted":{"m1":"a1"}}\n'
        '{"cluster_id":"c2","truth":{"m2":"a1"},'
        '"predicted":{"m2":"a1"}}\n',
        encoding="utf-8",
    )
    report = evaluate_identity_clusters(dataset)
    assert report["entity_disjoint"] is False
    assert report["gates"]["entity_disjoint"] is False


def test_merge_and_undo_round_trip_restores_claims_and_links(admin):
    database = Database(APP_URL)
    tid = uuid4()
    admin.execute("INSERT INTO tenants (id,name) VALUES (%s,'merge-undo')", (tid,))
    try:
        with tenant_tx(database, tid) as c:
            source = AccountRepo(c, tid).upsert_by_crm_id("merge-src", "Source Co")
            target = AccountRepo(c, tid).upsert_by_crm_id("merge-tgt", "Target Co")
            PersonRepo(c, tid).create(source["id"], "P", "p@source.com")
            raw, _ = RawItemRepo(c, tid).register("ticket", "m-1", "h", "s3://x", NOW)
            ClaimsRepo(c, tid).insert(
                raw_item_id=raw["id"],
                claim_type="pain",
                statement="source claim",
                spans=[{"segment_id": "seg-1", "quote": "q"}],
                account_id=source["id"],
            )
        evidence_id = admin.execute(
            """INSERT INTO evidence (
                tenant_id, raw_item_id, source_type, occurred_at, quote,
                quote_span, extraction_version
            ) VALUES (%s,%s,'ticket',%s,'q','[0,1)','v1') RETURNING id""",
            (tid, raw["id"], NOW),
        ).fetchone()[0]
        with tenant_tx(database, tid) as c:
            d = IdentityDecisionRepo(c, tid).record_decision(
                evidence_id=evidence_id,
                entity_type="account",
                method="manual",
                outcome="linked",
                confidence=0.9,
                rationale={},
                resolver_version="v1",
            )
            IdentityLinkRepo(c, tid).create_link(
                evidence_id=evidence_id,
                decision_id=d["id"],
                confidence=0.9,
                account_id=source["id"],
            )

        service = IdentityService(database)
        event = service.merge_accounts(
            tid, source["id"], target["id"], "duplicate", None
        )
        assert event["operation"] == "merge"
        with tenant_tx(database, tid) as c:
            row = c.execute(
                "SELECT account_id FROM claims WHERE tenant_id=%s", (tid,)
            ).fetchone()
            assert row["account_id"] == target["id"]
            link = c.execute(
                "SELECT account_id FROM identity_links WHERE tenant_id=%s "
                "AND valid_to IS NULL",
                (tid,),
            ).fetchone()
            assert link["account_id"] == target["id"]
            assert (
                c.execute(
                    "SELECT account_id FROM persons WHERE tenant_id=%s", (tid,)
                ).fetchone()["account_id"]
                == target["id"]
            )

        reversal = service.undo_account_merge(tid, event["id"], "oops", None)
        assert reversal["operation"] == "split"
        again = service.undo_account_merge(tid, event["id"], "oops", None)
        assert again["id"] == reversal["id"]

        with tenant_tx(database, tid) as c:
            assert (
                c.execute(
                    "SELECT account_id FROM claims WHERE tenant_id=%s", (tid,)
                ).fetchone()["account_id"]
                == source["id"]
            )
            assert (
                c.execute(
                    "SELECT account_id FROM identity_links WHERE tenant_id=%s "
                    "AND valid_to IS NULL",
                    (tid,),
                ).fetchone()["account_id"]
                == source["id"]
            )
            assert (
                c.execute(
                    "SELECT account_id FROM persons WHERE tenant_id=%s", (tid,)
                ).fetchone()["account_id"]
                == source["id"]
            )
            assert (
                c.execute(
                    "SELECT archived_at FROM accounts WHERE tenant_id=%s AND id=%s",
                    (tid, source["id"]),
                ).fetchone()["archived_at"]
                is None
            )
            assert (
                c.execute(
                    "SELECT count(*) FROM identity_merge_events WHERE tenant_id=%s "
                    "AND reversed_at IS NOT NULL",
                    (tid,),
                ).fetchone()["count"]
                == 1
            )
    finally:
        admin.execute("SET app.deletion_mode = 'on'")
        for table in (
            "audit_log",
            "identity_merge_events",
            "identity_links",
            "identity_resolution_decisions",
            "claims",
            "evidence",
            "persons",
            "raw_items",
            "accounts",
        ):
            admin.execute(f"DELETE FROM {table} WHERE tenant_id=%s", (tid,))
        admin.execute("DELETE FROM tenants WHERE id=%s", (tid,))
        admin.execute("RESET app.deletion_mode")
        database.close()
