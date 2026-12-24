# Plan Deviations

Per Section 0.3 rule 10 of [`docs/guard/BUILD_PLAN.md`](guard/BUILD_PLAN.md), any conflict between
the build plan and reality is documented here with the smallest safe deviation.

## 2026-11-23 — Repository structure (M0)

- **Plan assumption (Section 0.2 & M0):** Expected an existing `ablate/` package containing
  Ablate Gate (`ablate/world/retail/`, `ablate/oracle/contracts.py`, `ablate/console/`,
  `deploy/cloud_run_job.sh`) and a CLI command `ablate gate check --out runs/demo`.
- **Actual repository state:** This repository contains the existing Ablate transactional MCP
  staging proxy (`ablate_tx/`, `services/`, `agent/`, `ui/`, `tests/`) with no `ablate/` package
  or `ablate gate check` command.
- **Smallest safe deviation (confirmed with owner):**
  1. Add the new `ablate/` package (`ablate/cli.py`, `ablate/guard/`, `ablate/world/billing/`)
     alongside `ablate_tx/`, `services/`, `agent/`, and `ui/`, leaving all existing modules and
     tests untouched and green.
  2. Expose both `ablate guard` and `ablate gate` CLI groups via `ablate.cli:main`. `ablate gate`
     currently documents/wraps the existing `ablate_tx` transactional proxy entry point until/if
     the standalone Gate module is merged into this repo.
  3. In CI (`.github/workflows/ci.yml`), run `ruff check ablate tests/guard` (new code only, per
     M0.2) and `pytest tests/guard -m "not live"`. The legacy `tests/test_*.py` suite targets the
     live `ablate_tx` server (`python run_all.py` on `localhost:8000`) and is left untouched.
  4. Locally on Windows, `uv` is not installed, so verification uses `.venv\Scripts\python.exe -m ...`
     while `pyproject.toml` and CI remain fully `uv`-compatible.

## 2026-11-23 — `agent-fence` reference source (M3)

- **Plan note (Section 0.2):** Suggested reading `github.com/Sivaguru-2008/agent-runtime`
  (`agent-fence/src/fence.ts`, `docs/specs/fence-protocol.md`, `docs/specs/fence-state-machine.md`)
  before porting its semantics to Python.
- **Actual workspace state:** That external repository is not checked out in this workspace.
- **Smallest safe deviation:** Implement the fence state machine directly from the complete
  specification in Section 2.3 and M3 of `docs/guard/BUILD_PLAN.md`, citing `agent-fence` in module
  comments and noting the deliberate fail-closed difference for `IRREVERSIBLE` tools.
