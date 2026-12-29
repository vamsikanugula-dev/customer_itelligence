"""Generate TS and Python types from JSON Schema contracts.

Usage:
    python scripts/generate_contracts.py           # regenerate
    python scripts/generate_contracts.py --check   # fail if stale
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_DIR = ROOT / "packages" / "contracts" / "schemas"
OUT_DIR = ROOT / "packages" / "contracts" / "generated"


def _pascal(name: str) -> str:
    return "".join(part.capitalize() for part in name.replace("-", ".").split("."))


def _ts_type(schema: dict[str, Any]) -> str:
    if "enum" in schema:
        return " | ".join(json.dumps(v) for v in schema["enum"])
    kind = schema.get("type")
    if isinstance(kind, list):
        return " | ".join(_ts_type({**schema, "type": k}) for k in kind)
    if kind == "string":
        return "string"
    if kind in ("number", "integer"):
        return "number"
    if kind == "boolean":
        return "boolean"
    if kind == "null":
        return "null"
    if kind == "array":
        return f"readonly {_ts_type(schema['items'])}[]"
    if kind == "object":
        return "Record<string, unknown>"
    return "unknown"


def generate_typescript(schema: dict[str, Any], name: str) -> str:
    title = schema["title"]
    props = schema["properties"]
    required = set(schema.get("required", []))
    lines = [
        "// AUTO-GENERATED from packages/contracts/schemas/"
        f"{name}.json. Do not edit by hand.",
        'import { z } from "zod";',
        "",
        f"export interface {_pascal(title)} {{",
    ]
    for key, prop in props.items():
        optional = "" if key in required else "?"
        lines.append(f"  readonly {key}{optional}: {_ts_type(prop)};")
    lines.append("}")
    lines.append("")
    lines.append(f"export const {_pascal(title)}Schema = z.object({{")
    for key, prop in props.items():
        if "enum" in prop:
            values = ", ".join(json.dumps(v) for v in prop["enum"])
            expr = f"z.enum([{values}])"
        elif prop.get("type") == "string":
            expr = "z.string()"
            if prop.get("minLength", 0) >= 1:
                expr += ".min(1)"
        elif prop.get("type") == "boolean":
            expr = "z.boolean()"
        elif prop.get("type") == "number":
            expr = "z.number()"
        elif isinstance(prop.get("type"), list):
            expr = "z.unknown()"
        elif prop.get("type") == "array":
            expr = (
                "z.array(z.object({ segment_id: z.string().min(1), "
                "quote: z.string() }).passthrough()).min(1)"
            )
        else:
            expr = "z.unknown()"
        if (
            "number" in prop.get("type", [])
            if isinstance(prop.get("type"), list)
            else False
        ):
            expr = expr.replace("z.unknown()", "z.number().nullable()")
        if prop.get("type") == ["string", "null"]:
            expr = "z.string().nullable()"
        if key not in required:
            expr += ".optional()"
        lines.append(f"  {key}: {expr},")
    lines.append("}).strict();")
    lines.append("")
    return "\n".join(lines)


def generate_python(schema: dict[str, Any], name: str) -> str:
    title = schema["title"]
    class_name = _pascal(title)
    props = schema["properties"]
    required = set(schema.get("required", []))
    lines = [
        '"""AUTO-GENERATED from packages/contracts/schemas/'
        f'{name}.json. Do not edit by hand."""',
        "",
        "from __future__ import annotations",
        "",
        "from dataclasses import dataclass, field",
        "from typing import Any",
        "",
        "import json",
        "",
        "from jsonschema import Draft202012Validator",
        "",
        "_SCHEMA: dict[str, Any] = json.loads(",
        "    r'''" + json.dumps(schema) + "'''",
        ")",
        "",
        "@dataclass(frozen=True, slots=True)",
        f"class {class_name}:",
    ]
    for key in props:
        if key not in required:
            lines.append(f"    {key}: Any = field(default=None)")
        else:
            lines.append(f"    {key}: Any")
    lines += [
        "",
        "    def as_dict(self) -> dict[str, Any]:",
        "        data = {",
    ]
    for key in props:
        lines.append(f'            "{key}": self.{key},')
    lines += [
        "        }",
        "        return validate_contract({k: v for k, v in data.items()"
        " if v is not None})",
        "",
        "",
        "def validate_contract(payload: dict[str, Any]) -> dict[str, Any]:",
        "    Draft202012Validator(_SCHEMA).validate(payload)",
        "    return dict(payload)",
        "",
    ]
    return "\n".join(lines)


def render_all() -> dict[Path, str]:
    outputs: dict[Path, str] = {}
    for schema_path in sorted(SCHEMA_DIR.glob("*.json")):
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        stem = schema_path.stem.replace(".", "_")
        outputs[OUT_DIR / "typescript" / f"{stem}.ts"] = generate_typescript(
            schema, schema_path.stem
        )
        outputs[OUT_DIR / "python" / f"{stem}.py"] = generate_python(
            schema, schema_path.stem
        )
    return outputs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)

    outputs = render_all()
    stale: list[Path] = []
    for path, content in outputs.items():
        if args.check:
            if not path.is_file() or path.read_text(encoding="utf-8") != content:
                stale.append(path)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    if args.check:
        if stale:
            print("Stale generated contracts:", file=sys.stderr)
            for path in stale:
                print(f"  {path.relative_to(ROOT)}", file=sys.stderr)
            return 1
        print(f"Contracts up to date ({len(outputs)} files).")
        return 0

    print(f"Generated {len(outputs)} contract files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
