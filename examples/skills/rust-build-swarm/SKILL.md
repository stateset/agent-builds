---
name: rust-build-swarm
description: >-
  Offload CPU-heavy Rust workspace compilation, clippy, and cargo test runs —
  plus multi-agent AI coding swarms, multi-repo fleets, and cloud Rust patch
  verification — to parallel StateSet Sandbox cloud pods via the unified
  buildr-rust-swarm MCP server, buildr CLI, and Rex (0 local CPU/RAM slots).
---

# Cloud Coding & Rust Build Swarms (`buildr-rust-swarm`)

Use the unified `buildr-rust-swarm` MCP server (`buildr mcp serve --profile swarm`),
the `buildr swarm ...` CLI, or Rex (`buildr swarm rex ...`) to:
1. Offload Rust compilation, `clippy`, and `cargo test`/`cargo nextest` builds to
   parallel `sandbox-rust` cloud pods (`0` local CPU/RAM reservations).
2. Fan out parallel AI coding agents (`agy`, `claude-code`, `codex`,
   `gemini-cli`, `opencode`) across one or more repositories in StateSet Sandbox
   with isolated workspaces, hard budgets, and unified git patch collection.
3. Verify AI-generated patches inside isolated `sandbox-rust` pods without ever
   mutating the local checkout.

## Cloud Rust Builds (Mode 1)

1. **Plan first (read-only, offline, zero local `cargo` calls)**:
   Call `buildr_swarm_plan` with `cwd`, `action` (`check`, `clippy`, `test`,
   `build`, or `verify`), and `max_workers` (`2`–`4`).
   - Add a `.buildrignore` file in the Cargo workspace root to exclude large
     non-Rust directories (`docs/`, `bindings/*`, `*.wasm`) from uploads.

2. **Submit once with a unique durable `request_key`**:
   Call `buildr_swarm_submit`:
   - `request_key`: unique stable string (8–128 chars).
   - `test_runner`: `"cargo"` (default), `"nextest"`, or `"auto"`.
   - `sccache`: `"off"` (default), `"auto"`, or `"on"`.
   - Never create a new `request_key` to retry an uncertain submission; inspect
     with `buildr_submission` or reconcile with `buildr_swarm_reconcile`.

## AI Coding Swarms & Closed-Loop Rust Patch Verification

1. **Discover presets & plan offline (read-only)**:
   - Call `buildr_swarm_presets` for built-in DAG presets (`code-review`,
     `security-audit`, `feature-ship`, `bug-triage`, `pr-hardening`,
     `commerce-ops`).
   - Call `buildr_swarm_code_plan` with `cwd`, `preset` or `workers`/`subtasks`/`task`,
     `provider`, and optional `auto_verify_rust: true`.

2. **Fan out coding agents (single repo or multi-repo fleet)**:
   - Single repo: call `buildr_swarm_code` with a unique `request_key`, `cwd`,
     `preset`/`workers`/`subtasks`/`task`, `provider`, `budget_usd`, optional
     `execution_mode: "managed"|"direct"`, and optionally
     `auto_verify_rust: true` (`rust_action: "verify"`,
     `rust_test_runner: "auto"`, `rust_verify_strategy: "combined"|"per_worker"`).
   - Multi-repo fleet: call `buildr_swarm_fleet` with `request_key`, `repos`
     (1–16 repos, each `code`, `build`, or `code+rust`), `max_parallel_repos`,
     and `fleet_budget_usd`.

3. **Monitor, steer, approve, inspect & verify patches**:
   - Poll read-only with `buildr_swarm_wait` / `buildr_swarm_get` /
     `buildr_swarm_logs`.
   - Live control: `buildr_swarm_steer` (inject instructions),
     `buildr_swarm_approve` (unblock a paused wave gate), and `buildr_swarm_pr`
     (explicit draft PR creation, never auto-retried).
   - Inspect collected patches, preview bounded diffs, & dry-run local
     cleanliness (`git apply --check`, never mutates checkout):
     `buildr_swarm_patches` with `check: true, include_diff: true`.
   - Generate a read-only Markdown/JSON executive report: `buildr_swarm_report`.
   - Standalone Cloud Rust verification of any coding/fix swarm's patches:
     `buildr_swarm_verify` (`request_key`, `swarm_id`, `action: "verify"`,
     `test_runner: "auto"`).
   - Patches are **never auto-applied**; review before running `git apply`.

## Rex Integration

- Read-only Rex status: `buildr_swarm_rex_status` or `buildr swarm rex status`.
- Only when the user explicitly requests opening a Rex tab/split:
  `buildr_swarm_rex_open` (`mode: "dashboard"` or `"watch"`, `swarm_id`) or
  `buildr swarm rex dashboard` / `buildr swarm rex watch <SWARM_ID>`.
- Generate Rex `init.lua` palette actions: `buildr swarm rex init-lua`.

## CLI Quick Reference

```sh
buildr swarm doctor --cwd /abs/path/to/repo
buildr swarm presets
buildr swarm fanout --cwd /abs/path/to/rust-repo --subtask "Task A" --subtask "Task B" --rust-verify-strategy per_worker --detach
buildr swarm code --cwd /abs/path/to/repo --preset feature-ship --task "..." --auto-verify-rust --detach
buildr swarm fleet --repo /abs/repo-a --repo /abs/repo-b --kind code+rust --task "..." --detach
buildr swarm verify SWARM_ID --action verify --test-runner auto --sccache auto
buildr swarm patches SWARM_ID --check
buildr swarm steer SWARM_ID --message "Keep changes minimal"
buildr swarm approve SWARM_ID
buildr swarm watch SWARM_ID
buildr swarm rex dashboard --split right
buildr mcp config --client json --profile swarm --allow-root /home/dom --include-sandbox-mcp
```
