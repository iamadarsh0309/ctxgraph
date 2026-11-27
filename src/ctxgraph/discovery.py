"""Repository file discovery with .gitignore / .ctxgraphignore support."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import pathspec

from ctxgraph.config import Rules
from ctxgraph.parser import get_adapter

_DEFAULT_IGNORES = [
    ".git/",
    ".hg/",
    ".svn/",
    ".ctxgraph/",
    "node_modules/",
    "bower_components/",
    "vendor/",
    ".venv/",
    "venv/",
    "env/",
    "__pycache__/",
    "*.py[cod]",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
    ".tox/",
    ".nox/",
    "coverage/",
    "htmlcov/",
    ".coverage",
    "dist/",
    "build/",
    ".next/",
    ".nuxt/",
    ".turbo/",
    ".cache/",
    ".idea/",
    ".vscode/",
    "target/",
    "Pods/",
    "DerivedData/",
    "*.min.js",
    "*.map",
]


@dataclass(slots=True)
class DiscoveredFile:
    rel_path: str
    abs_path: Path
    language: str
    size_bytes: int


def _read_patterns(path: Path) -> list[str]:
    if not path.is_file():
        return []
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def build_ignore_spec(root: Path, rules: Rules) -> pathspec.PathSpec:
    patterns: list[str] = []
    patterns.extend(_read_patterns(root / ".gitignore"))
    patterns.extend(_read_patterns(root / ".ctxgraphignore"))
    patterns.extend(_read_patterns(root / ".git" / "info" / "exclude"))
    patterns.extend(rules.ignore)
    patterns.extend(_DEFAULT_IGNORES)
    return pathspec.PathSpec.from_lines("gitwildmatch", patterns)


def _is_ignored(spec: pathspec.PathSpec, rel_path: str) -> bool:
    normalized = rel_path.replace(os.sep, "/")
    return spec.match_file(normalized)


def _looks_binary(path: Path) -> bool:
    try:
        chunk = path.read_bytes()[:8192]
    except OSError:
        return True
    return b"\x00" in chunk


def discover_files(root: Path, rules: Rules) -> tuple[list[DiscoveredFile], list[str]]:
    """Return supported source files plus human-readable warnings."""

    root = root.resolve()
    spec = build_ignore_spec(root, rules)
    files: list[DiscoveredFile] = []
    warnings: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        rel_dir = current.relative_to(root).as_posix()
        if rel_dir == ".":
            rel_dir = ""
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            rel = f"{rel_dir}/{dirname}".lstrip("/")
            if dirname.startswith(".") and dirname not in {".github"}:
                continue
            if _is_ignored(spec, rel + "/") or _is_ignored(spec, rel):
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs
        for filename in sorted(filenames):
            if filename.startswith(".") and filename not in {".eslintrc.js", ".prettierrc.js"}:
                continue
            rel_path = f"{rel_dir}/{filename}".lstrip("/")
            if _is_ignored(spec, rel_path):
                continue
            adapter = get_adapter(filename)
            if adapter is None:
                continue
            abs_path = current / filename
            if abs_path.is_symlink():
                continue
            try:
                stat = abs_path.stat()
            except OSError as exc:
                warnings.append(f"cannot stat {rel_path}: {exc}")
                continue
            if stat.st_size > rules.max_file_bytes:
                warnings.append(
                    f"skipped {rel_path}: {stat.st_size} bytes exceeds max_file_bytes"
                )
                continue
            if _looks_binary(abs_path):
                warnings.append(f"skipped {rel_path}: binary content")
                continue
            files.append(
                DiscoveredFile(
                    rel_path=rel_path,
                    abs_path=abs_path,
                    language=adapter.language,
                    size_bytes=stat.st_size,
                )
            )
    files.sort(key=lambda f: f.rel_path)
    return files, warnings
