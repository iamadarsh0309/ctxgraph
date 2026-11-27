"""Shared fixture repositories for the ctxgraph test suite."""

from __future__ import annotations

from pathlib import Path

import pytest

from ctxgraph.pipeline import build_project


PROJECT_FILES: dict[str, str] = {
    ".gitignore": "ignored_git.py\n",
    ".ctxgraphignore": "ignored_ctx.py\n",
    "ignored_git.py": "def ignored_git():\n    return 1\n",
    "ignored_ctx.py": "def ignored_ctx():\n    return 1\n",
    "node_modules/ignored.js": "export function ignored() { return 1; }\n",
    "app/__init__.py": "",
    "app/core.py": (
        "def leaf(x: int) -> int:\n"
        "    return x + 1\n"
        "\n"
        "class Engine:\n"
        "    \"\"\"Starts the engine.\"\"\"\n"
        "\n"
        "    def start(self) -> str:\n"
        "        return \"started\"\n"
    ),
    "app/middle.py": (
        "from .core import Engine, leaf\n"
        "\n"
        "def middle(x: int) -> int:\n"
        "    return leaf(x)\n"
        "\n"
        "def boot() -> str:\n"
        "    return Engine().start()\n"
    ),
    "app/top.py": (
        "from .middle import middle\n"
        "\n"
        "def top(x: int) -> int:\n"
        "    return middle(x)\n"
        "\n"
        "def dead_function() -> int:\n"
        "    return 0\n"
    ),
    "app/legacy.py": (
        "@deprecated\n"
        "def old_api(x: int) -> int:\n"
        "    return x\n"
    ),
    "app/use_legacy.py": (
        "from .legacy import old_api\n"
        "\n"
        "def active_call(x: int) -> int:\n"
        "    return old_api(x)\n"
    ),
    "app/cycle_a.py": "from . import cycle_b\n",
    "app/cycle_b.py": "from . import cycle_a\n",
    "tests/test_top.py": (
        "from app.top import top\n"
        "\n"
        "def test_top():\n"
        "    assert top(1) == 2\n"
    ),
    "tests/test_legacy.py": (
        "from app.use_legacy import active_call\n"
        "\n"
        "def test_active_call():\n"
        "    assert active_call(1) == 1\n"
    ),
    "web/api.ts": (
        "export class Widget {\n"
        "  run(): string { return \"ok\"; }\n"
        "}\n"
        "\n"
        "export function make(): Widget { return new Widget(); }\n"
    ),
    "web/use.ts": (
        "import { make, Widget } from \"./api\";\n"
        "\n"
        "export function runIt(): string { return make().run(); }\n"
    ),
    "web/default.ts": (
        "export class Panel {\n"
        "  run(): string { return \"panel\"; }\n"
        "}\n"
    ),
    "web/consumer.ts": (
        "import Widget from \"./default\";\n"
        "\n"
        "export function useWidget(): Widget { return new Widget(); }\n"
    ),
    "go.mod": "module example.com/demo\n\ngo 1.21\n",
    "pkg/helper.go": (
        "package pkg\n"
        "\n"
        "// Helper increments x.\n"
        "func Helper(x int) int {\n"
        "    return x + 1\n"
        "}\n"
        "\n"
        "func unused() {}\n"
    ),
    "pkg/helper_test.go": (
        "package pkg\n"
        "import \"testing\"\n"
        "\n"
        "func TestHelper(t *testing.T) { Helper(1) }\n"
    ),
}


def write_repo(root: Path, files: dict[str, str] | None = None) -> Path:
    mapping = files or PROJECT_FILES
    for rel_path, content in mapping.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


@pytest.fixture
def repo_writer():
    return write_repo


@pytest.fixture
def sample_repo(tmp_path: Path) -> Path:
    return write_repo(tmp_path)


@pytest.fixture
def built_repo(sample_repo: Path) -> Path:
    build_project(sample_repo)
    return sample_repo


@pytest.fixture
def project_files() -> dict[str, str]:
    return dict(PROJECT_FILES)
