"""Generate deterministic Task 7 gold-set fixtures (synthetic, versioned).

Run:
    python scripts/generate_ticket_gold_dataset.py
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TICKET_DIR = ROOT / "packages" / "evals" / "datasets" / "tickets"
REDACTION_DIR = ROOT / "packages" / "evals" / "datasets" / "redaction"

SOURCES = ("zendesk", "intercom", "csv")


def _standard_templates(index: int) -> tuple[str, str, str, str]:
    n = (index % 9) + 1
    variant = index % 9
    if variant == 0:
        return (
            f"Customer cannot export report {n} to CSV for team {index}.",
            "pain",
            "happened",
            "Support request",
        )
    if variant == 1:
        return (
            f"The dashboard takes {10 + n} seconds to load for workspace {index}.",
            "impact",
            "happened",
            "Dashboard performance",
        )
    if variant == 2:
        return (
            f"Please add bulk edit for invoices {n} in workspace {index}.",
            "requested_solution",
            "happened",
            "Feature request",
        )
    if variant == 3:
        return (
            f"We want to automate weekly reports for team {index}.",
            "goal",
            "happens_repeatedly",
            "Reporting goal",
        )
    if variant == 4:
        return (
            f"We love the new dashboard layout in workspace {index}.",
            "praise",
            "happened",
            "Customer feedback",
        )
    if variant == 5:
        return (
            f"We plan to cancel plan {n} next month for team {index}.",
            "churn_intent",
            "happened",
            "Renewal feedback",
        )
    if variant == 6:
        return (
            f"We are switching to competitor Acme for project {index}.",
            "competitor",
            "happened",
            "Competitor mention",
        )
    if variant == 7:
        return (
            f"As a workaround we manually copy data for report {n}.",
            "workaround",
            "happened",
            "Support ticket",
        )
    return (
        f"The sync fails every day for report {n} in workspace {index}.",
        "frequency",
        "happens_repeatedly",
        "Sync reliability",
    )


def _item(
    index: int,
    text: str,
    *,
    relevance: str,
    claim: dict[str, object] | None,
    source: str,
    category: str,
    human_support: str,
    annotators: tuple[str, str] | None = None,
) -> dict[str, object]:
    metadata: dict[str, object] = {
        "source": source,
        "category": category,
        "label_version": "v1",
        "human_support": human_support,
        "synthetic": True,
    }
    if annotators is not None:
        metadata["annotator_a"], metadata["annotator_b"] = annotators
    claims = [claim] if claim is not None else []
    return {
        "id": f"ticket-{index:04d}",
        "task": "extraction",
        "input": {
            "text": text,
            "segment_id": f"seg-{index:04d}",
            "subject": category,
            "author_role": "customer",
            "source": source,
        },
        "expected": {
            "relevance": relevance,
            "support_status": human_support,
            "claims": claims,
        },
        "metadata": metadata,
    }


def generate_tickets() -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    index = 0
    # 440 fully supported planted claims.
    for item_index in range(440):
        text, claim_type, modality, subject = _standard_templates(item_index)
        # Rotate source between complete template cycles so every claim type
        # appears under every source.
        source = SOURCES[(item_index + item_index // 9) % len(SOURCES)]
        claim = {
            "claim_type": claim_type,
            "statement": text,
            "asserted_by": "customer",
            "polarity": "affirmed",
            "modality": modality,
            "quote": text,
            "support_status": "supported",
        }
        rows.append(
            _item(
                index,
                text,
                relevance="feedback",
                claim=claim,
                source=source,
                category=subject,
                human_support="supported",
            )
        )
        index += 1
    # 24 partially supported claims: quote covers only the first clause.
    for partial_index in range(24):
        n = (partial_index % 9) + 1
        first_clause = f"Customer cannot export report {n} to CSV"
        text = f"{first_clause}; it also deletes archived customer data."
        source = SOURCES[partial_index % len(SOURCES)]
        claim = {
            "claim_type": "pain",
            "statement": text,
            "asserted_by": "customer",
            "polarity": "affirmed",
            "modality": "happened",
            "quote": first_clause,
            "support_status": "partial",
        }
        rows.append(
            _item(
                index,
                text,
                relevance="feedback",
                claim=claim,
                source=source,
                category="partial_support",
                human_support="partial",
            )
        )
        index += 1
    # 36 noise items.
    noise_texts = (
        "Out of office: I will reply when I return.",
        "Automatic reply: your message was received.",
        "Unsubscribe from our newsletter here.",
        "This is spam and should be ignored.",
    )
    for noise_index in range(36):
        text = noise_texts[noise_index % len(noise_texts)]
        source = SOURCES[noise_index % len(SOURCES)]
        rows.append(
            _item(
                index,
                text,
                relevance="noise",
                claim=None,
                source=source,
                category="noise",
                human_support="unsupported",
            )
        )
        index += 1
    # Balanced double-labelling on 40 items: 30 supported + 10 partial,
    # with 2 discordant pairs so kappa is meaningful.
    for row_index in range(30):
        rows[row_index]["metadata"]["annotator_a"] = "supported"  # type: ignore[index]
        rows[row_index]["metadata"]["annotator_b"] = "supported"  # type: ignore[index]
    for offset, row_index in enumerate(range(440, 448)):
        rows[row_index]["metadata"]["annotator_a"] = "partial"  # type: ignore[index]
        rows[row_index]["metadata"]["annotator_b"] = "partial"  # type: ignore[index]
        del offset
    for row_index, pair in (
        (448, ("supported", "partial")),
        (449, ("partial", "supported")),
    ):
        rows[row_index]["metadata"]["annotator_a"] = pair[0]  # type: ignore[index]
        rows[row_index]["metadata"]["annotator_b"] = pair[1]  # type: ignore[index]
    assert len(rows) == 500
    return rows


def generate_redaction() -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for index in range(200):
        variant = index % 5
        if variant == 0:
            original = f"Email user{index}@example.com for ticket {index}."
            expected = f"Email [REDACTED_EMAIL] for ticket {index}."
        elif variant == 1:
            original = f"Call 555-123-{1000 + index % 9000} about ticket {index}."
            expected = f"Call [REDACTED_PHONE] about ticket {index}."
        elif variant == 2:
            original = f"SSN 123-45-{1000 + index % 9000} belongs to ticket {index}."
            expected = f"SSN [REDACTED_SSN] belongs to ticket {index}."
        elif variant == 3:
            original = f"Server 192.168.1.{index % 250 + 1} logged ticket {index}."
            expected = f"Server [REDACTED_IP] logged ticket {index}."
        else:
            original = f"Clean ticket {index} has no PII."
            expected = original
        rows.append(
            {"id": f"redaction-{index:04d}", "text": original, "expected": expected}
        )
    assert len(rows) == 200
    return rows


def main() -> int:
    TICKET_DIR.mkdir(parents=True, exist_ok=True)
    REDACTION_DIR.mkdir(parents=True, exist_ok=True)
    tickets = generate_tickets()
    (TICKET_DIR / "v1.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in tickets) + "\n",
        encoding="utf-8",
    )
    (TICKET_DIR / "manifest.json").write_text(
        json.dumps(
            {
                "version": "v1",
                "description": "Synthetic Task 7 support ticket gold set",
                "label_date": date.today().isoformat(),
                "normalisation_policy_version": "nfkc_ws_punct_v1",
                "count": len(tickets),
                "items_file": "v1.jsonl",
                "synthetic": True,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    redaction = generate_redaction()
    (REDACTION_DIR / "v1.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in redaction) + "\n",
        encoding="utf-8",
    )
    (REDACTION_DIR / "manifest.json").write_text(
        json.dumps(
            {
                "version": "v1",
                "description": "Synthetic 200-item redaction gold set",
                "label_date": date.today().isoformat(),
                "normalisation_policy_version": "nfkc_ws_punct_v1",
                "count": len(redaction),
                "items_file": "v1.jsonl",
                "synthetic": True,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"Wrote {len(tickets)} ticket items and {len(redaction)} redaction items.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
