.PHONY: up down test lint typecheck contracts migrate eval eval-identity eval-tickets deletion-check

PYTHON ?= python
PYTEST ?= pytest
RUFF ?= ruff
MYPY ?= mypy

up:
	docker compose up -d

down:
	docker compose down

test:
	$(PYTEST) packages/memory/tests -q
	PYTHONPATH=packages/evals/src $(PYTEST) packages/evals/tests -q
	PYTHONPATH=packages/evals/src $(PYTEST) packages/connectors/tests -q
	cd apps/api && npm test

lint:
	$(RUFF) check packages migrations scripts
	$(MYPY) --explicit-package-bases packages/memory/src/memory

typecheck:
	cd apps/api && npm run typecheck
	cd packages/llm-gateway && npm run typecheck

contracts:
	$(PYTHON) scripts/generate_contracts.py --check

migrate:
	$(PYTHON) -m alembic -c migrations/alembic.ini upgrade head

# Runs the eval suites and exits non-zero if any gate fails.
eval:
	$(PYTHON) scripts/generate_contracts.py --check
	PYTHONPATH=packages/evals/src $(PYTEST) packages/evals/tests -q
	PYTHONPATH=packages/evals/src $(PYTHON) -m evals gate \
		--kind smoke \
		--dataset packages/evals/datasets/identity/v1.jsonl \
		--predictor evals.demo_predictor:predict \
		--metrics exact_match

eval-identity:
	$(PYTHON) scripts/evaluate_identity.py \
		--json-report artifacts/evals/identity-v1-offline.json \
		--markdown-report artifacts/evals/identity-v1-offline.md
	$(PYTHON) scripts/evaluate_identity_clusters.py \
		--dataset packages/evals/datasets/identity/clusters.jsonl \
		--json-report artifacts/evals/identity-clusters.json

eval-tickets:
	$(PYTHON) scripts/evaluate_tickets.py \
		--baseline packages/evals/datasets/tickets/baseline-v1.json \
		--report artifacts/evals/tickets-v1.json \
		--markdown artifacts/evals/tickets-v1.md

deletion-check:
	$(PYTEST) packages/memory/tests/test_v2_upgrade.py -q -k "delete or crypto or retention"
