# Distribution Notes

This repo is intended to be the public source distribution for
ModelNumquamOblita.

## Python and desktop artifacts

- The Python wheel is a runnable headless runtime, MCP sidecar, import CLI, setup CLI, Headless Curation Room (`mno-curate` + run-bound `mno-curation-mcp`), and Hermes adapter lifecycle CLI (`mno-hermes`). It includes the runtime web UI and packaged Hermes plugin files and uses platform user state outside `site-packages`.
- The source distribution contains the public source tree plus an empty runtime skeleton. It must never contain a populated store, WAL/SHM file, trace, checkpoint, or private research tree.
- The Electron desktop application is a separate artifact with a managed Python runtime. It must be built per target OS; no desktop installer is implied by the Python wheel.
- Exported integration launchers call installed `mno-runtime` and `mno-agent-mcp` commands. They never embed the builder's checkout and never install dependencies at launch time.

See [Compatibility and Support](docs/COMPATIBILITY_AND_SUPPORT.md) for the claimed host matrix.

## What Should Ship

- `engine/`
- `app/desktop/`
- `tools/`
- `tests/`
- `skills/`
- `docs/`
- launch and setup scripts
- root metadata files such as `README.md`, `LICENSE`, `SECURITY.md`,
  `CONTRIBUTING.md`, `LLMS.md`, and `pyproject.toml`
- the empty `runtime/` workspace skeleton and `.gitkeep` files
- generated public visual exports under `docs/visuals/exports/`
- canonical WSS documentation such as `docs/WORK_SESSION_SCRATCHPAD.md`

## What Should Not Ship

- populated memory stores
- populated WSS scratchpad sidecars
- private source datasets
- generated checkpoint files
- local setup reports
- desktop `.runtime-cache/`
- desktop `dist/`, `out/`, or bundled runtime output
- copied dependency folders
- private agent configs
- benchmark debris or local audit reports

## Release Smoke Commands

Run these before publishing a release branch:

```bash
python tools/setup_local.py --plan-only
python tools/run_live_runtime.py --setup-mode --plan-only
python tools/run_mcp_server.py --help
python -m pytest -q
npm run desktop:test --prefix app/desktop
python -m build --outdir runtime/tmp/release-dist
python tools/verify_distribution_artifacts.py --dist-dir runtime/tmp/release-dist --work-root runtime/tmp/artifact-proof
```

Passing a narrow smoke test is not enough to call the repo release-ready. The
public branch should be clean, cloneable, documented, and test-green.

## v0.2.2 temporal distribution notes

The temporal contract requires `tzdata` in supported Windows and minimal-container distributions so IANA timezone rules remain available. Package verification must prove a durable-store temporal smoke: capabilities advertise the temporal flags, server clock facts render, a source-backed structured schedule/list/get/resolve sequence works, and the heartbeat poll remains read-only. Do not package populated provisional stores, SQLite WAL/SHM files, receipts, delivery telemetry, logs, or backups.

Release documentation must describe temporal notes as provisional facts. A package must not claim a scheduler, notification engine, background daemon, model wake-up, or action executor. See [API](docs/API.md#temporal-context-and-operations) and [release notes](docs/RELEASE_NOTES_v0.2.2.md).

## v0.2.4 Hermes adapter distribution notes

The wheel and sdist must contain `engine/integrations/hermes_plugin/{plugin.yaml,__init__.py,adapter.py}` plus the `mno-hermes` entry point. Artifact verification must prove those files and the entry point from an isolated install.

The supported product pair is MNO Python 3.12+ with Hermes Agent v0.19.0. The copied plugin is stdlib-only and imports under Hermes's Python 3.11/3.12/3.13 range, but the MNO package itself still requires Python 3.12+. Release claims remain limited to the operating system and real Hermes lifecycle actually tested.

## Lean memory distribution notes

MNO v0.3.0 adds packet verification, a source-linked MCP draft shortcut, and source-selection summary support using the existing Python runtime. It adds no model, inference service, runtime dependency, schema migration, or background worker. The supported artifact/host scope remains the v0.2.4 baseline; consult [GitHub Releases](https://github.com/EmergentKnowledgeGroup/ModelNumquamOblita/releases) for publication status and verified artifacts.

Release checks must exercise optional `answer_claims` and compact verification, `integration.learning.propose` remaining pending human review with mutation policy enforced, and selected-summary source references. Keep learning drafts and their persisted evidence excerpts/citations private like other review-queue content; do not package them. The release includes the existing Hermes automatic adapter, with no native OpenClaw hook. See [v0.3.0 release notes](docs/RELEASE_NOTES_v0.3.0.md).

## Source recall in v0.4.0

GitHub release assets are the headless wheel, source distribution, and SHA-256 checksums. The optional `source-encoder` Python extra installs the CPU encoder libraries. Supply the model separately. Source selection can use a local cache or a caller-provided callback. See the [release notes](docs/RELEASE_NOTES_v0.4.0.md) for configuration and upgrade details.
