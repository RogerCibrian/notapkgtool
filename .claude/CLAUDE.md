# NAPT Project Rules

## Project Principles

**NAPT does:** Discovery, packaging, deployment, state management.

**NAPT does not:** commit, branch, push, tag, or open PRs on the user's repository, and it contains no CI/CD workflow logic. Don't add `--create-pr` flags. Read-only `git ls-remote`, `git fetch`, and object reads against upstream recipe repositories are transport for `napt upstream` (`napt/upstream/git.py`) and are allowed; they run in a temporary directory and never touch the user's working tree or `.git`.

**Audience (CLI tool, not a library):** NAPT is a CLI consumed via `napt <command>`. Write docstrings, examples, and architectural decisions for two audiences only:

1. **CLI users** interact via `napt <command>`; they never import NAPT in their own code.
2. **Contributors** work inside this codebase.

Don't write framing like "third-party extension API," "implementing custom strategies in your project," or "as a library user." Code is organized for internal clarity and CLI ergonomics, not for external Python consumers. Public Python entry points (e.g. `discover_recipe`, `validate_recipe`) exist for testing and scripting but are not a stability contract, so don't add backwards-compat shims, plugin systems, or extension hooks aimed at downstream Python users.

**No backward compatibility (pre-release):** Implement cleanest solutions directly. Remove deprecated code immediately. No migration paths or fallback logic. After v1.0.0, standard semver applies.

---

## Development Environment

- **Python:** the latest 3.12 patch release, installed with `uv python install 3.12` (`.python-version` names the minor version)
- **Virtual environment:** `.venv/`
- **Shell:** PowerShell 7

**Run Python tools directly:**
```powershell
.venv\Scripts\python.exe -m ruff check --fix napt/ tests/
.venv\Scripts\python.exe -m black napt/ tests/
.venv\Scripts\python.exe -m pytest tests/ -m "not integration"   # unit tests only (fast)
.venv\Scripts\python.exe -m pytest tests/                        # all tests including integration
.venv\Scripts\python.exe -m pytest tests/ -m "not integration" --cov   # unit tests with branch coverage
```

**Coverage** is opt-in (`--cov`) and has no threshold. Use it when deleting or restructuring code: compare the report before and after to see which branches lost their tests. Configuration is in `pyproject.toml` under `[tool.coverage.*]`.

**Integration tests** (`tests/integration/`) require network access and download real dependencies. They are marked `@pytest.mark.integration`. Run unit tests during development; run the full suite before opening a PR.

---

## Microsoft Graph Calls

**Every call to Graph must be tested against a live test tenant.** A mock is written by the same hand as the code, so it repeats the code's mistakes and never notices when Graph changes. A PR that adds or changes a Graph call needs all three:

1. **Unit test** with a mocked transport, for what NAPT does with the answer.
2. **Schema check** in `tests/integration/test_graph_schema.py`, which compares the request, and the properties NAPT reads from the answer, with Microsoft's published schema. It fails until the new call is driven there; drive the code that reads the answer too.
3. **Live test** against the test tenant, before the PR is opened. Run the `napt` command that makes the call and say in the PR what was run and what came back. Never test against a production tenant.

**API version:** directory calls (app registrations, service principals, permission grants, groups, organization) use `DIRECTORY_BASE` (v1.0). Intune app calls use `GRAPH_BASE` (beta), which has fields v1.0 lacks. Use beta for something new only when v1.0 cannot do it.

---

## Code Quality

Use **ruff** + **black**. Fix all errors before committing. Never ignore errors. Configuration is in `pyproject.toml`.

**Auto-formatting:** A `PostToolUse` hook (`.claude/hooks/lint_edited.py`) runs `ruff --fix` and `black` on every edit to `napt/**/*.py` and `tests/**/*.py`. Don't manually run the formatters on individual files after an Edit/Write; they've already been applied. The hook leaves unused imports alone (`--unfixable F401`) so an import added one edit before its first use survives; `ruff check` still reports it. The hook never blocks and fails silently, so the final `ruff check` and `black --check` are what prove the tree is clean. The commands below are for bulk reformats and that final verification.

```powershell
.venv\Scripts\python.exe -m ruff check --fix napt/ tests/
.venv\Scripts\python.exe -m black napt/ tests/
.venv\Scripts\python.exe -m ruff check napt/ tests/
```

**Line length:** 88 chars max. Break with parentheses or multiple lines. Black wraps code; ruff's E501 enforces the limit on docstrings, comments, and strings. Put a long cross-reference link on its own line (ruff exempts a line that is a single unbreakable token). Use `# noqa: E501` only for content that cannot wrap, such as an embedded file template, and say why in a comment.

**Dead code:** **vulture** detects unreferenced code. It scans `napt/` only, never `tests/`, so test references can't keep a corpse alive. Configuration is in `[tool.vulture]`. A finding means either delete the code or add a commented entry to `vulture_whitelist.py`; never raise the confidence threshold (unused functions score 60, so a higher floor blinds the check).

```powershell
.venv\Scripts\python.exe -m vulture
```

---

## Type Checking

Use **pyright** for static type checking. Configuration is in `pyproject.toml` under `[tool.pyright]`. Run before committing when you've touched typed code:

```powershell
.venv\Scripts\python.exe -m pyright
```

Fix new errors before committing. Don't add `# type: ignore` to silence pyright unless the underlying error is genuinely unfixable (e.g., an upstream library bug); if used, leave a brief comment naming why.

**`pythonVersion = "3.12"` is intentional.** Pyright type-checks against the *lowest* supported Python version (matches `requires-python = ">=3.12"`), whatever version the developer runs. This catches bugs that would only surface on 3.12 but pass silently on 3.13+. Don't bump it without also bumping `requires-python`.

**`pythonPlatform` is intentionally unset.** NAPT is declared `Operating System :: OS Independent`, so each developer's pyright run uses their own platform's stubs. If we ever discover unguarded platform-specific imports, switch to `pythonPlatform = "All"` to force `if sys.platform` guards.

---

## Docstrings

Use [Google Python Style Guide 3.8](https://google.github.io/styleguide/pyguide.html#38-comments-and-docstrings) with:

- **Descriptive style:** "Fetches rows" not "Fetch rows"
- **Omit types:** MkDocs extracts from signatures
- **4-space indentation** after section headers
- **Section order:** Summary → Description → Args → Returns → Raises → Example → Note
- **Note is singular:** `Note:` never `Notes:`

**Example section** requires subtitle before code fence:
```python
Example:
    Basic usage:
        ```python
        result = my_function("test")
        ```
```

**Example sections belong to functions and classes only.** Module docstrings never carry `Example:` sections or Python code fences: NAPT is a CLI, and a module-level Python quick-start is library documentation for a consumer that doesn't exist. Put the example on the specific function or class whose contract it demonstrates. CLI examples (`$ napt ...`) in module docstrings are fine.

**Bullet lists in sections:** Indent 4 spaces. In main description: no extra indent, blank line before list.

**Collapsible box (intentional only):** No blank line + 4-space indented bullets:
```python
"""Provides discovery functionality.

Key Features:
    - First item
    - Second item
"""
```

**Complex Returns:** Indent continuation lines to avoid mkdocstrings parsing as definition list:
```python
Returns:
    A dict (key1, key2, key3), where
        key1 is the first thing,
        key2 is the second thing.
```

**Dataclass Returns:** Describe contents only (type already shown by mkdocstrings):
```python
Returns:
    Discovery results and metadata including version, file path, and SHA-256 hash.
```
Don't repeat the class name (DiscoverResult) - mkdocstrings extracts it from the return annotation and auto-links to the dataclass definition where all fields are documented.

**Module docstrings:** Required for all modules. First line is summary, then blank line, then details.

**Test docstrings:** Use `"""Tests that <condition>."""` format. Keep brief.

**Cross-references:** Use Markdown reference links (`[Display Name][full.dotted.path]`), never Sphinx-style (`:class:`, `:func:`, `:meth:`, `:mod:`). Sphinx syntax renders as literal text in mkdocstrings. The short form `[Name][]` only works when `Name` is itself the full identifier; for project symbols always use the full dotted path. For stdlib types, don't link; wrap in double backticks (e.g. `` ``typing.Protocol`` ``).

**No meta-commentary in docstrings or code.** Describe the subject, not the writing. Skip defensive denials ("this is internal, not a public API"), syntax explanations ("the reference above uses the short form because..."), and any sentence that explains how you wrote rather than what the thing is.

**Validate rendering:**
```powershell
.venv\Scripts\python.exe -m mkdocs build --strict
```

---

## License Header

All `napt/**/*.py` files require before docstring:

```python
# Copyright 2025 Roger Cibrian
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
```

**Not required:** `tests/`, generated files. **Copyright year:** Always 2025.

**File order:** Shebang (if needed) → License → Module docstring → Imports → Code

**Auto-injection:** A `PreToolUse` hook (`.claude/hooks/check_license_header.py`) auto-prepends the header to `Write` calls on `napt/**/*.py` when it's missing. The hook is shebang-aware (inserts after the shebang line if present). No manual action needed.

---

## Exceptions

| Exception | Use For |
|-----------|---------|
| `ConfigError` | Recipe/YAML errors, missing fields, invalid config |
| `NetworkError` | HTTP failures, API errors, download issues |
| `PackagingError` | PSADT errors, MSI extraction, build failures |
| `StateError` | Corrupted or invalid persisted state (`state/`) |
| `AuthError` | No usable credential, sign-in failure, Graph 401/403 |

**User-facing errors (anything a napt command surfaces):** Use custom exceptions. **Private helpers / bugs:** Use built-in.

**Always chain:** `raise ConfigError(...) from err`

**Creating new types:** Only if existing types don't fit. Define in `napt/exceptions.py`. Include clear docstring explaining when to use.

---

## Result Types

A result is what an operation hands back to the command that prints it, and it lives **beside the operation that returns it**: `BuildResult` next to `build_package` in `napt/build/manager.py`, `UploadResult` next to `upload_package`, `ValidationResult` in `napt/validation.py`, `ApplyResult` next to `apply_plan`. There is no central results module.

Rules for a result:

- A frozen dataclass.
- Only fields a consumer (the command handler or a test) reads. A field nothing reads is deleted.
- Derived values are properties (`ValidationResult.is_valid`), never stored alongside the data they come from.
- No status field. A result exists only when the operation succeeded; a failure is an exception.

Domain types and internal types also stay co-located with their logic. The CLI prints every result through `print_results` in `napt/cli/common.py`; the handler supplies the title, the rows, and the success line.

---

## CLI Structure

**Strict one module per top-level command.** `napt/cli/<command>.py` owns everything about `napt <command>`: its `cmd_*` handler(s), its parser definition in a `register(subparsers)` hook, and any helpers only that command uses. `napt/cli/main.py` only assembles the top-level parser, calls each module's `register`, and dispatches; no command logic there.

**Shared scaffolding lives in `napt/cli/common.py`:** `add_output_flags` (`-v`/`-d`), `add_state_dir`, `setup_logging`, and `run_handler`, the one place NAPT errors are caught and printed. A handler raises; it never catches `NAPTError` to print it, and never defines its own `-v`/`-d` flags.

**Handlers import their subsystem inside the function.** A command module's top-level imports are argparse, `napt.cli.common`, `napt.exceptions`, and `napt.logging`; the subsystem it drives (`napt.build.manager`, `napt.upload.manager`, `napt.auth.credentials`) is imported inside `cmd_*`, so `napt --help` and the commands that never touch a tenant do not load the Azure or HTTP libraries. `tests/cli/test_imports.py` enforces this. Tests patch the subsystem at its defining module (`napt.build.manager.build_package`), not on the CLI module.

**Adding a command:** create `napt/cli/<command>.py` with `cmd_<command>` and `register`, call `register` from `build_parser()` in `napt/cli/main.py`, add it to `tests/cli/test_main.py`, and add `tests/cli/test_<command>.py`. A command with subcommands (`auth`, `promote`) still gets exactly one module. Never combine two commands in one module.

---

## Imports

**Package `__init__.py` files are docstring-only: no re-exports, no exceptions.** Import every name from its defining module: `from napt.state.deployment import record_pending`, never `from napt.state import record_pending`. This keeps the import graph equal to the real dependencies, makes circular imports through package inits structurally impossible, and keeps CLI startup from loading subsystems a command doesn't use.

The package version is not defined in code; `pyproject.toml` is the single source. Read it at runtime with `get_version()` from `napt/version.py` (a cached `importlib.metadata` lookup); never add a `__version__` dunder.

---

## Documentation

Update docs when code changes affect user-facing behavior.

| File | Purpose |
|------|---------|
| **index.md** | Landing page (synced to README.md) |
| **quick-start.md** | Installation, basic commands |
| **user-guide.md** | Full reference |
| **common-tasks.md** | Copy-paste workflows |
| **recipe-reference.md** | Complete recipe schema |

**README.md sync:** ONE-WAY from index.md. Transform relative links to full URLs. The docs-links bar under the tagline is README-only.

**What to update:** New feature → user-guide, common-tasks, changelog. CLI change → same. Recipe schema → recipe-reference, common-tasks, changelog.

**Ownership (one home per fact):** how it works lives in user-guide, copy-paste workflows in common-tasks, field definitions in recipe-reference. Link to the owning doc instead of re-explaining.

**Voice:** plain and direct. No marketing adjectives, exclamation points, or emoji in prose. No em dashes anywhere (use a comma, colon, semicolon, or parentheses). Say what a thing does and why; skip sentences that restate the heading or announce what follows. In sample console output, replace values that change per run with placeholders like `<version>`.

**Formatting:** Use sentence case for headings. One sentence per line in source. Wrap at 80 chars for prose.

**Validate:** Run `mkdocs build --strict` before committing doc changes.

---

## Recipe Schema Changes

When adding a new recipe field or modifying the YAML schema, run `/add-recipe-field <name>`. The skill walks validation (`napt/validation.py`), documentation (`docs/recipe-reference.md`), categorization (org-policy / strategy-specific / recipe-required / absent-means-skip / computed), and the per-category checklist.

---

## Git & Releases

See `docs/branching.md` for full workflow. PR template at `.github/PULL_REQUEST_TEMPLATE.md`. GitHub CLI (`gh`) is available.

**Commits:** `type: subject` (feat, fix, docs, refactor, test, chore, perf). Under 50 chars, imperative, capitalized, no period.

**Branches:** `type/description-in-lowercase`

**PRs:** Title in conventional commit format. Use `gh pr create` to create PRs from CLI. PR descriptions should describe what changed and why, not include setup instructions or how-to guides.

**Releases:** Run `/release X.Y.Z`. Phase 1 opens the release PR (version bump in `pyproject.toml`, changelog promotion). Phase 2 (after the PR is squash-merged) tags and publishes the GitHub release. The skill includes the release notes template ([Semver 2.0.0](https://semver.org/spec/v2.0.0.html), no `v` prefix).

---

## Changelog

Follow [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/). Focus on user impact, not implementation.

```markdown
## [Unreleased]

### Added
- **Feature Name** - What users can now do

### Changed
- **BREAKING: Change** - Migration path
    - Sub-item (4-space indent)

### Fixed
- Fixed symptom description
```

- Breaking changes: prefix `**BREAKING:**`
- One feature = one bullet
- Don't include: test updates, refactors without user impact

**On release:** Move items from `[Unreleased]` to `[X.Y.Z] - YYYY-MM-DD`. Add comparison link at bottom.

---

## Roadmap

When the user mentions deferred features ("add to roadmap", "let's do this later"), run `/roadmap`. The skill enforces the standard entry structure (Status / Complexity / Value / Description / Benefits / Prerequisites / Dependencies / Related), the status-progression vocabulary, and category placement (User-facing features / Code quality & validation / Technical enhancements) in `docs/roadmap.md`.

Completed entries move to **Recently completed** and stay there only until the next release ships; `/release` then deletes anything shipped in an earlier release. The changelog is the permanent record.

---

## Logging Levels

| Method | When to use |
|--------|-------------|
| `logger.step(n, total, msg)` | Major pipeline stages (always visible) |
| `logger.info(prefix, msg)` | Notable events: skipping a step for a known reason, replacing an artifact, key IDs returned by external systems |
| `logger.warning(prefix, msg)` | Something unexpected but recoverable; user should be aware |
| `logger.progress(prefix, msg)` | Download/upload progress that overwrites the current line (always visible) |
| `logger.verbose(prefix, msg)` | Implementation detail: exact file paths, intermediate values, internal state |
| `logger.debug(prefix, msg)` | Raw data dumps, backend selection attempts, very granular traces |

**`info` vs `verbose` rule of thumb:**

- "What happened?" (high-level outcome or decision) → `info`
- "How did it happen?" (implementation detail) → `verbose`

Examples:
- `"Version 26.06 already downloaded, using <path>"` → `info` (step was skipped)
- `"Previous ETag: abc123"` → `verbose` (internal state detail)
- `"Created Intune app: <id>"` → `info` (key result from external system)
- `"Content version: <cv_id>"` → `verbose` (intermediate internal ID)
- `"Downloading PSADT 4.1.7..."` → `info` (network action the user should see)
- `"Copying installer: setup.msi"` → `verbose` (internal file operation)

**Prefixes:** The prefix names the pipeline stage the message belongs to
(`DISCOVERY`, `BUILD`, `PACKAGE`, `UPLOAD`, `PROMOTE`, `INIT`, `UPSTREAM`). Shared
infrastructure modules log under their domain instead, so the same module
reads consistently regardless of which stage called it: `HTTP` for
transport (requests, retries), `AUTH`, `FILE`, `CACHE`, `CONFIG` (loading
and validation), `STATE`, `DETECTION` and `REQUIREMENTS` (the two generated
scripts), `PSADT` (the release cache), `MSI` and `MSIX` (installer
metadata). Don't invent a new prefix when a message fits an existing one;
`tests/test_logging.py` checks every call against this set.

**Format:** every line is `[PREFIX] message`; a warning prints as
`[PREFIX] WARNING: message` so it stands apart from the info lines around it.

---

## Console Output

Use ASCII-only in console output. Windows (cp1252, cp437) causes `UnicodeEncodeError` with Unicode.

**Avoid:** ✓ ✔ ✗ ✘ ⚠️ → ← • ●

**Alternatives:** `[OK]`, `[FAIL]`, `[WARNING]`, `->`, `-`

**Applies to:** print(), logging, CLI output. **Not:** docs, JSON/YAML, comments.

---

## Em Dashes

Never write an em dash (U+2014) anywhere in the repository: code, comments, docstrings, string literals, tests, docs, changelog, recipes, commit messages, or PR text. Restructure the sentence with a comma, colon, semicolon, or parentheses; pick the one that fits the meaning rather than swapping in a hyphen. En dashes (U+2013) follow the same rule; write numeric ranges with "to" or a hyphen.

In runtime strings an em dash is also a `Console Output` violation, since it can raise `UnicodeEncodeError` on a cp1252 console.

`tests/test_text_rules.py` fails on either dash in any file in the repository, new files included. It cannot see commit messages or PR text, so check those yourself. Where a test needs one of these characters, write it as a `\u` escape.

---

## Look-Alike Characters

When Python source needs a character that is easy to mistake for an ASCII one (a typographic quote, a no-break space, an en dash), write it as a `\u` escape behind a named constant with a comment naming the character, never as the raw character:

```python
RSQUO = "\u2019"  # right single quotation mark
```

Ruff's `RUF001`-`RUF003` reject the raw form for typographic single quotes, the en dash, and the no-break space. They do not catch typographic double quotes, so use the escape for those too.

---

## PowerShell Quoting

Any value interpolated into PowerShell source (generated `.ps1` files, PSADT command strings, `powershell -Command` scripts) goes through `napt/powershell.py`. Never hand-roll `.replace("'", "''")`: PowerShell also treats typographic quotes as string delimiters, and the helpers cover them.

- `ps_single_quote(value)`: returns the whole `'...'` literal. Use it wherever the surrounding PowerShell accepts a single-quoted string (paths, names, arguments).
- `ps_escape_double_quoted(value)`: returns escaped text for inside an existing `"..."`. Use it only when the string must stay double-quoted, such as a template placeholder inside a log message.

**Applies to:** recipe values, MSI/MSIX metadata, filenames, and paths. **Not:** values NAPT fully controls (booleans, integers, fixed enum strings).

---

## PSADT Reference

For PSAppDeployToolkit work, reference: `.claude_context/PSADT Reference Documentation 11.5.25/`

134+ functions, deployment concepts, config settings, exit codes. Covers v3.10.2, v4.0.0, latest.
