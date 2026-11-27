# ctxgraph

[![CI](https://github.com/iamadarsh0309/ctxgraph/actions/workflows/ci.yml/badge.svg)](https://github.com/iamadarsh0309/ctxgraph/actions/workflows/ci.yml)

**Local-first codebase context graph and MCP server.**

`ctxgraph` indexes a local repository with tree-sitter, materializes a code graph in
embedded SQLite, and exposes exactly the context an AI coding agent needs: a stable
architectural skeleton, token-budgeted symbol context, reverse blast-radius analysis,
and architectural audits. No cloud service, no external database, no source code leaves
your machine.

```console
$ ctxgraph build --path .
Indexed 35 files (35 parsed, 0 unchanged) · 405 nodes · 1185 edges · 1.07s
Repo map: /repo/.ctxgraph/repo_map.md
Metadata: /repo/.ctxgraph/metadata.json
```

## Why

Most code-intelligence tools either dump whole files into a prompt or require a
hosted index. `ctxgraph` keeps a small, deterministic graph next to the repository:

- **Repository skeleton** — every symbol signature, grouped by file, with no bodies.
- **Symbol context** — full target body, direct tests, and signature-only callers and
  callees within a token budget (default 4,000 tokens).
- **Blast radius** — reverse `CALLS` / `IMPORTS` / `DEPENDS_ON` traversal plus the
  exact tests that exercise the changed code.
- **Audit** — import cycles, coupling hotspots, potential dead code, and active
  references to deprecated or superseded symbols.

The same graph backs the CLI and a four-tool MCP server.

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) (recommended) or pip/pipx
- macOS, Linux, or Windows

SQLite with JSON1 and recursive CTE support is required; the SQLite bundled with
Python already provides both.

## Install

From this checkout:

```console
uv tool install .
```

This builds the wheel, installs dependencies into an isolated environment, and puts
`ctxgraph` on your `PATH` (`~/.local/bin/ctxgraph` by default).

Verify:

```console
ctxgraph --version
ctxgraph --help
```

To update after pulling changes:

```console
uv tool install . --force --reinstall
```

`--reinstall` forces a fresh wheel build; without it uv may reuse a cached wheel
for the same version.

Alternatives:

```console
# Install a built wheel
uv build
uv tool install dist/ctxgraph-0.1.0-py3-none-any.whl

# pipx
pipx install .
```

For development, use the project environment directly:

```console
uv sync --extra dev
uv run ctxgraph --help
```

## Quickstart

```console
cd /path/to/your/repo

# 1. Index the repository
ctxgraph build

# 2. Ask for a symbol's context
ctxgraph query Service.process

# 3. See what a change would affect
ctxgraph blast-radius Service.process

# 4. Check architecture health
ctxgraph audit

# 5. Keep the index fresh while editing
ctxgraph watch
```

`build` writes:

```text
.ctxgraph/
├── graph.db        # embedded SQLite graph (nodes, edges, parse cache)
├── repo_map.md     # stable signature-only repository skeleton
├── metadata.json   # build stats, languages, resolution counters, audit summary
└── rules.yaml      # project rules; created once and never overwritten
```

Add `.ctxgraph/` to your `.gitignore` — the database is a local build artifact.

## Commands

### `ctxgraph build`

```console
ctxgraph build [--path DIR] [--force]
```

Discovers supported source files, respects ignore rules, parses only files whose
SHA-256 content hash changed, resolves cross-file edges, rewrites `repo_map.md` and
`metadata.json`, and refreshes the audit summary. `--force` reparses every file.

### `ctxgraph watch`

```console
ctxgraph watch [--path DIR]
```

Builds once, then watches the repository and performs incremental rebuilds after
source files change. Rebuilds are debounced. Stop with `Ctrl+C`.

### `ctxgraph query`

```console
ctxgraph query SYMBOL [--depth 2] [--budget 4000] [--include-deprecated] \
    [--format md|json] [--path DIR]
```

`SYMBOL` may be a fully-qualified node id (`src/app/service.py::Service.process`), a
qualname (`Service.process`), a bare symbol name, or a file path. Ambiguous names
resolve to the best match and report the ambiguity in the output.

Returned context:

- the **target** with its full body;
- **direct tests** for the target with full bodies;
- **callers and callees** up to `--depth` hops, signature-only, ranked by graph
  distance and personalized PageRank;
- deprecated and superseded symbols excluded unless `--include-deprecated` is set.

If the rendered context exceeds `--budget`, low-priority tail entries are omitted and
listed under `omitted`. The target is always included in full; if it alone exceeds the
budget, `budget_exceeded` / a note says so.

### `ctxgraph blast-radius`

```console
ctxgraph blast-radius TARGET [--depth 3] [--format md|json] [--path DIR]
```

Walks reverse `CALLS`, `IMPORTS`, and `DEPENDS_ON` edges from a symbol or file and
reports impacted symbols, impacted files, and the exact `TESTS` to run. Passing a file
target seeds all symbols declared in that file.

### `ctxgraph audit`

```console
ctxgraph audit [--max-fan-out N] [--max-fan-in N] [--include-tests] \
    [--format md|json] [--path DIR]
```

Reports:

- **Circular dependencies** — cycles over `IMPORTS` and `DEPENDS_ON`.
- **Coupling hotspots** — symbols at or above fan-in/fan-out thresholds.
- **Potential dead code** — active functions, methods, classes, and interfaces with
  `in_degree == 0`, excluding abstract symbols, dunder names, configured names and
  patterns, and (by default) tests.
- **Deprecated references** — active code referencing `deprecated` or `superseded`
  symbols, with the replacement when known.

CLI thresholds override `.ctxgraph/rules.yaml`; without flags the file values apply.

### `ctxgraph serve-mcp`

```console
ctxgraph serve-mcp [--path DIR]
```

Serves the indexed graph over MCP stdio. Build the index first. See
[MCP server](#mcp-server) for client configuration.

All commands accept `--path`, defaulting to the current directory.

## MCP server

`ctxgraph` exposes exactly four tools:

| Tool | Arguments | Returns |
| --- | --- | --- |
| `get_repo_skeleton` | none | Stable, signature-only Markdown repository map with architecture-level symbols. |
| `get_symbol_context` | `symbol`, `depth=2`, `token_budget=4000` | Token-budgeted Markdown: full target body, direct tests, signature-only callers/callees. |
| `get_blast_radius` | `target`, `depth=3` | Impacted files/symbols plus the exact tests to run. |
| `audit_changes` | `modified: string[]` (optional) | Change-scoped audit; with no `modified`, a full-repository audit. |

`audit_changes` accepts repo-relative paths and symbol ids. It resolves the modified
scope, walks the blast radius, and reports only cycles, hotspots, dead code, and
deprecated references that touch the changed area, along with tests to run.

### Client configuration

Add this to Claude Desktop, Cursor, or another MCP client:

```json
{
  "mcpServers": {
    "ctxgraph": {
      "command": "/absolute/path/to/ctxgraph",
      "args": ["serve-mcp", "--path", "/absolute/path/to/your/repo"]
    }
  }
}
```

Use `which ctxgraph` to find the executable path. GUI clients often do not inherit your
shell `PATH`, so an absolute command path is safer. `--path` must point at a repository
that already has `.ctxgraph/graph.db` (run `ctxgraph build` first).

Suggested workflow:

1. `get_repo_skeleton()` to orient in the architecture.
2. `get_symbol_context("Service.process")` before editing.
3. `get_blast_radius("Service.process")` to see what a change touches.
4. `audit_changes(["src/app/service.py"])` after editing.

## Configuration

### Ignore rules

File discovery honors, in order:

1. `.gitignore`
2. `.ctxgraphignore`
3. `.git/info/exclude`
4. `ignore:` entries in `.ctxgraph/rules.yaml`
5. built-in ignores for VCS metadata, virtualenvs, `node_modules/`, build output,
   caches, editor directories, minified files, and similar artifacts

Dot-directories are skipped. Binary files and files larger than `max_file_bytes` are
skipped with a warning.

### `.ctxgraph/rules.yaml`

Created automatically on first build and never overwritten. Patterns for `status` may
be a full node id, a qualname, a bare name (matched as a qualname suffix), or a glob.

```yaml
status:
  # Mark a symbol as superseded and point at its replacement.
  "src/app/legacy.py::LegacyClient":
    status: superseded
    superseded_by: "src/app/client.py::Client"
    reason: "Migrated to Client"

  # Shorthand: deprecated string value.
  "old_helper": deprecated

# Create SUPERSEDES edges for replacements not declared inline.
supersedes:
  "src/app/legacy.py::LegacyClient": "src/app/client.py::Client"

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
  dead_code_ignore_patterns: []
  include_tests: false

# Extra gitignore-style patterns.
ignore: []

# Maximum source file size to index, in bytes.
max_file_bytes: 2000000
```

Status values are `active`, `deprecated`, and `superseded`. `superseded_by` accepts
either a full node id or a resolvable symbol reference. Referencing a deprecated or
superseded symbol from active code shows up in the audit report.

### `metadata.json`

Each build writes machine-readable build intelligence under `.ctxgraph/metadata.json`:

- tool/schema version and graph path;
- indexed file, node, and edge counts;
- language and node-kind breakdowns;
- test and deprecated node counts;
- parsed/unchanged/failed/removed counters for the last run;
- resolution counters (raw/resolved/unresolved calls, imports, inheritance);
- audit summary with cycles and top hotspots;
- warnings and parse errors.

## How it works

```text
file discovery
      │  .gitignore, .ctxgraphignore, rules
      ▼
tree-sitter adapters
      │  ParsedFile { Node[], Edge[] }
      ▼
SHA-256 incremental cache ── unchanged ──► cached parser payload
      │ changed
      ▼
cross-file resolution
      │  imports → files, calls → symbols, inheritance, tests, dependencies
      ▼
SQLite graph store (.ctxgraph/graph.db)
      │  recursive CTEs, JSON1, degree counters
      ├──────────────► repo_map.md / metadata.json
      ├──────────────► CLI query / blast-radius / audit
      └──────────────► MCP server (four tools)
```

Layers are deliberately separated:

| Layer | Package | Responsibility |
| --- | --- | --- |
| Parsing | `ctxgraph.parser` | Tree-sitter adapters emit normalized `Node`/`Edge` data only. |
| Resolution | `ctxgraph.resolution` | Resolve imports, calls, inheritance, tests, dependencies, supersession. |
| Storage | `ctxgraph.store` | Embedded SQLite schema, graph sync, recursive traversal, audit queries. |
| Retrieval | `ctxgraph.retrieval` | Budgeted context assembly, repo skeleton, blast radius. |
| Audit | `ctxgraph.audit` | Full and change-scoped architectural reports. |
| Pipeline | `ctxgraph.pipeline` | Incremental builds, metadata, file watching. |
| Interfaces | `ctxgraph.cli`, `ctxgraph.mcp` | CLI parsing/rendering and MCP tool definitions. |

Parsing never imports storage or retrieval. Resolution consumes parsed payloads,
storage consumes normalized nodes and edges, and retrieval/audit/MCP only read through
the store interface.

### Graph model

Node ids are deterministic:

```text
<repo-relative-file-path>::<symbol-qualname>
src/app/service.py::Service.process
```

A file node uses its path as the id (`src/app/service.py`). Node kinds are `file`,
`module`, `class`, `interface`, `function`, `method`, `test`, and `doc`. Node rows carry
line ranges, content hash, signature, docstring, body, token estimates, in/out degree,
status, `superseded_by`, and JSON metadata.

| Edge | Meaning |
| --- | --- |
| `CONTAINS` | File or class declares a child symbol. Excluded from coupling degrees. |
| `IMPORTS` | File imports another resolved file or module. Metadata records the module, names, aliases, and line. |
| `CALLS` | Symbol calls another symbol. Metadata records line, confidence, strategy, and raw callee text. |
| `INHERITS` | Class inherits from a base class. |
| `IMPLEMENTS` | Class implements an interface (TypeScript/Go). |
| `TESTS` | Test symbol exercises a production symbol, including propagation through test helpers; test files also depend on imported production files. |
| `DEPENDS_ON` | File-level dependency derived from cross-file calls/inheritance. |
| `SUPERSEDES` | Replacement symbol supersedes an older one. |

Edge metadata is JSON. Every edge kind records a confidence, and source-anchored
relationships also record line numbers.

SQLite tables are `files`, `nodes`, `edges`, and `meta`. `files.payload_json` caches
the raw parser output for incremental rebuilds; `nodes` stores queryable symbol data;
`edges` enforces uniqueness on `(source_id, target_id, kind)`. Indexes cover file, name,
qualname, kind, status, coupling degrees, and edge endpoints.

### Incremental builds

Each discovered file is hashed with SHA-256. When the hash matches the cached parser
payload, parsing is skipped and the cached nodes/edges are reused. Resolution still
runs across the full graph, so changes in one file update callers, imports, tests, and
dependencies elsewhere. Deleted files are removed with their nodes and edges. Rule
changes are applied on every build without reparsing source files.

### Retrieval budget

Token estimates are deterministic approximations (about four characters per token).
`query` renders the context and trims lowest-priority entries until it fits the budget:
callees furthest away are dropped first, then callers, then tests. Omitted node ids are
reported. The target is never dropped.

## Supported languages

| Language | Extensions | Extracted |
| --- | --- | --- |
| Python | `.py`, `.pyi` | Modules, classes, functions, methods, tests, imports, calls, inheritance, decorators/deprecation, docstrings. |
| TypeScript | `.ts`, `.tsx` | Classes, interfaces, functions, methods, tests, imports/exports, calls, inheritance/implements, JSX calls. |
| JavaScript | `.js`, `.jsx`, `.mjs`, `.cjs` | Functions, classes, methods, imports/exports, calls, JSX calls. |
| Go | `.go` | Packages, structs, interfaces, functions, methods with receivers, imports/aliases, calls, receiver/field/parameter type inference, callback references, structural interface dispatch, embedding, tests. |

Markdown, configuration, and data files are not indexed.

## Continuous integration and release

`.github/workflows/ci.yml` runs on every push to `main` and on pull requests:

- Ruff lint (`uv run ruff check src tests`);
- pytest on Linux with Python 3.11, 3.12, and 3.13;
- pytest on macOS and Windows with Python 3.13;
- a self-index smoke test (`ctxgraph build` plus `ctxgraph audit`);
- sdist/wheel builds, a wheel-install smoke test, and artifact upload.

`.github/workflows/release.yml` runs for tags matching `v*`. It builds and
smoke-tests the distributions, publishes them to a GitHub Release, and can publish to
PyPI using trusted publishing. PyPI publishing is opt-in: set the repository variable
`PUBLISH_TO_PYPI` to `true` and configure a PyPI trusted publisher for the `pypi`
environment.

To cut a release:

```console
git tag v0.1.0
git push origin v0.1.0
```

## Development

```console
uv sync --extra dev
uv run pytest -q
uv run ruff check src tests
```

The test suite builds temporary fixture repositories and covers parser extraction,
cross-file resolution, incremental rebuilds, recursive traversal, cycles, dead code,
token-budget trimming, blast radius, audits, CLI output, and MCP tool behavior.

Project layout:

```text
src/ctxgraph/
├── models.py          # shared Node/Edge/ParsedFile model
├── config.py          # rules.yaml loading and defaults
├── discovery.py       # ignore-aware file discovery
├── resolution.py      # cross-file symbol resolution
├── pipeline.py        # build, metadata, watch
├── parser/            # tree-sitter adapters
├── store/             # SQLite schema and GraphStore
├── retrieval/         # query, ranking, skeleton, blast radius
├── audit/             # health reports and renderers
├── cli/               # argparse commands
└── mcp/               # four-tool MCP server
```

## Limitations

- Resolution is static and heuristic. Dynamic dispatch, reflection, dependency
  injection, and framework conventions may leave calls unresolved; confidence values
  and unresolved counters are recorded rather than guessed silently. Go receiver and
  field inference follows constructor-shaped assignments and declared parameter,
  field, constant, and local types; calls through unknown or third-party receivers are
  classified as external instead of being guessed.
- Dead-code detection is intentionally conservative but still heuristic: symbols
  reached only through dynamic mechanisms can appear dead.
- Token estimates are approximations, not model-specific tokenizer counts.
- The parser cache is invalidated by content changes; deleting `.ctxgraph/` forces a
  clean rebuild.
- Only the languages listed above are parsed.

## License

MIT
