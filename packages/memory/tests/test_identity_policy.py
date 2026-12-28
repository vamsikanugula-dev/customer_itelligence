from dataclasses import FrozenInstanceError

import pytest
from memory.identity_policy import (
    AUTO_LINK_TARGET_PRECISION,
    IdentityPolicy,
    account_fuzzy_score,
)


def test_policy_allows_only_deterministic_exact_signals():
    policy = IdentityPolicy()

    assert policy.auto_link_allowed(
        method="deterministic",
        confidence=1.0,
        signal="exact_crm_id",
    )
    assert policy.auto_link_allowed(
        method="deterministic",
        confidence=0.85,
        signal="exact_person_alias",
    )
    assert not policy.auto_link_allowed(
        method="deterministic",
        confidence=0.84,
        signal="exact_person_alias",
    )
    assert not policy.auto_link_allowed(
        method="deterministic",
        confidence=1.0,
        signal="co_occurrence_person_account",
    )
    assert not policy.auto_link_allowed(
        method="fuzzy",
        confidence=1.0,
        signal="name_similarity",
    )
    assert not policy.auto_link_allowed(
        method="manual",
        confidence=1.0,
        signal="exact_crm_id",
    )


def test_policy_never_auto_links_on_llm_confidence_alone():
    policy = IdentityPolicy()

    assert not policy.auto_link_allowed(
        method="llm",
        confidence=1.0,
        signal="exact_crm_id",
    )

    explanation = policy.explain(
        method="llm",
        confidence=1.0,
        signal=None,
    )

    assert explanation["allowed"] is False
    assert explanation["llm_auto_link_allowed"] is False
    assert explanation["target_auto_link_precision"] == (AUTO_LINK_TARGET_PRECISION)


def test_policy_validates_confidence_and_threshold():
    with pytest.raises(ValueError):
        IdentityPolicy(auto_link_min_confidence=1.5)

    with pytest.raises(ValueError):
        IdentityPolicy(auto_link_signals=frozenset())

    policy = IdentityPolicy()
    with pytest.raises(ValueError):
        policy.auto_link_allowed(
            method="deterministic",
            confidence=1.2,
            signal="exact_crm_id",
        )


def test_account_fuzzy_score_is_explainable():
    assert (
        account_fuzzy_score(
            name_score=1.0,
            domain_match=False,
            has_domain=False,
        )
        == 1.0
    )
    assert (
        account_fuzzy_score(
            name_score=1.0,
            domain_match=True,
            has_domain=True,
        )
        == 1.0
    )
    assert (
        account_fuzzy_score(
            name_score=0.8,
            domain_match=False,
            has_domain=True,
        )
        == 0.52
    )

    with pytest.raises(ValueError):
        account_fuzzy_score(
            name_score=1.1,
            domain_match=False,
            has_domain=False,
        )


def test_policy_is_immutable():
    policy = IdentityPolicy()

    with pytest.raises(FrozenInstanceError):
        policy.auto_link_min_confidence = 0.1  # type: ignore[misc]
