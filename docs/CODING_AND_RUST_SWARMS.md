# Unified AI Coding Swarms + Cloud Rust Builds (CLI, MCP, and Rex)

> New to swarms? Start with the step-by-step
> [Getting Started Guide](GETTING_STARTED_SWARMS.md).

Buildr unifies **StateSet Sandbox** managed coding-agent swarms and **Cloud Rust
Build Swarms** under a single zero-dependency CLI, stdio MCP server, terminal
dashboard (View 16), and first-class **Rex** integration — while reserving **0
local CPU/RAM slots**.

## What It Orchestrates

1. **Multi-Agent AI Coding Swarms (`mode=code`)**:
   - Fan out parallel AI coding agents (`agy`, `claude-code`, `codex`,
     `gemini-cli`, `opencode`) over any local git repository (dirty working
     trees synced via `.buildrignore`-filtered CSI base snapshots) or clean
     remote repo.
   - Supports StateSet's 6 canonical presets (`code-review`, `security-audit`,
     `feature-ship`, `bug-triage`, `pr-hardening`, `commerce-ops`) or custom
     DAG worker manifests (`depends_on`, per-worker provider/model/effort/egress,
     hard USD/token budgets, wave approval gates, sidecars).
   - Supports both **Managed Cloud Swarms** (`--execution-mode managed`, default)
     and **Direct Cloud Sandbox Fan-Out** (`--direct` / `--execution-mode direct`,
     wave-by-wave Buildr orchestration directly over StateSet Sandboxes via
     base64 `/files` staging and supervised `/processes`, ideal for any backend
     or custom harness workflows).
   - Supports **zero-key-in-pod LLM Inference Gateway** routing via
     `--inference anthropic|openai|both` (`--inference-secret`,
     `--max-output-tokens-per-hour`, or MCP `inference: {"anthropic": {}}`) so
     provider API keys never enter sandbox pod environments.
   - Collects unified git diffs locally under
     `~/.local/state/agent-builds/swarms/<id>/patches/` — **never auto-mutates
     your local checkout**.

2. **Closed-Loop Cloud Rust Patch Verification (`mode=build` with `patch_files`)**:
   - Pass `--auto-verify-rust` on `buildr swarm code` (or run
     `buildr swarm verify <coding_swarm_id>` afterwards).
   - Spins up isolated `sandbox-rust` pods (`0` local CPU/RAM slots, demand
     warm pools, CSI CoW snapshot caches, optional `cargo-nextest` + `sccache`),
     applies collected patches strictly inside cloud `/workspace`, and runs
     parallel `check`/`clippy`/`test`/`verify`.
   - Inspect local patch cleanliness read-only with
     `buildr swarm patches <id> --check` (`git apply --check`, zero mutations).

3. **Multi-Repo Fleets (`mode=fleet`)**:
   - Fan out coding swarms and/or Cloud Rust build swarms across 1–16
     repositories under one durable fleet handle (`buildr swarm fleet`).
   - Enforces combined `fleet_budget_usd`, bounded `max_parallel_repos`,
     aggregated patch collection, and unified cancellation/reconciliation.

## CLI Quick Reference

```sh
# 1. Inspect sandbox health, warm pools, Cargo workspace, and Rex environment
buildr swarm doctor --cwd /abs/path/to/repo

# 2. List built-in multi-agent coding presets
buildr swarm presets

# 2b. One-command fan-out (parallel coding subtasks + per-worker or combined sandbox-rust builds)
buildr swarm fanout --cwd /abs/path/to/rust-repo \
  --subtask "Add bounded retry jitter to crates/http" \
  --subtask "Tighten CLI flag validation in crates/cli" \
  --rust-verify-strategy per_worker \
  --detach

# 3. Plan & launch a coding swarm with automatic Cloud Rust verification
buildr swarm code --cwd /abs/path/to/rust-repo \
  --preset feature-ship \
  --task "Add bounded retry jitter with unit tests" \
  --provider claude-code \
  --budget-usd 5 \
  --auto-verify-rust --rust-action verify --rust-test-runner auto \
  --plan

buildr swarm code --cwd /abs/path/to/rust-repo \
  --preset feature-ship \
  --task "Add bounded retry jitter with unit tests" \
  --provider claude-code \
  --budget-usd 5 \
  --auto-verify-rust --rust-action verify --rust-test-runner auto \
  --detach

# 4. Live control, patch inspection, and standalone Rust patch verification
buildr swarm watch <SWARM_ID>
buildr swarm steer <SWARM_ID> --message "Keep public API backwards compatible"
buildr swarm approve <SWARM_ID> --message "Proceed to implementation wave"
buildr swarm patches <SWARM_ID> --check
buildr swarm verify <SWARM_ID> --action verify --test-runner auto --sccache auto

# 5. Fan out across multiple repositories in parallel
buildr swarm fleet \
  --repo /abs/path/to/repo-a \
  --repo /abs/path/to/repo-b \
  --kind code+rust \
  --task "Fix clippy warnings and tighten error handling" \
  --fleet-budget-usd 10 \
  --detach
```

## Unified MCP Server (Across Buildr & StateSet Sandbox)

Print ready-to-use configuration for any client:

```sh
buildr mcp config --client json --profile swarm --allow-root /home/dom
buildr mcp config --client agy --profile swarm --allow-root /home/dom --include-sandbox-mcp
buildr mcp config --client claude-code --profile swarm --allow-root /home/dom
buildr mcp config --client codex --profile swarm --allow-root /home/dom
```

Tools exposed under `buildr mcp serve --profile swarm`:
- **Planning & Health (read-only)**: `buildr_swarm_doctor`,
  `buildr_swarm_presets`, `buildr_swarm_plan`, `buildr_swarm_code_plan`,
  `buildr_swarm_caches`, `buildr_submission`
- **Durable Cloud Execution (`request_key`)**: `buildr_swarm_code`,
  `buildr_swarm_fleet`, `buildr_swarm_verify`, `buildr_swarm_submit`,
  `buildr_swarm_fix`
- **Monitoring, Reports & Patch Inspection (read-only)**: `buildr_swarm_get`,
  `buildr_swarm_list`, `buildr_swarm_wait`, `buildr_swarm_logs`,
  `buildr_swarm_patches`, `buildr_swarm_report`
- **Live Operator Control**: `buildr_swarm_steer`, `buildr_swarm_approve`,
  `buildr_swarm_pr`, `buildr_swarm_cancel`, `buildr_swarm_reconcile`
- **Rex Multiplexer**: `buildr_swarm_rex_status` (read-only),
  `buildr_swarm_rex_open` (explicit tab/split launch)

## Using from Within Rex

```sh
# Check Rex detection, active REX_BLOCK, and sessions (read-only)
buildr swarm rex status

# Open Buildr Cloud Swarms TUI (View 16) in a Rex tab or right split
buildr swarm rex dashboard --cwd /abs/path/to/repo --split right --ratio 40

# Watch any coding, fleet, or Rust build swarm live in a Rex pane
buildr swarm rex watch <SWARM_ID> --split right --ratio 40

# Or submit and open a Rex watcher pane in one command (opt-in --rex)
buildr swarm code --cwd /abs/path/to/repo --preset feature-ship --task "..." --auto-verify-rust --rex

# Wire Rex command palette actions & optional keybindings in ~/.config/rex/init.lua
buildr swarm rex init-lua >> ~/.config/rex/init.lua
rex config reload
rex do buildr_swarms_dashboard
```
