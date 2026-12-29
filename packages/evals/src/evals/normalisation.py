"""Pinned normalisation policy and versioned dataset manifests (U3)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

NORMALISATION_POLICY_VERSION = "nfkc_ws_punct_v1"

MANIFEST_FIELDS = (
    "version",
    "description",
    "label_date",
    "normalisation_policy_version",
    "count",
    "items_file",
)


def load_manifest(dataset_dir: str | Path) -> dict[str, Any]:
    directory = Path(dataset_dir)
    manifest_path = directory / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(
            f"Dataset is unversioned: manifest.json is required in {directory}"
        )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("Dataset manifest must be a JSON object")
    missing = [field for field in MANIFEST_FIELDS if field not in manifest]
    if missing:
        raise ValueError(f"Dataset manifest is missing fields: {missing}")
    if not isinstance(manifest["version"], str) or not manifest["version"].strip():
        raise ValueError("Dataset manifest version must be a non-empty string")
    if manifest["normalisation_policy_version"] != NORMALISATION_POLICY_VERSION:
        raise ValueError(
            "Dataset normalisation policy version is not supported: "
            f"{manifest['normalisation_policy_version']}"
        )
    if not isinstance(manifest["count"], int) or manifest["count"] <= 0:
        raise ValueError("Dataset manifest count must be a positive integer")
    return manifest


def load_versioned_dataset(
    dataset_dir: str | Path,
) -> tuple[dict[str, Any], list[bytes]]:
    """Load a versioned JSONL dataset and verify its declared item count."""
    directory = Path(dataset_dir)
    manifest = load_manifest(directory)
    items_path = directory / str(manifest["items_file"])
    if not items_path.is_file():
        raise FileNotFoundError(f"Dataset items file not found: {items_path}")
    lines = [
        line.encode("utf-8")
        for line in items_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if len(lines) != manifest["count"]:
        raise ValueError(
            "Dataset item count does not match manifest: "
            f"{len(lines)} != {manifest['count']}"
        )
    return manifest, lines
