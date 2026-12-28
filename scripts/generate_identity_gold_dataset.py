"""Generate the synthetic identity-resolution gold dataset (v1)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "packages" / "evals" / "datasets" / "identity" / "v1.jsonl"


def example(
    example_id: str,
    category: str,
    input_data: dict[str, Any],
    expected: dict[str, Any],
) -> dict[str, Any]:
    return {
        "id": example_id,
        "task": "identity",
        "input": input_data,
        "expected": expected,
        "metadata": {
            "source": "synthetic",
            "label_version": "v1",
            "category": category,
        },
    }


def build_examples() -> list[dict[str, Any]]:
    examples: list[dict[str, Any]] = []

    for index in range(12):
        account_id = f"acct-crm-{index:03d}"
        crm_id = f"crm-acct-{index:03d}"
        name = f"CRM Company {index:03d}"
        examples.append(
            example(
                f"id-account-crm-exact-{index:03d}",
                "account_crm_exact",
                {
                    "entity_type": "account",
                    "evidence": {"crm_id": crm_id, "name": name},
                    "accounts": [
                        {
                            "id": account_id,
                            "crm_id": crm_id,
                            "name": name,
                            "domain": f"crm{index:03d}.example",
                        }
                    ],
                    "persons": [],
                },
                {
                    "outcome": "linked",
                    "entity_type": "account",
                    "entity_id": account_id,
                    "auto_link": True,
                },
            )
        )

    for index in range(12):
        account_id = f"acct-domain-{index:03d}"
        domain = f"domain{index:03d}.example"
        name = f"Domain Company {index:03d}"
        examples.append(
            example(
                f"id-account-domain-unique-{index:03d}",
                "account_domain_unique",
                {
                    "entity_type": "account",
                    "evidence": {
                        "email": f"user@domain{index:03d}.example",
                        "name": name,
                    },
                    "accounts": [
                        {
                            "id": account_id,
                            "crm_id": f"crm-domain-{index:03d}",
                            "name": name,
                            "domain": domain,
                        }
                    ],
                    "persons": [],
                },
                {
                    "outcome": "linked",
                    "entity_type": "account",
                    "entity_id": account_id,
                    "auto_link": True,
                },
            )
        )

    for index in range(10):
        domain = f"ambiguous{index:03d}.example"
        first_id = f"acct-ambiguous-{index:03d}-a"
        second_id = f"acct-ambiguous-{index:03d}-b"
        first_name = f"Ambiguous {index:03d} Ltd"
        second_name = f"Ambiguous {index:03d} Group"
        examples.append(
            example(
                f"id-account-domain-ambiguous-{index:03d}",
                "account_domain_ambiguous",
                {
                    "entity_type": "account",
                    "evidence": {
                        "email": f"user@ambiguous{index:03d}.example",
                        "name": first_name,
                    },
                    "accounts": [
                        {
                            "id": first_id,
                            "crm_id": f"crm-amb-a-{index:03d}",
                            "name": first_name,
                            "domain": domain,
                        },
                        {
                            "id": second_id,
                            "crm_id": f"crm-amb-b-{index:03d}",
                            "name": second_name,
                            "domain": domain,
                        },
                    ],
                    "persons": [],
                },
                {
                    "outcome": "review",
                    "entity_type": "account",
                    "entity_id": first_id,
                    "auto_link": False,
                },
            )
        )

    for index in range(14):
        account_id = f"acct-fuzzy-{index:03d}"
        name = f"Northwind {index:03d} Trading Company"
        examples.append(
            example(
                f"id-account-fuzzy-name-{index:03d}",
                "account_fuzzy_name",
                {
                    "entity_type": "account",
                    "evidence": {"name": f"Northwind {index:03d} Tradng Company"},
                    "accounts": [
                        {
                            "id": account_id,
                            "crm_id": f"crm-fuzzy-{index:03d}",
                            "name": name,
                            "domain": f"northwind{index:03d}.example",
                        }
                    ],
                    "persons": [],
                },
                {
                    "outcome": "review",
                    "entity_type": "account",
                    "entity_id": account_id,
                    "auto_link": False,
                },
            )
        )

    for index in range(10):
        name = f"Unknown CRM Company {index:03d}"
        examples.append(
            example(
                f"id-account-unknown-crm-{index:03d}",
                "account_unknown_crm_with_name",
                {
                    "entity_type": "account",
                    "evidence": {
                        "crm_id": f"missing-crm-{index:03d}",
                        "name": name,
                    },
                    "accounts": [
                        {
                            "id": f"acct-unknown-crm-{index:03d}",
                            "crm_id": f"crm-unkcrm-{index:03d}",
                            "name": name,
                            "domain": f"unkcrm{index:03d}.example",
                        }
                    ],
                    "persons": [],
                },
                {
                    "outcome": "review",
                    "entity_type": "account",
                    "entity_id": None,
                    "auto_link": False,
                },
            )
        )

    for index in range(8):
        examples.append(
            example(
                f"id-account-public-email-{index:03d}",
                "account_public_email",
                {
                    "entity_type": "account",
                    "evidence": {"email": f"person{index:03d}@gmail.com"},
                    "accounts": [
                        {
                            "id": f"acct-public-{index:03d}",
                            "crm_id": f"crm-public-{index:03d}",
                            "name": f"Public Domain Company {index:03d}",
                            "domain": f"public{index:03d}.example",
                        }
                    ],
                    "persons": [],
                },
                {
                    "outcome": "review",
                    "entity_type": "account",
                    "entity_id": None,
                    "auto_link": False,
                },
            )
        )

    for index in range(8):
        examples.append(
            example(
                f"id-account-unknown-domain-{index:03d}",
                "account_unknown_domain",
                {
                    "entity_type": "account",
                    "evidence": {"email": f"user@unknown{index:03d}.example"},
                    "accounts": [
                        {
                            "id": f"acct-unknown-domain-{index:03d}",
                            "crm_id": f"crm-unkdom-{index:03d}",
                            "name": f"Unknown Domain Company {index:03d}",
                            "domain": f"known{index:03d}.example",
                        }
                    ],
                    "persons": [],
                },
                {
                    "outcome": "review",
                    "entity_type": "account",
                    "entity_id": None,
                    "auto_link": False,
                },
            )
        )

    for index in range(6):
        account_id = f"acct-cooccurrence-{index:03d}"
        person_id = f"person-cooccurrence-{index:03d}"
        email = f"contact{index:03d}@gmail.com"
        account_name = f"Cooccurrence Company {index:03d}"
        examples.append(
            example(
                f"id-account-cooccurrence-{index:03d}",
                "account_cooccurrence",
                {
                    "entity_type": "account",
                    "evidence": {
                        "email": email,
                        "name": account_name,
                    },
                    "accounts": [
                        {
                            "id": account_id,
                            "crm_id": f"crm-co-{index:03d}",
                            "name": account_name,
                            "domain": f"cooccurrence{index:03d}.example",
                        }
                    ],
                    "persons": [
                        {
                            "id": person_id,
                            "name": f"Contact {index:03d}",
                            "email": email,
                            "role": "Champion",
                            "account_id": account_id,
                            "aliases": [],
                        }
                    ],
                },
                {
                    "outcome": "review",
                    "entity_type": "account",
                    "entity_id": account_id,
                    "auto_link": False,
                },
            )
        )

    for index in range(12):
        person_id = f"person-email-{index:03d}"
        email = f"person{index:03d}@exact{index:03d}.example"
        examples.append(
            example(
                f"id-person-email-exact-{index:03d}",
                "person_email_exact",
                {
                    "entity_type": "person",
                    "evidence": {"email": email.upper()},
                    "accounts": [],
                    "persons": [
                        {
                            "id": person_id,
                            "name": f"Person Email {index:03d}",
                            "email": email,
                            "role": "Buyer",
                            "aliases": [],
                        }
                    ],
                },
                {
                    "outcome": "linked",
                    "entity_type": "person",
                    "entity_id": person_id,
                    "auto_link": True,
                },
            )
        )

    for index in range(10):
        person_id = f"person-alias-{index:03d}"
        examples.append(
            example(
                f"id-person-alias-exact-{index:03d}",
                "person_alias_exact",
                {
                    "entity_type": "person",
                    "evidence": {
                        "alias_type": "previous_name",
                        "alias_value": f"Old Name {index:03d}",
                    },
                    "accounts": [],
                    "persons": [
                        {
                            "id": person_id,
                            "name": f"Person Alias {index:03d}",
                            "email": f"palias{index:03d}@example.com",
                            "role": "Buyer",
                            "aliases": [
                                {
                                    "alias_type": "previous_name",
                                    "alias_value": f"Old Name {index:03d}",
                                    "confidence": 0.95,
                                }
                            ],
                        }
                    ],
                },
                {
                    "outcome": "linked",
                    "entity_type": "person",
                    "entity_id": person_id,
                    "auto_link": True,
                },
            )
        )

    for index in range(6):
        person_id = f"person-low-{index:03d}"
        examples.append(
            example(
                f"id-person-alias-low-{index:03d}",
                "person_alias_low_confidence",
                {
                    "entity_type": "person",
                    "evidence": {
                        "alias_type": "previous_name",
                        "alias_value": f"Low Alias {index:03d}",
                    },
                    "accounts": [],
                    "persons": [
                        {
                            "id": person_id,
                            "name": f"Person Low {index:03d}",
                            "email": f"plow{index:03d}@example.com",
                            "role": "Buyer",
                            "aliases": [
                                {
                                    "alias_type": "previous_name",
                                    "alias_value": f"Low Alias {index:03d}",
                                    "confidence": 0.60,
                                }
                            ],
                        }
                    ],
                },
                {
                    "outcome": "review",
                    "entity_type": "person",
                    "entity_id": None,
                    "auto_link": False,
                },
            )
        )

    for index in range(14):
        person_id = f"person-fuzzy-{index:03d}"
        examples.append(
            example(
                f"id-person-fuzzy-name-{index:03d}",
                "person_fuzzy_name",
                {
                    "entity_type": "person",
                    "evidence": {"name": f"Alicia {index:03d} Johnson"},
                    "accounts": [],
                    "persons": [
                        {
                            "id": person_id,
                            "name": f"Alice {index:03d} Johnson",
                            "email": f"alice{index:03d}@example.com",
                            "role": "Buyer",
                            "aliases": [],
                        }
                    ],
                },
                {
                    "outcome": "review",
                    "entity_type": "person",
                    "entity_id": person_id,
                    "auto_link": False,
                },
            )
        )

    return examples


def main() -> None:
    examples = build_examples()
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT.open("w", encoding="utf-8", newline="\n") as file:
        for item in examples:
            file.write(json.dumps(item, separators=(",", ":"), ensure_ascii=False))
            file.write("\n")
    print(f"Wrote {len(examples)} examples to {OUTPUT}")


if __name__ == "__main__":
    main()
