"""Language adapter interface and registry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

from ctxgraph.models import ParsedFile


class LanguageAdapter(ABC):
    """A pure parser for one language family.

    Implementations receive repo-relative POSIX paths and raw bytes and return
    a :class:`~ctxgraph.models.ParsedFile`.  They must not import storage code.
    """

    language: str
    extensions: tuple[str, ...]

    @abstractmethod
    def parse(self, rel_path: str, source: bytes) -> ParsedFile:
        raise NotImplementedError


class AdapterRegistry:
    def __init__(self) -> None:
        self._by_extension: dict[str, LanguageAdapter] = {}
        self._by_language: dict[str, LanguageAdapter] = {}

    def register(self, adapter: LanguageAdapter) -> None:
        self._by_language[adapter.language] = adapter
        for ext in adapter.extensions:
            self._by_extension[ext.lower()] = adapter

    def for_path(self, path: str | Path) -> LanguageAdapter | None:
        suffix = Path(path).suffix.lower()
        return self._by_extension.get(suffix)

    def for_language(self, language: str) -> LanguageAdapter | None:
        return self._by_language.get(language)

    @property
    def extensions(self) -> tuple[str, ...]:
        return tuple(sorted(self._by_extension))

    @property
    def languages(self) -> tuple[str, ...]:
        return tuple(sorted(self._by_language))

    def all(self) -> tuple[LanguageAdapter, ...]:
        return tuple(self._by_language.values())
