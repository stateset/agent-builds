# Cloud Rust Build Swarms (StateSet Sandbox)

Offload CPU-heavy Rust compilation, linting, testing, and optional agentic fix
loops from your local workstation to a parallel swarm of
[StateSet Sandbox](https://sandbox.stateset.app) cloud pods — through Buildr's
CLI, TUI, and stdio MCP server — while reserving **zero local CPU/RAM slots**.

```text
Coding Agent (Claude Code / Codex / Cursor / Antigravity)
       │  MCP stdio (`buildr mcp serve` or `--profile swarm`)
       ▼
Buildr Cloud Swarm Coordinator  (0 local CPU/RAM slots; isolated swarms.sqlite3)
  ├─ Pure-Python Cargo.toml workspace discovery & wave sharding (no local cargo)
  ├─ Clean archive / incremental dirty-tree delta sync (excludes target/ & .git/)
  └─ HTTPS REST API (stdlib urllib, Idempotency-Key, zero auto-retry)
       │
       ▼
StateSet Sandbox API (https://api.sandbox.stateset.app/api/v1)
  ├─ Mode 1: Parallel `sandbox-rust` workers (CoW CSI snapshot / repo cache hot-fork)
  │          CARGO_HOME=/workspace/.cargo  CARGO_TARGET_DIR=/workspace/target
  │          Supervised processes -> live incremental logs + parsed rustc diagnostics
  └─ Mode 2: Managed Cloud Swarms (`POST /api/v1/swarms`) for failing crates
             verify_command oracle loops -> unified git patches saved locally
```

## Quick start

1. Configure your StateSet Sandbox API key (never committed or logged). Buildr
   honors `STATESET_API_KEY`, `STATESET_BASE_URL` / `STATESET_API_URL`, and —
   when those env vars are unset — falls back read-only to your existing
   `stateset-sandbox` CLI profile (`~/.config/stateset-sandbox-nodejs/config.json`,
   respecting `STATESET_PROFILE`):

```sh
export STATESET_API_KEY="sk-sandbox-your-api-key"
# Optional: point at a self-hosted controller
# export STATESET_BASE_URL="https://sandbox.example.com"
```

2. Verify connectivity, the `rust` sandbox template, and your local Cargo workspace
   (read-only, creates no state):

```sh
buildr swarm doctor --cwd /absolute/path/to/rust-repo
buildr swarm plan --cwd /absolute/path/to/rust-repo --action verify --max-workers 4
```

3. Offload a parallel Rust build/test swarm to the cloud:

```sh
# Parallel cargo check + clippy + per-crate tests across up to 4 cloud workers (4 vCPU / 8 GiB each)
buildr swarm run --cwd /absolute/path/to/rust-repo --action verify --max-workers 4 --cpus 4 --memory 8Gi

# Detach and watch in the Buildr TUI (press V -> "Cloud swarms") or via CLI
buildr swarm run --cwd /absolute/path/to/rust-repo --action test --detach
buildr swarm list
buildr swarm show SWARM_ID
buildr swarm logs SWARM_ID --follow
```

4. Escalate build/test failures to an Agentic Fix Swarm (Mode 2):

```sh
buildr swarm fix SWARM_ID --provider agy --budget-usd 5.0 --wait
buildr swarm patches SWARM_ID
# Inspect patches first, then apply explicitly if satisfied:
# git apply ~/.local/state/agent-builds/swarms/FIX_ID/patches/<worker>.patch
```

Or pass `--auto-fix --fix-budget-usd 5.0` directly to `buildr swarm run` so failed
deterministic workers automatically launch a bounded Mode 2 fix swarm.

## MCP server setup

All 10 `buildr_swarm_*` tools are available in the standard Buildr MCP server
(`buildr mcp serve`), or as a focused standalone Rust Build Swarm MCP server
using `--profile swarm`:

```json
{
  "mcpServers": {
    "buildr-rust-swarm": {
      "command": "/absolute/path/to/buildr",
      "args": ["mcp", "serve", "--profile", "swarm", "--allow-root", "/absolute/path/to/repos"],
      "env": {
        "STATESET_API_KEY": "sk-sandbox-your-api-key"
      }
    }
  }
}
```

For Claude Code:

```sh
claude mcp add buildr-rust-swarm \
  -e STATESET_API_KEY="$STATESET_API_KEY" \
  -- /absolute/path/to/buildr mcp serve --profile swarm --allow-root /absolute/path/to/repos
```

Because syncing local uncommitted edits requires reading your workstation's
working tree, this server runs locally over stdio rather than as a hosted remote
HTTP endpoint. Append `--read-only` to expose only the inspection and offline
planning tools.

### MCP tools

| Tool | Mode | Behavior |
| --- | --- | --- |
| `buildr_swarm_plan` | Read-only | Pure-Python `Cargo.toml` workspace discovery & wave plan; zero network calls, zero local `cargo` runs |
| `buildr_swarm_submit` | Mutation (`request_key`) | Offload `check`, `clippy`, `test`, `build`, `verify`, or `custom` worker DAG to cloud `sandbox-rust` pods |
| `buildr_swarm_get` | Read-only | Swarm status, per-worker exit codes, parsed `rustc`/test diagnostics, cache/sync stats, artifacts, patches |
| `buildr_swarm_list` | Read-only | Bounded list of cloud build swarms without initializing state |
| `buildr_swarm_wait` | Read-only (`wait` lane) | Bounded polling (at most 5s) across 1–16 swarm handles without cancelling or retrying |
| `buildr_swarm_logs` | Read-only | Bounded tail of one worker's captured log (or `_controller`), marked `untrusted_output: true` |
| `buildr_swarm_cancel` | Mutation | Explicitly cancel active swarm, kill remote supervised processes, and stop cloud sandboxes |
| `buildr_swarm_reconcile` | Mutation | Read-only cloud query to recover state after controller exit or uncertain network outcomes; never retries |
| `buildr_swarm_fix` | Mutation (`request_key`) | Escalate failed Rust targets to a StateSet Managed Swarm (`POST /api/v1/swarms`) with `verify_command` loops and patch collection |
| `buildr_swarm_caches` | Read-only | List locally tracked warm CoW repo caches and CSI snapshots |

`buildr_submission` is also included in `--profile swarm` so agents can inspect
durable `request_key` receipts after reconnecting.

An example reusable agent skill is provided at
[examples/skills/rust-build-swarm/SKILL.md](../examples/skills/rust-build-swarm/SKILL.md)
(installable into `~/.agents/skills/rust-build-swarm/SKILL.md` so coding agents
automatically prefer cloud Rust build swarms over local `cargo` invocations).

## Two swarm modes

### Mode 1: Deterministic Rust Build Swarm (default — zero LLM tokens)
- Discovers Cargo workspace crates and internal path dependencies directly from
  `Cargo.toml` without spawning local `cargo` processes.
- Shards crates across up to `max_workers` parallel `sandbox-rust` pods
  (default `4 vCPU / 8 GiB`, configurable up to e.g. `8 vCPU / 32 GiB`).
- Runs each build via StateSet Sandbox **supervised processes**
  (`POST /api/v1/sandbox/:id/processes`) so builds survive HTTP disconnects and
  can run past the 10-minute synchronous `/execute` cap.
- Streams stdout/stderr incrementally to private local logs and parses
  structured `rustc` errors (`error[E0...]`, file/line locations, warnings) and
  `cargo test` / `cargo-nextest` failure lists and summaries into JSON.
- Supports opt-in `--test-runner cargo|nextest|auto` (default `cargo`;
  automatically upgrades `cargo test` to `cargo nextest run` in `auto` mode
  when `cargo-nextest` is installed in the cloud pod, keeping `cargo test` for
  `--doc`) and opt-in `--sccache off|auto|on` (default `off`; sets
  `RUSTC_WRAPPER=sccache`, `SCCACHE_DIR=/workspace/.cache/sccache`, and
  `CARGO_INCREMENTAL=0` when active).
- Surfaces live read-only Cloud Warm Pool status (`GET /api/v1/pool/overview`)
  in `buildr swarm doctor` and TUI View 16 (`Cloud swarms`).
- Optionally downloads built binaries (`artifacts: ["target/release/my-bin"]`)
  with SHA-256 verification and strict path-traversal rejection.

### Mode 2: Agentic Build-and-Fix Swarm (opt-in)
- Escalates failing build workers (with their failing `cargo` command, parsed
  compiler errors, failed test names, and bounded log tail) into a **StateSet
  Managed Cloud Swarm** (`POST /api/v1/swarms`).
- Configures each coding-agent worker (`agy`, `claude-code`, `codex`,
  `gemini-cli`, or `opencode`) with a deterministic `verify_command` oracle loop,
  `package-registries` egress (`crates.io` allowlisted), hard `budget.max_usd`
  cap, and `collect_git_patches: true`.
- Saves verified unified diffs under `~/.local/state/agent-builds/swarms/<id>/patches/`
  and **never auto-applies patches** to your local checkout.

## CoW caching and incremental local dirty-tree sync

Every cloud worker sets `CARGO_HOME=/workspace/.cargo` and
`CARGO_TARGET_DIR=/workspace/target` (plus `SCCACHE_DIR=/workspace/.cache/sccache`
when `--sccache` is enabled) so Cargo's crate cache, compiled `target/`
artifacts, and optional sccache objects live inside the snapshotted `/workspace`
mount.

Three cache tiers are supported via `--cache` / `cache_mode`:

1. **`repo_cache`** — Resolves/warms/hot-forks a StateSet per-repo CoW build
   cache (`/api/v1/caches/repos`) for HTTPS repositories, then overlays your
   local uncommitted edits on top of the cache's commit.
2. **`snapshot`** — Works for **private or unpushed local repos with zero cloud
   git credentials**. Uploads a clean source archive (excluding `target/` and
   `.git/`) once to a durable seed sandbox, warms `cargo fetch`, captures a CSI
   `VolumeSnapshot`, and hot-forks parallel workers from it. Subsequent runs
   with the same `Cargo.lock` + `Cargo.toml` hash fork directly from that
   snapshot and upload only a tiny incremental overlay (`delta.tar.gz` + deleted
   paths list), preserving untouched file mtimes for fast incremental `cargo`
   recompiles.
3. **`auto` (default)** — Uses an existing warm `repo_cache` if available, else
   uses/warms a `snapshot` cache, and gracefully falls back to ephemeral
   `sandbox-rust` pods if durable snapshots are disabled on the deployment.
4. **`none`** — Always creates fresh ephemeral `sandbox-rust` pods.

### Excluding non-Rust monorepo paths with `.buildrignore`

Archive and incremental git-delta sync always exclude `target/`, `.git/`,
`node_modules/`, `.venv/`, and `.gitignore` matches. In polyglot monorepos,
place a `.buildrignore` file in the Cargo workspace root (`--cwd`) using
`.gitignore`-style patterns (including directory rules like `docs/`, globs like
`bindings/*` or `*.wasm`, and `!` negation) to skip large non-Rust trees from
cloud uploads without modifying `.gitignore`.

## Safety, state isolation, and compatibility

- **Zero local CPU/RAM reservations**: cloud swarms do not reserve local Buildr
  slots and never block local queue jobs.
- **Zero impact on `queue.sqlite3`**: swarm state and cache metadata live in an
  isolated WAL database (`<state-root>/swarms.sqlite3`, mode `0o600`), leaving
  `queue.sqlite3` at `SCHEMA_VERSION=2` with full compatibility for existing
  Buildr runners.
- **Read-only inspection**: `buildr swarm list`, `show`, `logs`, `caches`,
  `plan`, `doctor`, and TUI View 16 (`Cloud swarms`) never initialize or mutate
  state and never initiate unrequested cloud mutations.
- **Never auto-retry unknown outcomes**: mutations carry `Idempotency-Key`
  headers and MCP calls bind durable `request_key` entries. Ambiguous transport
  or 5xx errors stay `uncertain` until explicitly inspected with
  `buildr swarm reconcile`. Every cloud sandbox created for a swarm is also
  tagged with a deterministic UUIDv5 `session_id` so create-timeout orphans are
  swept automatically on cleanup, surfaced by `buildr swarm reconcile`, and
  explicitly stoppable via `buildr swarm cancel`.
- **No production k3s routing**: cloud builds talk explicitly to the configured
  StateSet Sandbox HTTPS API (`STATESET_BASE_URL`, default
  `https://api.sandbox.stateset.app`). Plaintext `http://` is permitted only
  for loopback addresses (`127.0.0.1`, `localhost`, `::1`).
