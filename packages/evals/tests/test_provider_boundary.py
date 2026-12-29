"""Contract test: provider SDKs are only imported inside the LLM gateway."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PROVIDER_SDKS = (
    "import openai",
    "from openai",
    "import anthropic",
    "from anthropic",
    "@aws-sdk/client-bedrock",
)
SKIP_DIRS = {
    ".git",
    ".venv",
    "node_modules",
    ".ruff_cache",
    ".mypy_cache",
    "llm-gateway",
    "tests",
}


def test_no_provider_sdk_imports_outside_gateway():
    violations = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIRS]
        for filename in filenames:
            path = Path(dirpath) / filename
            if path.suffix not in {".py", ".ts"}:
                continue
            relative = path.relative_to(ROOT)
            if any(part in SKIP_DIRS for part in relative.parts):
                continue
            # Worker Python reads from S3 via boto3; that is storage, not a
            # model provider, and is explicitly allowed.
            if path.name == "storage.py" or path.name == "test_raw_storage.py":
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for needle in PROVIDER_SDKS:
                if needle in text:
                    violations.append(f"{relative}: {needle}")
    assert not violations, violations
