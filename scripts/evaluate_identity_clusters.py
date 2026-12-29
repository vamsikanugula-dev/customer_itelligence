"""Entity-centric identity evaluation with fail-closed gates (U4)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from memory.identity_clusters import evaluate_identity_clusters

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = (
    ROOT / "packages" / "evals" / "datasets" / "identity" / "clusters.jsonl"
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET))
    parser.add_argument("--links", default="", help="JSON file of auto-link audits")
    parser.add_argument("--json-report", default="")
    args = parser.parse_args()

    links = []
    if args.links:
        links = json.loads(Path(args.links).read_text(encoding="utf-8"))

    if not Path(args.dataset).is_file():
        report = {
            "status": "insufficient identity gold set",
            "dataset_path": args.dataset,
            "auto_link_disabled": True,
            "gates": {
                "sample_size": False,
                "entity_disjoint": False,
                "auto_link_threshold": False,
            },
        }
    else:
        report = evaluate_identity_clusters(args.dataset, auto_link_links=links)

    print(json.dumps(report, indent=2))
    if args.json_report:
        path = Path(args.json_report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    gates = report.get("gates", {})
    return 0 if all(gates.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
