"""Validate that required configuration variables are documented in .env.example.

This script uses only the Python standard library (AST inspection instead of
importing application settings) so it can run in lightweight CI jobs before
dependencies are installed. It reports variable names only and never reads
secret values from a real ``.env`` file.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SETTINGS_PATH = ROOT / "Config" / "settings.py"
ENV_EXAMPLE_PATH = ROOT / ".env.example"

# Runtime variables that are read directly by the API launcher/routes rather
# than declared as Settings fields.
REQUIRED_RUNTIME_VARS = {
    "CHEMSTUDIO_HOST",
    "CHEMSTUDIO_PORT",
    "CHEMSTUDIO_UPLOAD_DIRECTORY",
}

_ENV_LINE = re.compile(r"^\s*([A-Z][A-Z0-9_]*)\s*=")


def _settings_field_names(settings_path: Path = SETTINGS_PATH) -> set[str]:
    tree = ast.parse(settings_path.read_text(encoding="utf-8"))
    fields: set[str] = set()
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or node.name != "Settings":
            continue
        for statement in node.body:
            if (
                isinstance(statement, ast.AnnAssign)
                and isinstance(statement.target, ast.Name)
            ):
                fields.add(statement.target.id.upper())
    if not fields:
        raise RuntimeError(f"No Settings fields found in {settings_path}")
    return fields


def documented_variables(env_example_path: Path = ENV_EXAMPLE_PATH) -> set[str]:
    documented: set[str] = set()
    for line in env_example_path.read_text(encoding="utf-8").splitlines():
        match = _ENV_LINE.match(line)
        if match:
            documented.add(match.group(1))
    return documented


def validate_env_documentation(
    settings_path: Path = SETTINGS_PATH,
    env_example_path: Path = ENV_EXAMPLE_PATH,
) -> list[str]:
    expected = _settings_field_names(settings_path) | REQUIRED_RUNTIME_VARS
    documented = documented_variables(env_example_path)
    return sorted(expected - documented)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--settings", type=Path, default=SETTINGS_PATH
    )
    parser.add_argument(
        "--env-example", type=Path, default=ENV_EXAMPLE_PATH
    )
    args = parser.parse_args(argv)

    try:
        missing = validate_env_documentation(args.settings, args.env_example)
    except (OSError, SyntaxError, RuntimeError) as exc:
        print(f"Environment documentation check failed: {exc}", file=sys.stderr)
        return 1

    if missing:
        print(
            "Undocumented environment variables in .env.example: "
            + ", ".join(missing),
            file=sys.stderr,
        )
        return 1

    documented = documented_variables(args.env_example)
    expected = _settings_field_names(args.settings) | REQUIRED_RUNTIME_VARS
    print(
        f"Environment documentation OK: {len(expected)} required variables "
        f"documented ({len(documented)} entries in .env.example)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
