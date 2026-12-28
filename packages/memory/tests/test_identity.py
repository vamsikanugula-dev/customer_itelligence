from types import SimpleNamespace

import pytest
from memory.identity import (
    IdentityResolver,
    email_domain,
    fuzzy_account_candidates,
    fuzzy_person_candidates,
    is_public_email_domain,
    name_similarity,
    normalize_email,
    normalize_name,
)


def test_normalize_email():
    assert normalize_email("  Alice@Example.COM ") == "alice@example.com"


def test_email_domain():
    assert email_domain("alice@example.com") == "example.com"
    assert email_domain("invalid-email") is None


def test_public_email_domain():
    assert is_public_email_domain("GMAIL.COM")
    assert not is_public_email_domain("example.com")


def test_normalize_name():
    assert normalize_name("  Acme, Inc.  ") == "acme inc"


def test_name_similarity():
    assert name_similarity("Acme Inc.", "acme inc") == 1.0
    assert name_similarity("", "Acme") == 0.0


def test_fuzzy_account_candidates():
    accounts = [
        {"id": "1", "name": "Acme Corporation", "domain": "acme.com"},
        {"id": "2", "name": "Other Company", "domain": "other.com"},
    ]

    matches = fuzzy_account_candidates(
        "Acme Corporation",
        "acme.com",
        accounts,
    )

    assert len(matches) == 1
    assert matches[0].entity_id == "1"
    assert matches[0].method == "fuzzy"


def test_fuzzy_account_candidates_public_domain_matches_by_name():
    accounts = [
        {"id": "1", "name": "Acme Corporation", "domain": "gmail.com"},
    ]

    matches = fuzzy_account_candidates(
        "Acme Corporation",
        "gmail.com",
        accounts,
    )

    assert len(matches) == 1
    assert matches[0].entity_id == "1"
    assert matches[0].confidence == 1.0


def test_fuzzy_person_candidates():
    persons = [
        {"id": "1", "name": "Alice Johnson"},
        {"id": "2", "name": "Bob Smith"},
    ]

    matches = fuzzy_person_candidates("Alice Johnson", persons)

    assert len(matches) == 1
    assert matches[0].entity_id == "1"
    assert matches[0].method == "fuzzy"


def test_resolve_account_by_unique_email_domain():
    accounts = [
        {"id": "1", "name": "Acme", "domain": "acme.com"},
    ]
    account_repo = SimpleNamespace(
        find_by_domain=lambda domain: accounts,
    )
    resolver = IdentityResolver(account_repo, object())

    match = resolver.resolve_account_by_email_domain("alice@acme.com")

    assert match is not None
    assert match.entity_id == "1"
    assert match.entity_type == "account"
    assert match.method == "deterministic"
    assert match.confidence == 1.0


def test_resolve_account_rejects_public_email_domain():
    account_repo = SimpleNamespace(
        find_by_domain=lambda domain: [
            {"id": "1", "name": "Acme", "domain": domain},
        ],
    )
    resolver = IdentityResolver(account_repo, object())

    match = resolver.resolve_account_by_email_domain("alice@gmail.com")

    assert match is None


def test_resolve_account_rejects_ambiguous_email_domain():
    accounts = [
        {"id": "1", "name": "Acme"},
        {"id": "2", "name": "Acme Subsidiary"},
    ]
    account_repo = SimpleNamespace(
        find_by_domain=lambda domain: accounts,
    )
    resolver = IdentityResolver(account_repo, object())

    match = resolver.resolve_account_by_email_domain("alice@acme.com")

    assert match is None


def test_resolve_account_rejects_invalid_email():
    account_repo = SimpleNamespace(
        find_by_domain=lambda domain: pytest.fail("Repository should not be queried"),
    )
    resolver = IdentityResolver(account_repo, object())

    assert resolver.resolve_account_by_email_domain("invalid-email") is None


def test_resolve_account_by_crm_id_rejects_archived_account():
    account_repo = SimpleNamespace(
        get_by_crm_id=lambda crm_id: {
            "id": "1",
            "crm_id": crm_id,
            "archived_at": "2026-01-01T00:00:00Z",
        },
    )
    resolver = IdentityResolver(account_repo, object())

    assert resolver.resolve_account_by_crm_id("crm-1") is None


def test_resolve_account_rejects_unknown_email_domain():
    account_repo = SimpleNamespace(find_by_domain=lambda domain: [])
    resolver = IdentityResolver(account_repo, object())

    assert resolver.resolve_account_by_email_domain("alice@unknown.com") is None
