"""Parser registry.  Importing this package is the only supported entry point."""

from __future__ import annotations

from pathlib import Path

from ctxgraph.models import ParsedFile
from ctxgraph.parser.base import AdapterRegistry, LanguageAdapter
from ctxgraph.parser.go_adapter import GoAdapter
from ctxgraph.parser.python_adapter import PythonAdapter
from ctxgraph.parser.typescript_adapter import JavaScriptAdapter, TypeScriptAdapter


def _build_registry() -> AdapterRegistry:
    registry = AdapterRegistry()
    registry.register(PythonAdapter())
    registry.register(TypeScriptAdapter())
    registry.register(JavaScriptAdapter())
    registry.register(GoAdapter())
    return registry


_REGISTRY = _build_registry()


def get_adapter(path: str | Path) -> LanguageAdapter | None:
    return _REGISTRY.for_path(path)


def get_adapter_for_language(language: str) -> LanguageAdapter | None:
    return _REGISTRY.for_language(language)


def supported_extensions() -> tuple[str, ...]:
    return _REGISTRY.extensions


def supported_languages() -> tuple[str, ...]:
    return _REGISTRY.languages


def parse_file(rel_path: str, source: bytes, adapter: LanguageAdapter | None = None) -> ParsedFile:
    selected = adapter or get_adapter(rel_path)
    if selected is None:
        raise ValueError(f"no language adapter for {rel_path}")
    return selected.parse(rel_path, source)


__all__ = [
    "AdapterRegistry",
    "LanguageAdapter",
    "get_adapter",
    "get_adapter_for_language",
    "parse_file",
    "supported_extensions",
    "supported_languages",
]
