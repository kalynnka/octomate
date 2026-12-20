---
title: Testing & Checks
description: Running pytest, ruff, ty, Trunkline tests, live trigger checks, and the strict native sandbox integration suite.
---

Octomate enforces fast local feedback paired with strict CI gates across Python packages (`octomate`, `cli`, `protocol`), `Trunkline`, and the documentation site.

## 1. Python checks (`pytest`, `ruff`, `ty`)

During development, run only the tests affected by your changes; run the full suite before opening a PR:

```sh
uv run pytest tests/path/to/test_module.py              # targeted test run
uv run pytest -n 2 --dist worksteal --durations=25      # CI-equivalent parallel run
uv run ruff format <paths> && uv run ruff check <paths> # pass paths explicitly
uvx ty==1.0.0 check --python .venv/bin/python <paths>   # required type checker
```

Key testing rules:

- **Explicit paths for `ruff`:** never format the entire repository in a behavior PR; pass only the files you touched.
- **Type checking with `ty`:** fix underlying types cleanly rather than using `cast` or bare `# type: ignore`. Line-specific `# type: ignore[ty:<rule>]` suppressions are reserved for genuine ruff conflicts, runtime inaccuracies, or intentionally invalid test inputs.
- **Isolated in-memory DB:** pytest binds an in-memory SQLite URL with `PRAGMA foreign_keys=ON` and a per-test temporary working directory. Use the `in_memory_engine` fixture and parent helpers (`tests.support.managers.a_thread`, `a_user`, `a_project`) rather than minting bare parent UUIDs.
- **Shared fakes:** `tests/support/` provides a recording `ChannelInk`, scripted agents at both the tentacle and model layers, in-memory manager fakes, and canonical run scenarios (`tests/support/scenarios.py`).
- **Timeouts:** each test enforces a 180-second timeout (including setup/teardown) and dumps thread stacks if stalled.

## 2. Live trigger checks (`tests/trigger/`)

Live model calls and real chat-platform replays live under `tests/trigger/` behind `@pytest.mark.trigger` and are excluded from normal `pytest` runs.

- Chat replays read a gitignored `trigger.yaml` in the repo root alongside your deployment's `tentacles.yaml`:

```yaml
trigger:
  napcat:
    chat_id: "123456789"
    user_id: "123456789"
  artifact:
    artifact_id: "019a0000-0000-7000-8000-000000000001"
    title: "Architecture diagram"
    provider_name: "Diagrams"
    viewer_url: "https://console.example.com/artifacts/019a0000-0000-7000-8000-000000000001"
```

- Run `uv run pytest tests/trigger -k artifact` to post a saved artifact card preview in each configured channel.
- Run `uv run pytest tests/trigger/test_inkling.py` to test structured replies and mentions against the configured model (sends nothing to any chat platform).

## 3. Native sandbox integration suite

To verify the filesystem and environment boundaries enforced by each agent harness's native sandbox (`Claude Code`, `Codex`, `DeepSeek`, `Inkling`), run the opt-in integration suite from an ordinary terminal outside any enclosing agent sandbox:

```sh
uv run --no-sync pytest tests/integration/native_sandbox --native-sandbox -ra --junitxml=/tmp/native-sandbox.xml
```

- Ordinary pytest collection skips this suite automatically. Filter to a single harness with `-k claude`, `-k codex`, `-k deepseek`, or `-k inkling`.
- `DeepSeek` requires `DSH_TEST_EXECUTABLE` pointing to an installed CLI supporting Remote API and `--no-open`.
- All model responses are scripted locally — no paid model API or chat platform is called. Each shell probe first verifies the canary is readable/writable outside the sandbox so a broken fixture cannot report a false pass.
- In GitHub Actions, trigger **Actions → Checks → Run workflow** with `integration_tests` enabled to execute per-harness macOS jobs and upload JUnit reports.

## 4. `Trunkline` UI & Docs checks

```sh
pnpm --dir trunkline test            # Node unit tests (CI gate)
pnpm --dir trunkline test:browser    # Headless Playwright Chrome layout & interaction tests
```

```sh
uv run --no-sync python docs/scripts/generate_api.py --check
pnpm --dir docs check                # Astro / TypeScript check
pnpm --dir docs build                # Production Starlight build + Pagefind index
```

## 5. How CI splits jobs

| Workflow | Trigger | What it verifies |
|---|---|---|
| `checks.yml` | Python (`octomate/`, `cli/`, `protocol/`, tests) | Ruff, `ty`, parallel pytest across Python 3.12 & 3.13, builds all 3 wheels and installs them in throwaway envs |
| `trunkline.yml` | `trunkline/` changes | Lint, typecheck, Node unit tests, production bundle |
| `docs.yml` | Every PR to `main` & push to `main` | Regenerates static Griffe API pages, runs `astro check`, builds Starlight site |
| `pr-title.yml` | Every PR | Enforces Conventional Commit PR title format |
