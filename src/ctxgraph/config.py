"""Project rules and audit configuration (``.ctxgraph/rules.yaml``)."""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ctxgraph.models import Node, NodeStatus


@dataclass(slots=True)
class StatusRule:
    status: NodeStatus
    superseded_by: str | None = None
    reason: str | None = None


@dataclass(slots=True)
class AuditConfig:
    max_fan_out: int = 15
    max_fan_in: int = 30
    dead_code_ignore: list[str] = field(
        default_factory=lambda: [
            "main",
            "init",
            "__main__",
            "__init__",
            "constructor",
            "default",
            "handler",
            "lambda_handler",
            "Error",
        ]
    )
    dead_code_ignore_patterns: list[str] = field(default_factory=list)
    include_tests: bool = False


@dataclass(slots=True)
class Rules:
    status_rules: list[tuple[str, StatusRule]] = field(default_factory=list)
    supersedes: dict[str, str] = field(default_factory=dict)
    ignore: list[str] = field(default_factory=list)
    audit: AuditConfig = field(default_factory=AuditConfig)
    max_file_bytes: int = 2_000_000
    errors: list[str] = field(default_factory=list)

    def matches(self, pattern: str, node: Node) -> bool:
        if pattern == node.id or pattern == node.qualname or pattern == node.name:
            return True
        if any(ch in pattern for ch in "*?[]"):
            return fnmatch.fnmatch(node.id, pattern) or fnmatch.fnmatch(
                node.qualname, pattern
            )
        # A bare name matches by qualname suffix (e.g. ``Service.run``).
        if pattern and node.qualname.endswith("." + pattern):
            return True
        return False

    def status_for(self, node: Node) -> StatusRule | None:
        # Exact-id rules win over qualname/name and glob rules.
        ordered = sorted(
            self.status_rules,
            key=lambda item: (
                0 if item[0] == node.id else 1,
                0 if item[0] == node.qualname else 1,
                1 if any(ch in item[0] for ch in "*?[]") else 0,
            ),
        )
        for pattern, rule in ordered:
            if self.matches(pattern, node):
                return rule
        return None


DEFAULT_RULES_YAML = """\
# ctxgraph project rules. Safe to edit; ctxgraph never overwrites an existing file.
#
# Mark symbols as deprecated or superseded. Keys may be a node id
# (path::qualname), a qualname, a bare name, or a glob.
# status:
#   "src/app/service.py::LegacyService":
#     status: superseded
#     superseded_by: "src/app/service.py::Service"
#   "old_helper": deprecated
#
# Optional old -> new supersedes map (creates SUPERSEDES edges).
# supersedes:
#   "src/app/service.py::LegacyService": "src/app/service.py::Service"

audit:
  max_fan_out: 15
  max_fan_in: 30
  dead_code_ignore:
    - main
    - init
    - __main__
    - __init__
    - constructor
    - default
    - handler
    - Error
  include_tests: false

# Additional gitignore-style patterns, on top of .gitignore/.ctxgraphignore.
ignore: []

# Maximum file size to index (bytes).
max_file_bytes: 2000000

status: {}
supersedes: {}
"""


def rules_path(root: Path) -> Path:
    return root / ".ctxgraph" / "rules.yaml"


def ensure_default_rules(root: Path) -> Path:
    path = rules_path(root)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(DEFAULT_RULES_YAML, encoding="utf-8")
    return path


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def load_rules(root: Path) -> Rules:
    path = rules_path(root)
    rules = Rules()
    if not path.exists():
        return rules
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        rules.errors.append(f"could not parse {path}: {exc}")
        return rules
    if not isinstance(data, dict):
        rules.errors.append(f"{path} must contain a YAML mapping")
        return rules

    status_block = data.get("status") or {}
    if isinstance(status_block, dict):
        for pattern, value in status_block.items():
            if isinstance(value, str):
                try:
                    rules.status_rules.append(
                        (str(pattern), StatusRule(status=NodeStatus(value)))
                    )
                except ValueError:
                    rules.errors.append(
                        f"invalid status {value!r} for {pattern!r} in rules.yaml"
                    )
            elif isinstance(value, dict):
                raw_status = value.get("status", "deprecated")
                try:
                    status = NodeStatus(str(raw_status))
                except ValueError:
                    rules.errors.append(
                        f"invalid status {raw_status!r} for {pattern!r} in rules.yaml"
                    )
                    continue
                rules.status_rules.append(
                    (
                        str(pattern),
                        StatusRule(
                            status=status,
                            superseded_by=(
                                str(value["superseded_by"])
                                if value.get("superseded_by")
                                else None
                            ),
                            reason=str(value["reason"]) if value.get("reason") else None,
                        ),
                    )
                )

    supersedes = data.get("supersedes") or {}
    if isinstance(supersedes, dict):
        rules.supersedes = {str(k): str(v) for k, v in supersedes.items()}

    ignore = data.get("ignore") or []
    if isinstance(ignore, str):
        ignore = [ignore]
    if isinstance(ignore, list):
        rules.ignore = [str(x) for x in ignore]

    rules.max_file_bytes = _as_int(data.get("max_file_bytes"), rules.max_file_bytes)

    audit = data.get("audit") or {}
    if isinstance(audit, dict):
        rules.audit.max_fan_out = _as_int(
            audit.get("max_fan_out"), rules.audit.max_fan_out
        )
        rules.audit.max_fan_in = _as_int(audit.get("max_fan_in"), rules.audit.max_fan_in)
        rules.audit.include_tests = bool(audit.get("include_tests", False))
        dead_ignore = audit.get("dead_code_ignore")
        if isinstance(dead_ignore, str):
            dead_ignore = [dead_ignore]
        if isinstance(dead_ignore, list):
            rules.audit.dead_code_ignore = [str(x) for x in dead_ignore]
        patterns = audit.get("dead_code_ignore_patterns")
        if isinstance(patterns, str):
            patterns = [patterns]
        if isinstance(patterns, list):
            rules.audit.dead_code_ignore_patterns = [str(x) for x in patterns]
    return rules
