# Getting Started with Coding & Rust Build Swarms

Offload CPU-heavy Rust compilation and fan out parallel AI coding agents across
one or more repositories using **StateSet Sandbox** cloud pods — from the
**CLI**, **MCP** (Antigravity, Claude Code, Codex, Cursor), **TUI**, or **Rex**
— while reserving **0 local CPU/RAM slots**.

---

## How It Works

```text
Your Workstation (0 local CPU/RAM slots)
├── CLI:  buildr swarm run | fanout | code | fleet | verify | patches
├── MCP:  buildr mcp serve --profile swarm   (23 unified tools)
├── TUI:  buildr tui --view swarms           (View 16 live monitor)
└── Rex:  5 command-palette actions + --rex live split panes
                     │
                     ▼  HTTPS (base64 tarballs / CSI CoW snapshots)
StateSet Sandbox Cloud (isolated pods per worker)
├── Coding Swarms:  agy / claude-code / codex / gemini-cli / opencode
│     • Wave-by-wave DAGs, hard USD/token budgets, wave approval gates
│     • Optional zero-key-in-pod LLM Inference Gateway (--inference)
│     • Collects unified git diff patches locally (never auto-applied!)
│                     │
│                     ▼  (--auto-verify-rust or `buildr swarm verify`)
└── Rust Build Swarms: sandbox-rust (warm pools + CSI CoW cache + nextest/sccache)
      • Applies collected patches inside cloud /workspace only
      • Runs parallel check / clippy / test / verify across workspace crates
      • Local checkout stays 100% untouched until you run `git apply`
```

### Core Safety Guarantees
- **Zero local CPU/RAM reservations:** cloud swarms never consume local queue slots.
- **Local checkouts are never mutated:** AI coding agents work in isolated cloud
  sandboxes and save unified diffs under `~/.local/state/agent-builds/swarms/<id>/patches/`.
  Inspect cleanliness read-only with `buildr swarm patches <id> --check` before
  applying anything with `git apply`.
- **No blind retries:** every mutating submission takes a durable `request_key`,
  and uncertain outcomes are reconciled read-only (`buildr swarm reconcile <id>`).
- **Zero leaked sandboxes:** deterministic `session_id` tracking sweeps orphans on
  timeout, cancellation, or error.

---

## 1. Prerequisites & 2-Minute Setup

### Verify `buildr` and StateSet Sandbox connectivity

Make sure `buildr` is installed (`v0.30.0+`, pure Python 3.8+ stdlib, zero
runtime dependencies) and your StateSet Sandbox API key is configured via
`STATESET_API_KEY` or `~/.config/stateset/config.json`:

```sh
buildr --version
buildr swarm doctor --cwd /abs/path/to/your-repo
```

You should see:
- `API key configured: yes`
- `Controller /health reachable: yes`
- `Rust template available: yes`
- `Cloud Warm Pool: <N> ready ...`
- `Rex multiplexer: ... (installed=yes)`

### Speed up uploads with `.buildrignore` (Recommended)

In large repositories, add a `.buildrignore` file at the repo root to skip
non-build directories when syncing local dirty trees to cloud sandboxes:

```gitignore
docs/
assets/
bindings/
*.wasm
*.tar.gz
```

*(Standard `.git/`, `target/`, `node_modules/`, and `.venv/` build artifacts are
already excluded automatically.)*

### Configure LLM credentials for coding agents

To run AI coding agents (`agy`, `claude-code`, `codex`, `gemini-cli`,
`opencode`) inside cloud sandboxes, configure your provider secret in StateSet
Sandbox:

- **Recommended (Zero-Key-in-Pod Inference Gateway):** Store `ANTHROPIC_API_KEY`
  or `OPENAI_API_KEY` as a StateSet Sandbox org secret and pass
  `--inference anthropic`, `--inference openai`, or `--inference both` (or MCP
  `inference: {"anthropic": {}}`). The sandbox pod never sees the raw API key;
  StateSet's gateway signs requests server-side and can enforce
  `--max-output-tokens-per-hour`.
- **Org Secrets:** Store `GEMINI_API_KEY` / `ANTHROPIC_API_KEY` /
  `OPENAI_API_KEY` as org secrets in StateSet Sandbox for direct CLI auth.

---

## 2. Offload Rust Builds to the Cloud (0 Local CPU)

### Step 1: Plan offline (read-only, no network, no local `cargo`)

```sh
buildr swarm plan --cwd /abs/path/to/rust-repo --action verify --max-workers 4
```

This parses `Cargo.toml` locally, maps workspace crate dependencies into
parallel DAG waves, and shows peak cloud vCPUs vs `0` local CPU slots.

### Step 2: Run the cloud build swarm

```sh
buildr swarm run \
  --cwd /abs/path/to/rust-repo \
  --action verify \
  --max-workers 4 \
  --test-runner auto \
  --sccache auto
```

Useful flags:
- `--action check|clippy|test|build|verify` (`verify` runs check + clippy + tests in waves).
- `--test-runner auto|nextest|cargo` (`auto` uses `cargo-nextest` if present in `sandbox-rust`).
- `--sccache auto|on|off` (enables persisted `SCCACHE_DIR` across CoW snapshots).
- `--package <crate>` (repeatable) or `--release`.
- `--auto-fix` (automatically escalates failed Rust workers to an AI Fix Swarm that collects patches without mutating your local checkout).
- `--detach` (return the 12-char swarm handle immediately) or `--rex` (detach and open a live Rex watcher split).

### Step 3: Inspect logs & outcomes

```sh
buildr swarm show <SWARM_ID>
buildr swarm logs <SWARM_ID> --worker <WORKER_ID> --lines 120
```

---

## 3. Fan Out AI Coding Agents + Automatic Cloud Rust Verification

Use **`buildr swarm fanout`** (one-command shortcut) or **`buildr swarm code`**
(full control) to spin up parallel isolated coding sandboxes and automatically
verify their patches in `sandbox-rust`.

### Pattern A: Parallel subtasks with per-worker Rust verification

Fan out independent tasks into parallel coding sandboxes, then verify **each**
worker's patch in its own parallel `sandbox-rust` swarm:

```sh
# 1. Preview the DAG offline first (read-only)
buildr swarm fanout \
  --cwd /abs/path/to/rust-repo \
  --subtask "Add exponential backoff jitter to crates/http/src/retry.rs" \
  --subtask "Add input bounds validation in crates/cli/src/args.rs" \
  --provider claude-code \
  --inference anthropic \
  --rust-action verify \
  --rust-verify-strategy per_worker \
  --plan

# 2. Launch (omit --plan; add --detach or --rex to run asynchronously)
buildr swarm fanout \
  --cwd /abs/path/to/rust-repo \
  --subtask "Add exponential backoff jitter to crates/http/src/retry.rs" \
  --subtask "Add input bounds validation in crates/cli/src/args.rs" \
  --provider claude-code \
  --inference anthropic \
  --budget-usd 5 \
  --rust-action verify \
  --rust-verify-strategy per_worker \
  --detach
```

### Pattern B: Built-in multi-wave presets

List the 6 canonical DAG presets (`code-review`, `security-audit`,
`feature-ship`, `bug-triage`, `pr-hardening`, `commerce-ops`):

```sh
buildr swarm presets --live
```

Launch a `feature-ship` swarm (`design` → parallel `implement` + `test-spec` →
`verify`) with a human approval gate between waves and automatic `sandbox-rust`
verification at the end:

```sh
buildr swarm code \
  --cwd /abs/path/to/rust-repo \
  --preset feature-ship \
  --task "Implement rate-limit header parsing with unit tests" \
  --provider agy \
  --budget-usd 8 \
  --require-wave-approval \
  --auto-verify-rust \
  --rust-action verify \
  --rust-test-runner auto \
  --detach
```

### Pattern C: Direct Sandbox Execution Mode (`--direct`)

By default, `buildr swarm code` uses StateSet's server-side Managed Swarms API
(`--execution-mode managed`). Pass `--direct` (or `--execution-mode direct`) to
have Buildr orchestrate the wave DAG directly across isolated StateSet Sandboxes
via base64 `/files` staging and supervised `/processes`:

```sh
buildr swarm fanout \
  --cwd /abs/path/to/rust-repo \
  --task "Fix clippy warnings in src/lib.rs" \
  --direct \
  --provider claude-code \
  --inference anthropic \
  --verify-command "cargo check" \
  --rust-action test
```

When to use `--direct`:
- You want local wave-by-wave Buildr orchestration on any StateSet Sandbox backend
  (Kubernetes or local Docker) with CSI CoW base snapshots and `--inference`.
- You want per-worker `verify_command` retry loops and direct worker log
  streaming (`buildr swarm logs <SWARM_ID> --worker <WID>`).

### Live Control, Patch Review & Applying Safely

While a coding swarm is running:

```sh
# Watch live progress until completion (ideal in a Rex split pane)
buildr swarm watch <SWARM_ID>

# Inject live course-correction notes into running/pending workers
buildr swarm steer <SWARM_ID> --message "Keep all public function signatures backwards compatible"

# Unblock a paused wave approval gate
buildr swarm approve <SWARM_ID> --message "Design looks good, proceed to implementation"
```

After completion — **review before applying**:

```sh
# 1. Inspect collected patches, preview diffs, and dry-run `git apply --check` (read-only!)
buildr swarm patches <SWARM_ID> --check --diff

# 1b. Export a shareable Markdown/JSON run report (works for build, code, fix, and fleet swarms)
buildr swarm report <SWARM_ID> --check-patches --output swarm-report.md

# 2. (Optional) Re-verify any swarm's patches on sandbox-rust with custom cargo flags
buildr swarm verify <SWARM_ID> --action verify --release --test-runner auto --sccache auto

# 3. Apply a verified patch explicitly to your local working tree
git apply ~/.local/state/agent-builds/swarms/<SWARM_ID>/patches/<worker>.patch

# Or, for Managed Swarms, explicitly open a draft GitHub PR from the cloud patches:
buildr swarm pr <SWARM_ID> --title "Implement rate-limit header parsing"
```

---

## 4. Multi-Repo Fleets (Fan Out Across 2–16 Repos)

Run coding agents and/or Cloud Rust builds concurrently across multiple
repositories under a single durable fleet handle with a shared spend ceiling:

```sh
# Dry-run plan across two repos (auto-detects code+rust vs code vs build)
buildr swarm fleet \
  --repo /abs/path/to/rust-api \
  --repo /abs/path/to/python-sdk \
  --task "Harden timeout handling and add regression tests" \
  --provider claude-code \
  --inference anthropic \
  --fleet-budget-usd 12 \
  --dry-run

# Launch in parallel (max 4 repos concurrently by default)
buildr swarm fleet \
  --repo /abs/path/to/rust-api \
  --repo /abs/path/to/python-sdk \
  --task "Harden timeout handling and add regression tests" \
  --provider claude-code \
  --inference anthropic \
  --fleet-budget-usd 12 \
  --detach
```

You can also pass `--repo` multiple times to `buildr swarm fanout`, or supply a
JSON manifest (`--manifest fleet.json`) with per-repo `kind` (`code`, `build`,
`code+rust`), `preset`, `subtasks`, and `rust_action` overrides.

Check all patches collected across every repo in the fleet in one command:

```sh
buildr swarm patches <FLEET_ID> --check
```

---

## 5. Using the Unified MCP Server (AI Assistants & Agents)

`buildr mcp serve --profile swarm` exposes **24 unified tools** covering Rust
build swarms, AI coding swarms, multi-repo fleets, patch verification, run
reports, live steering/approval/PRs, and Rex.

### Generate client config

```sh
# Generic JSON (Antigravity, Claude Desktop, Cursor) — optionally paired with @stateset/sandbox-mcp
buildr mcp config --client json --profile swarm --allow-root /home/dom --include-sandbox-mcp

# Claude Code CLI
buildr mcp config --client claude-code --profile swarm --allow-root /home/dom

# Codex TOML
buildr mcp config --client codex --profile swarm --allow-root /home/dom
```

### All 24 MCP Tools

| Category | Tools |
| --- | --- |
| **Health & Offline Planning** *(read-only)* | `buildr_swarm_doctor`, `buildr_swarm_presets`, `buildr_swarm_plan`, `buildr_swarm_code_plan`, `buildr_swarm_caches`, `buildr_submission` |
| **Durable Cloud Execution** *(requires `request_key`)* | `buildr_swarm_submit`, `buildr_swarm_code`, `buildr_swarm_fleet`, `buildr_swarm_verify`, `buildr_swarm_fix` |
| **Monitoring, Reports & Patch Inspection** *(read-only)* | `buildr_swarm_get`, `buildr_swarm_list`, `buildr_swarm_wait`, `buildr_swarm_logs`, `buildr_swarm_patches`, `buildr_swarm_report` |
| **Live Operator Control** | `buildr_swarm_steer`, `buildr_swarm_approve`, `buildr_swarm_pr`, `buildr_swarm_cancel`, `buildr_swarm_reconcile` |
| **Rex Multiplexer** | `buildr_swarm_rex_status` *(read-only)*, `buildr_swarm_rex_open` *(explicit tab/split)* |

### Recommended Agent Workflow Over MCP

1. **Preflight:** Call `buildr_swarm_doctor` (and `buildr_swarm_code_plan` or
   `buildr_swarm_plan`) — zero local CPU, zero mutations.
2. **Submit once:** Call `buildr_swarm_code` (with `auto_verify_rust: true`,
   optional `execution_mode: "direct"`, optional `inference: {"anthropic": {}}`)
   or `buildr_swarm_submit` using a unique `request_key`.
   - If a network call times out or disconnects, check `buildr_submission` with
     the same `request_key` rather than inventing a new key.
3. **Poll read-only:** Loop `buildr_swarm_wait` (bounded ≤ 5s) + `buildr_swarm_get`
   / `buildr_swarm_logs`.
4. **Steer or approve if needed:** Call `buildr_swarm_steer` or
   `buildr_swarm_approve`.
5. **Verify & inspect:** Call `buildr_swarm_patches` with `check: true` (runs
   read-only `git apply --check`), optionally re-run `buildr_swarm_verify` on
   `sandbox-rust`, and only open a PR (`buildr_swarm_pr`) or apply locally once
   reviewed.

---

## 6. Using from Within Rex & the TUI

### One-Time Rex Setup

Add one line to `~/.config/rex/init.lua`:

```lua
dofile("/home/dom/agent-builds/docs/rex-swarms.lua")
```

Validate and reload without disturbing open panes:

```sh
rex config check
rex config reload
rex actions | grep buildr_
```

This registers **5 Rex command-palette actions**:
- `buildr_swarms_dashboard` — open View 16 Cloud Swarms TUI in a new Rex window.
- `buildr_rust_verify` — open a right split running `buildr swarm run` on `sandbox-rust`.
- `buildr_code_fanout` — prompt for `task` (plus optional `preset`, `provider`,
  `execution_mode`, `inference`, `rust_verify_strategy`, `budget_usd`) and open
  a right split running `buildr swarm fanout`.
- `buildr_swarm_verify_patches` — verify a completed swarm's patches on
  `sandbox-rust` in a right split.
- `buildr_swarm_watch` — attach a live watcher split to any `<SWARM_ID>`.

### Launching & Monitoring from Rex CLI

```sh
# Check Rex detection & sessions (read-only)
buildr swarm rex status

# Open View 16 Cloud Swarms TUI directly in Rex
buildr swarm rex dashboard --split right

# Launch any swarm and automatically open a live Rex watcher split
buildr swarm fanout --cwd /abs/path/to/rust-repo --task "..." --rex --rex-split right
buildr swarm run --cwd /abs/path/to/rust-repo --action verify --rex

# Or open the standalone terminal dashboard anywhere (Rex, Ghostty, Herdr, tmux)
buildr tui --view swarms
```

Inside **View 16 (`Cloud Swarms`)**, press `a` to approve a paused wave gate on
the selected swarm, `r` to refresh, `V` to switch views, and `q` to quit
(running cloud swarms keep executing unaffected).

---

## 7. Operational Playbook & Troubleshooting

- **Disconnected mid-run or `state=uncertain`?** Never blindly re-submit. Query
  remote cloud truth read-only:
  ```sh
  buildr swarm reconcile <SWARM_ID>
  ```
- **Need to abort immediately and stop all cloud pods?**
  ```sh
  buildr swarm cancel <SWARM_ID>
  ```
- **First build slower than later builds?** On a cold node or cache miss, GKE
  autoscales capacity and warms a CSI CoW base snapshot (`warm_pool_ready` scales
  up automatically). Subsequent runs reuse the warm pool + CoW snapshot with
  incremental local dirty-tree sync (typically seconds).
- **Coding agent prints `Authentication required` in `buildr swarm logs`?**
  Configure your org secret (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or
  `GEMINI_API_KEY`) in StateSet Sandbox, and pass `--inference anthropic` (or
  `openai` / `both`) so pods authenticate cleanly without raw keys in pod env.
- **Want standalone StateSet Managed Swarm CLI flags too?** `@stateset/sandbox-cli`
  also exposes `stateset swarm managed --preset ... --base-sandbox ... --fork-from-base --image ... --cpus ... --memory ... --collect-patches`.

## Further Reference
- Detailed architecture & CLI flags: [docs/CODING_AND_RUST_SWARMS.md](CODING_AND_RUST_SWARMS.md)
- Cloud Rust Build Swarm internals & cache tiers: [docs/swarm-builds.md](swarm-builds.md)
- Rex Lua plugin source: [docs/rex-swarms.lua](rex-swarms.lua)
- Agent skill prompt: [examples/skills/rust-build-swarm/SKILL.md](../examples/skills/rust-build-swarm/SKILL.md)
