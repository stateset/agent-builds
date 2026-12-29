"""CLI subcommands for ``buildr swarm ...`` coding, fleet, Rust build, and Rex swarms."""

import argparse
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Dict

# Kept as lightweight literals so ``buildr --help`` and ``buildr run`` never
# import ``swarm_builds``, ``swarm_store``, or ``store`` while building parsers.
_VALID_ACTIONS = ("check", "clippy", "test", "build", "verify", "custom")
_VALID_VERIFY_ACTIONS = ("check", "clippy", "test", "build", "verify")
_VALID_SHARD_MODES = ("auto", "package", "action", "single")
_VALID_CACHE_MODES = ("auto", "snapshot", "repo_cache", "none")
_VALID_SYNC_MODES = ("auto", "delta", "archive")
_VALID_TEST_RUNNERS = ("cargo", "nextest", "auto")
_VALID_SCCACHE_MODES = ("off", "auto", "on")
_VALID_FIX_PROVIDERS = ("agy", "claude-code", "codex", "gemini-cli", "opencode")
_VALID_ISOLATION = ("container", "gvisor", "microvm", "kata")
_VALID_PRESETS = (
    "code-review",
    "security-audit",
    "feature-ship",
    "bug-triage",
    "pr-hardening",
    "commerce-ops",
)
_VALID_EGRESS = ("none", "package-registries", "github-only", "default")
_VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_VALID_AGENT_MODES = ("accept-edits", "auto", "plan")
_VALID_SIDECARS = (
    "postgres",
    "redis",
    "playwright",
    "localstack",
    "mailpit",
    "mock-stripe",
)
_VALID_FLEET_KINDS = ("code", "build", "code+rust")
_VALID_RUST_VERIFY_STRATEGIES = ("combined", "per_worker")
_VALID_EXECUTION_MODES = ("managed", "direct")
_VALID_INFERENCE_MODES = ("anthropic", "openai", "both")
_VALID_REX_SPLITS = ("right", "left", "above", "below")
_DEFAULT_CPUS = "4"
_DEFAULT_MEMORY = "8Gi"
_DEFAULT_EPHEMERAL_STORAGE = None
_DEFAULT_WORKSPACE_SIZE = "20Gi"
_DEFAULT_TEMPLATE = "rust"
_DEFAULT_MAX_WORKERS = 4
_DEFAULT_TIMEOUT_SECONDS = 1800
_DEFAULT_FIX_BUDGET_USD = 5.0
_DEFAULT_FIX_PROVIDER = "agy"
_DEFAULT_FIX_ATTEMPTS = 2


def add_parser(subparsers):
    """Register ``buildr swarm`` and hidden ``buildr swarm-worker`` parsers."""
    swarms = subparsers.add_parser(
        "swarm",
        help="Fan out AI coding swarms, multi-repo fleets, and Cloud Rust build swarms on StateSet Sandbox (0 local CPU slots)",
    )
    sw_sub = swarms.add_subparsers(dest="swarm_action", required=True)

    # presets
    presets = sw_sub.add_parser(
        "presets",
        help="List built-in multi-agent coding swarm presets and egress profiles (read-only)",
    )
    presets.add_argument(
        "--live",
        action="store_true",
        help="Query live StateSet Sandbox /api/v1/swarms/presets when configured",
    )
    presets.add_argument("--base-url")
    presets.add_argument("--json", action="store_true")

    # plan
    plan = sw_sub.add_parser(
        "plan",
        help="Discover Cargo workspace and plan parallel cloud Rust workers (read-only, offline)",
    )
    _add_build_options(plan)
    plan.add_argument("--json", action="store_true")

    # run
    run = sw_sub.add_parser(
        "run", help="Offload a Rust build/check/clippy/test swarm to StateSet Sandbox"
    )
    _add_build_options(run)
    run.add_argument(
        "--request-key", help="Optional durable idempotency key (8-128 safe chars)"
    )
    run.add_argument("--name", help="Human-readable swarm name")
    run.add_argument(
        "--artifact-dir",
        help="Optional absolute directory to copy downloaded build artifacts into",
    )
    run.add_argument(
        "--patch",
        dest="patch_files",
        action="append",
        default=[],
        help="Optional unified diff patch file to apply inside cloud /workspace before building (never mutates local checkout)",
    )
    run.add_argument(
        "--auto-fix",
        action="store_true",
        help="Automatically escalate failed workers to a Mode 2 Managed Fix Swarm",
    )
    run.add_argument(
        "--fix-provider",
        choices=list(_VALID_FIX_PROVIDERS),
        default=_DEFAULT_FIX_PROVIDER,
    )
    run.add_argument("--fix-budget-usd", type=float, default=_DEFAULT_FIX_BUDGET_USD)
    run.add_argument("--max-fix-attempts", type=int, default=_DEFAULT_FIX_ATTEMPTS)
    run.add_argument(
        "--keep-sandboxes",
        action="store_true",
        help="Keep cloud sandboxes alive after completion for debugging",
    )
    run.add_argument(
        "--no-warm-cache",
        action="store_true",
        help="Skip warming a new CoW cache on cache miss",
    )
    run.add_argument("--no-track-source", action="store_true")
    run.add_argument(
        "--detach",
        action="store_true",
        help="Return handle immediately without waiting",
    )
    run.add_argument(
        "--rex",
        action="store_true",
        help="Explicitly open a live Rex watcher pane for the submitted swarm (implies --detach)",
    )
    run.add_argument(
        "--rex-split",
        choices=list(_VALID_REX_SPLITS),
        default="right",
        help="Rex split direction when --rex is passed (default: right)",
    )
    run.add_argument("--base-url", help="Override STATESET_BASE_URL for this swarm")
    run.add_argument("--json", action="store_true")
    run.add_argument("command", nargs=argparse.REMAINDER)

    # code (Multi-agent AI Coding Swarm fan-out + optional Cloud Rust Verification)
    code = sw_sub.add_parser(
        "code",
        help="Fan out AI coding agents on a repository in StateSet Sandbox with optional Cloud Rust patch verification",
    )
    code.add_argument("--cwd", default=os.getcwd())
    code.add_argument("--name")
    code.add_argument("--preset", choices=list(_VALID_PRESETS))
    code.add_argument("--task", help="Coding objective for the agent swarm")
    code.add_argument("--focus", help="Optional focus area or subsystem")
    code.add_argument(
        "--subtask",
        dest="subtasks",
        action="append",
        default=[],
        help="Repeatable parallel coding subtask (fans out one isolated coding agent sandbox per subtask)",
    )
    code.add_argument(
        "--role",
        dest="roles",
        action="append",
        default=[],
        help="Repeatable parallel specialist role (fans out one coding agent per role)",
    )
    code.add_argument(
        "--worker",
        dest="worker_specs",
        action="append",
        default=[],
        help="Custom worker spec as 'id:role:prompt' or inline JSON object (repeatable)",
    )
    code.add_argument(
        "--tasks-file",
        help="JSON file with coding swarm workers array or full coding swarm manifest",
    )
    code.add_argument(
        "--provider", choices=list(_VALID_FIX_PROVIDERS), default=_DEFAULT_FIX_PROVIDER
    )
    code.add_argument(
        "--execution-mode",
        choices=list(_VALID_EXECUTION_MODES),
        default="managed",
        help="managed (server-side Managed Swarm API, default) or direct (Buildr wave-DAG orchestration directly over cloud sandboxes)",
    )
    code.add_argument(
        "--direct",
        action="store_true",
        help="Shorthand for --execution-mode direct (fan out coding agents directly across isolated StateSet Sandboxes)",
    )
    code.add_argument(
        "--inference",
        choices=list(_VALID_INFERENCE_MODES),
        help="Route LLM calls through StateSet Sandbox's zero-key-in-pod inference gateway (anthropic, openai, or both)",
    )
    code.add_argument(
        "--inference-secret",
        help="Optional org secret name for --inference when targeting a single provider",
    )
    code.add_argument(
        "--max-output-tokens-per-hour",
        type=int,
        help="Optional hourly output token ceiling enforced by the inference gateway",
    )
    code.add_argument("--model")
    code.add_argument("--effort", choices=list(_VALID_EFFORTS))
    code.add_argument("--agent-mode", choices=list(_VALID_AGENT_MODES))
    code.add_argument("--egress-profile", choices=list(_VALID_EGRESS))
    code.add_argument("--budget-usd", type=float, default=_DEFAULT_FIX_BUDGET_USD)
    code.add_argument("--budget-tokens", type=int)
    code.add_argument(
        "--service",
        dest="services",
        action="append",
        default=[],
        choices=list(_VALID_SIDECARS),
        help="Optional sidecar service to provision (repeatable)",
    )
    code.add_argument("--require-wave-approval", action="store_true")
    code.add_argument(
        "--wave-gate", dest="wave_gates", type=int, action="append", default=[]
    )
    code.add_argument("--verify-command", help="In-agent deterministic verify oracle")
    code.add_argument("--max-fix-attempts", type=int, default=_DEFAULT_FIX_ATTEMPTS)
    code.add_argument("--no-collect-patches", action="store_true")
    code.add_argument("--keep-sandboxes", action="store_true")
    code.add_argument(
        "--auto-verify-rust",
        action="store_true",
        help="Automatically verify collected patches in isolated sandbox-rust pods (0 local CPU slots)",
    )
    code.add_argument(
        "--rust-cwd", help="Optional Cargo workspace root if nested inside --cwd"
    )
    code.add_argument(
        "--rust-action", choices=list(_VALID_VERIFY_ACTIONS), default="verify"
    )
    code.add_argument(
        "--rust-package", dest="rust_packages", action="append", default=[]
    )
    code.add_argument("--rust-max-workers", type=int, default=_DEFAULT_MAX_WORKERS)
    code.add_argument(
        "--rust-test-runner", choices=list(_VALID_TEST_RUNNERS), default="auto"
    )
    code.add_argument(
        "--rust-sccache", choices=list(_VALID_SCCACHE_MODES), default="off"
    )
    code.add_argument(
        "--rust-cache-mode", choices=list(_VALID_CACHE_MODES), default="auto"
    )
    code.add_argument(
        "--rust-verify-strategy",
        choices=list(_VALID_RUST_VERIFY_STRATEGIES),
        default="combined",
        help="How to verify collected patches in sandbox-rust: combined (default) or per_worker (one parallel Rust build swarm per coding worker patch)",
    )
    code.add_argument("--rust-cpus", default=_DEFAULT_CPUS)
    code.add_argument("--rust-memory", default=_DEFAULT_MEMORY)
    code.add_argument("--allow-unverified-rust", action="store_true")
    code.add_argument("--verify-without-patches", action="store_true")
    code.add_argument("--cpus", default=_DEFAULT_CPUS)
    code.add_argument("--memory", default=_DEFAULT_MEMORY)
    code.add_argument("--max-workers", type=int, default=_DEFAULT_MAX_WORKERS)
    code.add_argument(
        "--timeout", dest="timeout_seconds", type=int, default=_DEFAULT_TIMEOUT_SECONDS
    )
    code.add_argument("--template")
    code.add_argument("--image")
    code.add_argument("--base-url")
    code.add_argument(
        "--plan",
        dest="plan_only",
        action="store_true",
        help="Print read-only offline coding DAG plan without executing",
    )
    code.add_argument("--request-key", help="Optional durable idempotency key")
    code.add_argument("--detach", action="store_true")
    code.add_argument(
        "--rex",
        action="store_true",
        help="Explicitly open a live Rex watcher pane for the submitted coding swarm (implies --detach)",
    )
    code.add_argument("--rex-split", choices=list(_VALID_REX_SPLITS), default="right")
    code.add_argument("--json", action="store_true")

    # fleet (Multi-repo coding + Cloud Rust build fan-out)
    fleet = sw_sub.add_parser(
        "fleet",
        help="Fan out coding agents and/or Cloud Rust builds across multiple repositories under one fleet handle",
    )
    fleet.add_argument("--manifest", help="JSON fleet manifest file")
    fleet.add_argument(
        "--repo",
        dest="repos",
        action="append",
        default=[],
        help="Absolute repository path to include in fleet (repeatable)",
    )
    fleet.add_argument("--name")
    fleet.add_argument("--kind", choices=list(_VALID_FLEET_KINDS))
    fleet.add_argument("--max-parallel-repos", type=int, default=4)
    fleet.add_argument("--fleet-budget-usd", type=float)
    fleet.add_argument("--preset", choices=list(_VALID_PRESETS))
    fleet.add_argument("--task")
    fleet.add_argument("--focus")
    fleet.add_argument(
        "--provider", choices=list(_VALID_FIX_PROVIDERS), default=_DEFAULT_FIX_PROVIDER
    )
    fleet.add_argument(
        "--execution-mode",
        choices=list(_VALID_EXECUTION_MODES),
        default="managed",
        help="Coding swarm execution mode: managed (default) or direct",
    )
    fleet.add_argument(
        "--direct",
        action="store_true",
        help="Shorthand for --execution-mode direct",
    )
    fleet.add_argument(
        "--inference",
        choices=list(_VALID_INFERENCE_MODES),
        help="Route LLM calls through StateSet Sandbox's inference gateway (anthropic, openai, or both)",
    )
    fleet.add_argument("--inference-secret")
    fleet.add_argument("--max-output-tokens-per-hour", type=int)
    fleet.add_argument("--model")
    fleet.add_argument("--effort", choices=list(_VALID_EFFORTS))
    fleet.add_argument("--egress-profile", choices=list(_VALID_EGRESS))
    fleet.add_argument("--budget-usd", type=float, default=_DEFAULT_FIX_BUDGET_USD)
    fleet.add_argument("--verify-command")
    fleet.add_argument(
        "--rust-action", choices=list(_VALID_VERIFY_ACTIONS), default="verify"
    )
    fleet.add_argument(
        "--rust-test-runner", choices=list(_VALID_TEST_RUNNERS), default="auto"
    )
    fleet.add_argument(
        "--rust-sccache", choices=list(_VALID_SCCACHE_MODES), default="off"
    )
    fleet.add_argument(
        "--rust-cache-mode", choices=list(_VALID_CACHE_MODES), default="auto"
    )
    fleet.add_argument("--cpus", default=_DEFAULT_CPUS)
    fleet.add_argument("--memory", default=_DEFAULT_MEMORY)
    fleet.add_argument("--max-workers", type=int, default=_DEFAULT_MAX_WORKERS)
    fleet.add_argument(
        "--timeout", dest="timeout_seconds", type=int, default=_DEFAULT_TIMEOUT_SECONDS
    )
    fleet.add_argument("--base-url")
    fleet.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and print fleet plan read-only without launching cloud swarms",
    )
    fleet.add_argument("--request-key", help="Optional durable idempotency key")
    fleet.add_argument("--detach", action="store_true")
    fleet.add_argument(
        "--rex",
        action="store_true",
        help="Explicitly open a live Rex watcher pane for the fleet (implies --detach)",
    )
    fleet.add_argument("--rex-split", choices=list(_VALID_REX_SPLITS), default="right")
    fleet.add_argument("--json", action="store_true")

    # fanout (Unified one-command fan-out: coding agents + Cloud Rust builds in sandboxes)
    fanout = sw_sub.add_parser(
        "fanout",
        help="Fan out coding agents and Cloud Rust builds to parallel StateSet Sandboxes (single repo or multi-repo)",
    )
    fanout.add_argument("--cwd", default=os.getcwd())
    fanout.add_argument(
        "--repo",
        dest="repos",
        action="append",
        default=[],
        help="Optional multiple repository paths (switches automatically to multi-repo fleet fan-out)",
    )
    fanout.add_argument("--manifest", help="Optional multi-repo fleet JSON manifest")
    fanout.add_argument("--name")
    fanout.add_argument("--preset", choices=list(_VALID_PRESETS))
    fanout.add_argument("--task", help="Coding objective to fan out")
    fanout.add_argument("--focus")
    fanout.add_argument(
        "--subtask",
        dest="subtasks",
        action="append",
        default=[],
        help="Repeatable parallel coding subtask (one isolated coding sandbox each)",
    )
    fanout.add_argument("--role", dest="roles", action="append", default=[])
    fanout.add_argument("--worker", dest="worker_specs", action="append", default=[])
    fanout.add_argument("--tasks-file")
    fanout.add_argument(
        "--provider", choices=list(_VALID_FIX_PROVIDERS), default=_DEFAULT_FIX_PROVIDER
    )
    fanout.add_argument(
        "--execution-mode",
        choices=list(_VALID_EXECUTION_MODES),
        default="managed",
        help="Coding swarm execution mode: managed (default) or direct",
    )
    fanout.add_argument(
        "--direct",
        action="store_true",
        help="Shorthand for --execution-mode direct",
    )
    fanout.add_argument(
        "--inference",
        choices=list(_VALID_INFERENCE_MODES),
        help="Route LLM calls through StateSet Sandbox's inference gateway (anthropic, openai, or both)",
    )
    fanout.add_argument("--inference-secret")
    fanout.add_argument("--max-output-tokens-per-hour", type=int)
    fanout.add_argument("--model")
    fanout.add_argument("--effort", choices=list(_VALID_EFFORTS))
    fanout.add_argument("--egress-profile", choices=list(_VALID_EGRESS))
    fanout.add_argument("--budget-usd", type=float, default=_DEFAULT_FIX_BUDGET_USD)
    fanout.add_argument("--fleet-budget-usd", type=float)
    fanout.add_argument("--max-parallel-repos", type=int, default=4)
    fanout.add_argument("--verify-command")
    fanout.add_argument("--max-fix-attempts", type=int, default=_DEFAULT_FIX_ATTEMPTS)
    fanout.add_argument(
        "--no-verify-rust",
        action="store_true",
        help="Skip automatic Cloud Rust verification",
    )
    fanout.add_argument(
        "--rust-action", choices=list(_VALID_VERIFY_ACTIONS), default="verify"
    )
    fanout.add_argument(
        "--rust-package", dest="rust_packages", action="append", default=[]
    )
    fanout.add_argument("--rust-max-workers", type=int, default=_DEFAULT_MAX_WORKERS)
    fanout.add_argument(
        "--rust-test-runner", choices=list(_VALID_TEST_RUNNERS), default="auto"
    )
    fanout.add_argument(
        "--rust-sccache", choices=list(_VALID_SCCACHE_MODES), default="off"
    )
    fanout.add_argument(
        "--rust-cache-mode", choices=list(_VALID_CACHE_MODES), default="auto"
    )
    fanout.add_argument(
        "--rust-verify-strategy",
        choices=list(_VALID_RUST_VERIFY_STRATEGIES),
        default="combined",
    )
    fanout.add_argument("--cpus", default=_DEFAULT_CPUS)
    fanout.add_argument("--memory", default=_DEFAULT_MEMORY)
    fanout.add_argument("--max-workers", type=int, default=_DEFAULT_MAX_WORKERS)
    fanout.add_argument(
        "--timeout", dest="timeout_seconds", type=int, default=_DEFAULT_TIMEOUT_SECONDS
    )
    fanout.add_argument("--base-url")
    fanout.add_argument("--plan", dest="plan_only", action="store_true")
    fanout.add_argument("--request-key")
    fanout.add_argument("--detach", action="store_true")
    fanout.add_argument("--rex", action="store_true")
    fanout.add_argument("--rex-split", choices=list(_VALID_REX_SPLITS), default="right")
    fanout.add_argument("--json", action="store_true")

    # verify (Cloud Rust build verification of collected patches)
    verify = sw_sub.add_parser(
        "verify",
        help="Verify collected patches from a coding/fix swarm in isolated sandbox-rust pods (0 local CPU, never mutates local checkout)",
    )
    verify.add_argument(
        "swarm",
        nargs="?",
        help="Coding or fix swarm handle whose patches will be verified",
    )
    verify.add_argument("--cwd", help="Override Cargo workspace root")
    verify.add_argument(
        "--patch",
        dest="patch_files",
        action="append",
        default=[],
        help="Explicit unified diff patch file to verify in cloud (repeatable)",
    )
    verify.add_argument(
        "--worker-id",
        dest="worker_ids",
        action="append",
        default=[],
        help="Filter patches to specific coding worker ID(s)",
    )
    verify.add_argument("--allow-empty-patches", action="store_true")
    verify.add_argument("--name")
    verify.add_argument(
        "--action",
        dest="rust_action",
        choices=list(_VALID_VERIFY_ACTIONS),
        default="verify",
    )
    verify.add_argument("--package", dest="packages", action="append", default=[])
    verify.add_argument("--max-workers", type=int, default=_DEFAULT_MAX_WORKERS)
    verify.add_argument("--shard-by", choices=list(_VALID_SHARD_MODES), default="auto")
    verify.add_argument("--release", action="store_true")
    verify.add_argument("--cargo-arg", dest="cargo_args", action="append", default=[])
    verify.add_argument(
        "--test-runner", choices=list(_VALID_TEST_RUNNERS), default="auto"
    )
    verify.add_argument("--sccache", choices=list(_VALID_SCCACHE_MODES), default="off")
    verify.add_argument(
        "--cache", dest="cache_mode", choices=list(_VALID_CACHE_MODES), default="auto"
    )
    verify.add_argument("--cpus", default=_DEFAULT_CPUS)
    verify.add_argument("--memory", default=_DEFAULT_MEMORY)
    verify.add_argument(
        "--timeout", dest="timeout_seconds", type=int, default=_DEFAULT_TIMEOUT_SECONDS
    )
    verify.add_argument("--template", default=_DEFAULT_TEMPLATE)
    verify.add_argument("--image")
    verify.add_argument("--base-url")
    verify.add_argument("--request-key")
    verify.add_argument("--detach", action="store_true")
    verify.add_argument(
        "--rex",
        action="store_true",
        help="Explicitly open a live Rex watcher pane for this verification swarm (implies --detach)",
    )
    verify.add_argument("--rex-split", choices=list(_VALID_REX_SPLITS), default="right")
    verify.add_argument("--json", action="store_true")

    # list
    listing = sw_sub.add_parser(
        "list", help="List cloud swarms without initializing state"
    )
    listing.add_argument("--active", action="store_true")
    listing.add_argument("--repo")
    listing.add_argument("--limit", type=int, default=20)
    listing.add_argument("--json", action="store_true")

    # show
    show = sw_sub.add_parser("show", help="Inspect one cloud swarm handle")
    show.add_argument("swarm")
    show.add_argument("--json", action="store_true")

    # watch
    watch = sw_sub.add_parser(
        "watch",
        help="Live-watch a cloud coding, fleet, or Rust build swarm until completion (ideal inside Rex panes)",
    )
    watch.add_argument("swarm")
    watch.add_argument("--interval", type=float, default=1.0)
    watch.add_argument("--timeout", type=float)
    watch.add_argument("--json", action="store_true")

    # logs
    logs = sw_sub.add_parser(
        "logs", help="Print a bounded tail of one swarm worker log"
    )
    logs.add_argument("swarm")
    logs.add_argument(
        "--worker",
        help="Worker ID (or _controller); defaults to first failed/active worker",
    )
    logs.add_argument("--lines", type=int, default=80)
    logs.add_argument("--follow", "-f", action="store_true")
    logs.add_argument("--json", action="store_true")

    # wait
    wait = sw_sub.add_parser(
        "wait", help="Wait read-only for one or more cloud swarms to finish"
    )
    wait.add_argument("swarms", nargs="+")
    wait.add_argument("--timeout", type=float)
    wait.add_argument("--json", action="store_true")

    # steer
    steer = sw_sub.add_parser(
        "steer",
        help="Inject live steering instructions into a running coding/fix swarm",
    )
    steer.add_argument("swarm")
    steer.add_argument("--message", "-m", required=True)
    steer.add_argument("--worker", help="Optional target worker ID")
    steer.add_argument("--json", action="store_true")

    # approve
    approve = sw_sub.add_parser(
        "approve", help="Approve a paused wave gate in a running coding swarm"
    )
    approve.add_argument("swarm")
    approve.add_argument(
        "--message", "-m", help="Optional steering prompt for the next wave"
    )
    approve.add_argument("--json", action="store_true")

    # pr
    pr = sw_sub.add_parser(
        "pr",
        help="Explicitly create a GitHub (draft) pull request from a coding/fix swarm's collected patches",
    )
    pr.add_argument("swarm")
    pr.add_argument("--repo", help="Target GitHub repo in owner/name format")
    pr.add_argument("--base-branch")
    pr.add_argument("--branch-name")
    pr.add_argument("--title")
    pr.add_argument("--body")
    pr.add_argument(
        "--ready", action="store_true", help="Create as ready PR instead of draft"
    )
    pr.add_argument("--allow-conflicts", action="store_true")
    pr.add_argument("--json", action="store_true")

    # cancel
    cancel = sw_sub.add_parser(
        "cancel",
        help="Explicitly cancel a cloud swarm (or fleet) and stop its remote sandboxes",
    )
    cancel.add_argument("swarm")
    cancel.add_argument("--json", action="store_true")

    # reconcile
    reconcile = sw_sub.add_parser(
        "reconcile",
        help="Query remote StateSet Sandbox status for an interrupted/uncertain swarm without retrying",
    )
    reconcile.add_argument("swarm")
    reconcile.add_argument("--json", action="store_true")

    # fix (Mode 2 Managed Swarm escalation)
    fix = sw_sub.add_parser(
        "fix",
        help="Escalate failed build workers to a StateSet Managed Cloud Swarm with verify_command loops",
    )
    fix.add_argument("swarm", nargs="?", help="Failed build swarm handle to escalate")
    fix.add_argument(
        "--cwd", help="Absolute repo path (when not escalating an existing swarm)"
    )
    fix.add_argument(
        "--task", help="Fix objective (when not escalating an existing swarm)"
    )
    fix.add_argument(
        "--verify-command",
        help="Deterministic verification command (when not escalating an existing swarm)",
    )
    fix.add_argument("--request-key", help="Optional durable idempotency key")
    fix.add_argument(
        "--provider", choices=list(_VALID_FIX_PROVIDERS), default=_DEFAULT_FIX_PROVIDER
    )
    fix.add_argument("--model")
    fix.add_argument("--effort", choices=list(_VALID_EFFORTS))
    fix.add_argument("--budget-usd", type=float, default=_DEFAULT_FIX_BUDGET_USD)
    fix.add_argument("--max-fix-attempts", type=int, default=_DEFAULT_FIX_ATTEMPTS)
    fix.add_argument("--instructions", default="")
    fix.add_argument("--cpus", default=_DEFAULT_CPUS)
    fix.add_argument("--memory", default=_DEFAULT_MEMORY)
    fix.add_argument("--max-workers", type=int, default=_DEFAULT_MAX_WORKERS)
    fix.add_argument(
        "--timeout", dest="timeout_seconds", type=int, default=_DEFAULT_TIMEOUT_SECONDS
    )
    fix.add_argument("--image")
    fix.add_argument("--base-url")
    fix.add_argument("--wait", action="store_true")
    fix.add_argument("--json", action="store_true")

    # patches
    patches = sw_sub.add_parser(
        "patches",
        help="Inspect, check cleanliness, or export unified git patches collected by a coding/fix/fleet swarm (never auto-applies)",
    )
    patches.add_argument("swarm")
    patches.add_argument(
        "--check",
        action="store_true",
        help="Run read-only `git apply --check` against the local repository without modifying files",
    )
    patches.add_argument(
        "--diff",
        action="store_true",
        help="Print a bounded read-only unified diff preview for each collected patch",
    )
    patches.add_argument(
        "--worker",
        help="Filter patches to a single worker ID",
    )
    patches.add_argument(
        "--max-lines",
        type=int,
        default=200,
        help="Maximum diff lines to display per patch when --diff is set (default: 200)",
    )
    patches.add_argument(
        "--save-dir", help="Optional directory to copy patch files into"
    )
    patches.add_argument("--json", action="store_true")

    # report (read-only Markdown/JSON executive summary for any swarm)
    report = sw_sub.add_parser(
        "report",
        help="Generate a read-only Markdown or JSON run report for any cloud build, coding, fix, or fleet swarm",
    )
    report.add_argument("swarm")
    report.add_argument(
        "--format",
        dest="report_format",
        choices=("markdown", "json"),
        default="markdown",
    )
    report.add_argument(
        "--check-patches",
        action="store_true",
        help="Run read-only `git apply --check` for every collected patch in the report",
    )
    report.add_argument(
        "--include-remote",
        action="store_true",
        help="Also fetch the remote StateSet Managed Swarm report when available",
    )
    report.add_argument(
        "--output",
        help="Optional file path to write the rendered report into",
    )
    report.add_argument("--json", action="store_true")

    # caches
    caches = sw_sub.add_parser(
        "caches", help="List tracked CoW repo caches and CSI snapshots (read-only)"
    )
    caches.add_argument("--repo")
    caches.add_argument("--limit", type=int, default=50)
    caches.add_argument("--json", action="store_true")

    # doctor
    doc = sw_sub.add_parser(
        "doctor",
        help="Check StateSet Sandbox API connectivity, Rust template, warm pools, Cargo workspace, and Rex environment (read-only)",
    )
    doc.add_argument("--cwd", default=os.getcwd())
    doc.add_argument("--base-url")
    doc.add_argument("--json", action="store_true")

    # rex (First-class Rex multiplexer integration)
    rex_cmd = sw_sub.add_parser(
        "rex",
        help="Integrate Buildr coding & Rust build swarms with Rex (status, dashboard, live watch panes, init.lua)",
    )
    rex_sub = rex_cmd.add_subparsers(dest="rex_action", required=True)

    rex_st = rex_sub.add_parser(
        "status",
        help="Inspect Rex CLI, active REX_BLOCK, sessions, and windows (read-only)",
    )
    rex_st.add_argument("--server", "-S", help="Optional Rex remote host label")
    rex_st.add_argument("--json", action="store_true")

    rex_dash = rex_sub.add_parser(
        "dashboard",
        help="Explicitly open Buildr Cloud Swarms TUI (View 16) in a Rex tab or split pane",
    )
    rex_dash.add_argument("--cwd", default=os.getcwd())
    rex_dash.add_argument("--view", default="swarms")
    rex_dash.add_argument("--session", "-s")
    rex_dash.add_argument("--block", "-b")
    rex_dash.add_argument("--split", choices=list(_VALID_REX_SPLITS))
    rex_dash.add_argument("--ratio", type=int, default=40)
    rex_dash.add_argument("--no-focus", action="store_true")
    rex_dash.add_argument("--label", default="Buildr Swarms")
    rex_dash.add_argument("--server", "-S")
    rex_dash.add_argument("--json", action="store_true")

    rex_watch = rex_sub.add_parser(
        "watch",
        help="Explicitly open a live Rex pane watching a coding, fleet, or Rust build swarm",
    )
    rex_watch.add_argument("swarm")
    rex_watch.add_argument("--worker", help="Optional specific worker ID to tail logs")
    rex_watch.add_argument("--cwd")
    rex_watch.add_argument("--session", "-s")
    rex_watch.add_argument("--block", "-b")
    rex_watch.add_argument("--split", choices=list(_VALID_REX_SPLITS), default="right")
    rex_watch.add_argument(
        "--tab",
        action="store_true",
        help="Open in a new Rex tab instead of splitting the current pane",
    )
    rex_watch.add_argument("--ratio", type=int, default=40)
    rex_watch.add_argument("--focus", action="store_true")
    rex_watch.add_argument("--no-keep-open", action="store_true")
    rex_watch.add_argument("--server", "-S")
    rex_watch.add_argument("--json", action="store_true")

    rex_lua = rex_sub.add_parser(
        "init-lua",
        help="Print ready-to-use ~/.config/rex/init.lua actions and keybindings for Buildr swarms",
    )
    rex_lua.add_argument(
        "--buildr", help="Override path to buildr binary in generated Lua"
    )

    # Hidden background controller entry point
    worker = subparsers.add_parser("swarm-worker", help=argparse.SUPPRESS)
    worker.add_argument("swarm")


def _add_build_options(cmd):
    cmd.add_argument("--cwd", default=os.getcwd())
    cmd.add_argument(
        "--action", dest="rust_action", choices=list(_VALID_ACTIONS), default="test"
    )
    cmd.add_argument(
        "--package",
        dest="packages",
        action="append",
        default=[],
        help="Target specific Cargo workspace package(s)",
    )
    cmd.add_argument("--max-workers", type=int, default=_DEFAULT_MAX_WORKERS)
    cmd.add_argument("--shard-by", choices=list(_VALID_SHARD_MODES), default="auto")
    cmd.add_argument("--release", action="store_true")
    cmd.add_argument(
        "--cargo-arg",
        dest="cargo_args",
        action="append",
        default=[],
        help="Additional argument passed to cargo",
    )
    cmd.add_argument(
        "--artifact",
        dest="artifacts",
        action="append",
        default=[],
        help="Relative /workspace path to download on success (e.g. target/release/app)",
    )
    cmd.add_argument("--cpus", default=_DEFAULT_CPUS)
    cmd.add_argument("--memory", default=_DEFAULT_MEMORY)
    cmd.add_argument(
        "--ephemeral-storage",
        default=_DEFAULT_EPHEMERAL_STORAGE,
        help="Optional pod ephemeral storage (1Gi..50Gi); omit to use cluster default",
    )
    cmd.add_argument("--workspace-size", default=_DEFAULT_WORKSPACE_SIZE)
    cmd.add_argument(
        "--timeout", dest="timeout_seconds", type=int, default=_DEFAULT_TIMEOUT_SECONDS
    )
    cmd.add_argument("--template", default=_DEFAULT_TEMPLATE)
    cmd.add_argument("--image")
    cmd.add_argument("--region")
    cmd.add_argument("--isolation", choices=list(_VALID_ISOLATION))
    cmd.add_argument(
        "--cache", dest="cache_mode", choices=list(_VALID_CACHE_MODES), default="auto"
    )
    cmd.add_argument(
        "--sync", dest="sync_mode", choices=list(_VALID_SYNC_MODES), default="auto"
    )
    cmd.add_argument(
        "--test-runner",
        dest="test_runner",
        choices=list(_VALID_TEST_RUNNERS),
        default="cargo",
        help="Rust test runner: cargo (default), nextest, or auto (uses cargo-nextest when installed in the cloud pod)",
    )
    cmd.add_argument(
        "--sccache",
        dest="sccache",
        choices=list(_VALID_SCCACHE_MODES),
        default="off",
        help="Rust sccache wrapper: off (default), auto (enable when present in pod), or on",
    )


def _build_spec_from_args(args):
    spec = dict(
        cwd=str(Path(args.cwd).expanduser().resolve()),
        action=args.rust_action,
        max_workers=args.max_workers,
        shard_by=args.shard_by,
        release=args.release,
        cpus=args.cpus,
        memory=args.memory,
        ephemeral_storage=args.ephemeral_storage,
        workspace_size=args.workspace_size,
        timeout_seconds=args.timeout_seconds,
        template=args.template,
        cache_mode=args.cache_mode,
        sync_mode=args.sync_mode,
        test_runner=args.test_runner,
        sccache=args.sccache,
    )
    if args.packages:
        spec["packages"] = list(args.packages)
    if args.cargo_args:
        spec["cargo_args"] = list(args.cargo_args)
    if args.artifacts:
        spec["artifacts"] = list(args.artifacts)
    if getattr(args, "patch_files", None):
        spec["patch_files"] = [
            str(Path(p).expanduser().resolve()) for p in args.patch_files
        ]
    for opt in ("image", "region", "isolation", "name", "artifact_dir", "base_url"):
        val = getattr(args, opt, None)
        if val is not None:
            spec[opt] = val
    if hasattr(args, "auto_fix"):
        spec["auto_fix"] = bool(args.auto_fix)
        spec["fix_provider"] = args.fix_provider
        spec["fix_budget_usd"] = args.fix_budget_usd
        spec["max_fix_attempts"] = args.max_fix_attempts
        spec["keep_sandboxes"] = bool(args.keep_sandboxes)
        spec["warm_cache"] = not bool(args.no_warm_cache)
        spec["track_source"] = not bool(args.no_track_source)
    cmd = list(getattr(args, "command", None) or [])
    if cmd and cmd[0] == "--":
        cmd.pop(0)
    if cmd:
        spec["action"] = "custom"
        spec["workers"] = [
            dict(
                id="custom-1",
                name=" ".join(cmd)[:128],
                command=cmd,
                depends_on=[],
                artifacts=list(args.artifacts or []),
                timeout_seconds=args.timeout_seconds,
            )
        ]
    return spec


def _parse_worker_cli_spec(raw):
    text = str(raw or "").strip()
    if not text:
        raise ValueError("Empty --worker specification")
    if text.startswith("{"):
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("Inline JSON --worker must be an object")
        return parsed
    parts = text.split(":", 2)
    if len(parts) < 2:
        raise ValueError(
            "--worker must be 'id:role:prompt', 'id:prompt', or a JSON object"
        )
    if len(parts) == 2:
        return dict(id=parts[0].strip(), role="coding-agent", prompt=parts[1].strip())
    return dict(
        id=parts[0].strip(),
        role=parts[1].strip() or "coding-agent",
        prompt=parts[2].strip(),
    )


def _inference_from_args(args):
    mode = getattr(args, "inference", None)
    if not mode:
        return None
    providers = ("anthropic", "openai") if mode == "both" else (mode,)
    secret = getattr(args, "inference_secret", None)
    if secret and len(providers) > 1:
        raise ValueError(
            "--inference-secret can only be used with a single --inference provider (anthropic or openai)"
        )
    out: Dict[str, Any] = {}
    for p in providers:
        out[p] = dict(secret_name=secret) if secret else {}
    cap = getattr(args, "max_output_tokens_per_hour", None)
    if cap is not None:
        out["max_output_tokens_per_hour"] = int(cap)
    return out


def _code_spec_from_args(args):
    spec: Dict[str, Any] = {}
    if args.tasks_file:
        raw_path = Path(args.tasks_file).expanduser().resolve()
        raw_bytes = raw_path.read_bytes()
        if len(raw_bytes) > 512 * 1024:
            raise ValueError("--tasks-file exceeds 512 KiB limit")
        loaded = json.loads(raw_bytes.decode("utf-8"))
        if isinstance(loaded, list):
            spec["workers"] = loaded
        elif isinstance(loaded, dict):
            spec.update(loaded)
        else:
            raise ValueError("--tasks-file must contain a JSON object or workers array")

    spec["cwd"] = str(Path(spec.get("cwd") or args.cwd).expanduser().resolve())
    for opt in (
        "name",
        "preset",
        "task",
        "focus",
        "model",
        "effort",
        "agent_mode",
        "egress_profile",
        "budget_tokens",
        "verify_command",
        "template",
        "image",
        "base_url",
    ):
        val = getattr(args, opt, None)
        if val is not None:
            spec[opt] = val
    spec.setdefault("provider", args.provider)
    if args.provider != _DEFAULT_FIX_PROVIDER or "provider" not in spec:
        spec["provider"] = args.provider
    if getattr(args, "direct", False):
        spec["execution_mode"] = "direct"
    elif (
        getattr(args, "execution_mode", "managed") != "managed"
        or "execution_mode" not in spec
    ):
        spec["execution_mode"] = getattr(args, "execution_mode", "managed")
    inf = _inference_from_args(args)
    if inf is not None:
        spec["inference"] = inf
    if args.budget_usd != _DEFAULT_FIX_BUDGET_USD or "budget_usd" not in spec:
        spec["budget_usd"] = args.budget_usd
    if args.max_fix_attempts != _DEFAULT_FIX_ATTEMPTS or "max_fix_attempts" not in spec:
        spec["max_fix_attempts"] = args.max_fix_attempts
    if args.cpus != _DEFAULT_CPUS or "cpus" not in spec:
        spec["cpus"] = args.cpus
    if args.memory != _DEFAULT_MEMORY or "memory" not in spec:
        spec["memory"] = args.memory
    if args.max_workers != _DEFAULT_MAX_WORKERS or "max_workers" not in spec:
        spec["max_workers"] = args.max_workers
    if (
        args.timeout_seconds != _DEFAULT_TIMEOUT_SECONDS
        or "timeout_seconds" not in spec
    ):
        spec["timeout_seconds"] = args.timeout_seconds
    if getattr(args, "subtasks", None):
        spec["subtasks"] = list(args.subtasks)
    if args.roles:
        spec["roles"] = list(args.roles)
    if args.worker_specs:
        parsed_workers = [_parse_worker_cli_spec(item) for item in args.worker_specs]
        spec["workers"] = list(spec.get("workers") or []) + parsed_workers
    if args.services:
        spec["services"] = list(args.services)
    if args.require_wave_approval:
        spec["require_wave_approval"] = True
    if args.wave_gates:
        spec["wave_gates"] = list(args.wave_gates)
    if args.no_collect_patches:
        spec["collect_git_patches"] = False
    if args.keep_sandboxes:
        spec["keep_sandboxes"] = True
    if args.auto_verify_rust:
        spec["auto_verify_rust"] = True
        if args.rust_cwd:
            spec["rust_cwd"] = str(Path(args.rust_cwd).expanduser().resolve())
        spec["rust_action"] = args.rust_action
        if args.rust_packages:
            spec["rust_packages"] = list(args.rust_packages)
        spec["rust_max_workers"] = args.rust_max_workers
        spec["rust_test_runner"] = args.rust_test_runner
        spec["rust_sccache"] = args.rust_sccache
        spec["rust_cache_mode"] = args.rust_cache_mode
        if getattr(args, "rust_verify_strategy", None):
            spec["rust_verify_strategy"] = args.rust_verify_strategy
        spec["rust_cpus"] = getattr(args, "rust_cpus", args.cpus)
        spec["rust_memory"] = getattr(args, "rust_memory", args.memory)
        if getattr(args, "allow_unverified_rust", False):
            spec["require_rust_verification"] = False
        if getattr(args, "verify_without_patches", False):
            spec["verify_without_patches"] = True
    return spec


def _fleet_spec_from_args(args):
    spec: Dict[str, Any] = {}
    if args.manifest:
        raw_path = Path(args.manifest).expanduser().resolve()
        raw_bytes = raw_path.read_bytes()
        if len(raw_bytes) > 512 * 1024:
            raise ValueError("--manifest exceeds 512 KiB limit")
        loaded = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("Fleet --manifest must be a JSON object")
        spec.update(loaded)

    if args.repos:
        existing = list(spec.get("repos") or [])
        for repo_path in args.repos:
            existing.append(dict(cwd=str(Path(repo_path).expanduser().resolve())))
        spec["repos"] = existing

    for opt in (
        "name",
        "kind",
        "fleet_budget_usd",
        "preset",
        "task",
        "focus",
        "model",
        "effort",
        "egress_profile",
        "verify_command",
        "base_url",
    ):
        val = getattr(args, opt, None)
        if val is not None:
            spec[opt] = val
    if args.max_parallel_repos != 4 or "max_parallel_repos" not in spec:
        spec["max_parallel_repos"] = args.max_parallel_repos
    if args.provider != _DEFAULT_FIX_PROVIDER or "provider" not in spec:
        spec["provider"] = args.provider
    if getattr(args, "direct", False):
        spec["execution_mode"] = "direct"
    elif getattr(args, "execution_mode", "managed") != "managed":
        spec["execution_mode"] = getattr(args, "execution_mode", "managed")
    inf = _inference_from_args(args)
    if inf is not None:
        spec["inference"] = inf
    if args.budget_usd != _DEFAULT_FIX_BUDGET_USD or "budget_usd" not in spec:
        spec["budget_usd"] = args.budget_usd
    if args.rust_action != "verify" or "rust_action" not in spec:
        spec["rust_action"] = args.rust_action
    if args.rust_test_runner != "auto" or "rust_test_runner" not in spec:
        spec["rust_test_runner"] = args.rust_test_runner
    if args.rust_sccache != "off" or "rust_sccache" not in spec:
        spec["rust_sccache"] = args.rust_sccache
    if args.rust_cache_mode != "auto" or "rust_cache_mode" not in spec:
        spec["rust_cache_mode"] = args.rust_cache_mode
    if args.cpus != _DEFAULT_CPUS or "cpus" not in spec:
        spec["cpus"] = args.cpus
    if args.memory != _DEFAULT_MEMORY or "memory" not in spec:
        spec["memory"] = args.memory
    if args.max_workers != _DEFAULT_MAX_WORKERS or "max_workers" not in spec:
        spec["max_workers"] = args.max_workers
    if (
        args.timeout_seconds != _DEFAULT_TIMEOUT_SECONDS
        or "timeout_seconds" not in spec
    ):
        spec["timeout_seconds"] = args.timeout_seconds
    return spec


def _maybe_open_rex_watch(swarm_id, args, cwd=None):
    if not getattr(args, "rex", False):
        return None
    from . import rex

    return rex.watch_swarm_in_rex(
        swarm_id,
        cwd=cwd,
        split=getattr(args, "rex_split", "right"),
        focus=False,
    )


def handle_swarm(args):
    """Execute a ``buildr swarm ...`` CLI action."""
    from .sandbox_client import SandboxApiError

    try:
        return _dispatch_swarm(args)
    except SandboxApiError as error:
        print("buildr: " + str(error), file=sys.stderr)
        return 2


def _dispatch_swarm(args):
    from . import swarm_builds
    from .swarm_store import SwarmStore

    action = args.swarm_action

    if action == "presets":
        result = swarm_builds.list_coding_presets(
            base_url=args.base_url, live=bool(args.live)
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(
                "Coding Swarm Presets ({}, source={}):".format(
                    result["count"], result["source"]
                )
            )
            for p in result["presets"]:
                waves_str = " -> ".join(
                    "[" + ",".join(w) + "]" for w in (p.get("waves") or [])
                )
                print(
                    "  {:16} {}w | egress={} | {}".format(
                        p["id"],
                        p.get("worker_count", len(p.get("workers") or [])),
                        p.get("default_egress_profile", "default"),
                        p.get("description", ""),
                    )
                )
                if waves_str:
                    print("    waves: " + waves_str)
        return 0

    if action == "rex":
        from . import rex

        ra = args.rex_action
        if ra == "init-lua":
            print(rex.generate_init_lua(buildr_bin=args.buildr))
            return 0
        if ra == "status":
            result = rex.rex_status(server=args.server)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(
                    "Rex installed: {} ({})".format(
                        "yes" if result["rex_installed"] else "no",
                        result.get("rex_path") or "-",
                    )
                )
                if result.get("version"):
                    print("Rex version: " + str(result["version"]))
                print(
                    "Inside Rex pane: {} (REX_BLOCK={})".format(
                        "yes" if result["in_rex"] else "no",
                        result.get("rex_block") or "-",
                    )
                )
                print(
                    "Connected to Rex server: "
                    + ("yes" if result["connected"] else "no")
                )
                if result.get("sessions"):
                    print("Sessions: {}".format(len(result["sessions"])))
                for err in result.get("errors") or []:
                    print("Note: " + err)
            return 0
        if ra == "dashboard":
            result = rex.open_dashboard(
                cwd=args.cwd,
                view=args.view,
                session=args.session,
                block=args.block,
                split=args.split,
                ratio=args.ratio,
                focus=not args.no_focus,
                label=args.label,
                server=args.server,
            )
            print(
                json.dumps(result, indent=2)
                if args.json
                else "Opened Buildr Swarms dashboard in Rex ({}, block={})".format(
                    result["placement"], result.get("block_id") or "-"
                )
            )
            return 0
        if ra == "watch":
            result = rex.watch_swarm_in_rex(
                args.swarm,
                worker=args.worker,
                cwd=args.cwd,
                session=args.session,
                block=args.block,
                split=None if args.tab else args.split,
                ratio=args.ratio,
                focus=args.focus,
                keep_open=not args.no_keep_open,
                server=args.server,
            )
            print(
                json.dumps(result, indent=2)
                if args.json
                else "Watching swarm {} in Rex ({}, block={})".format(
                    args.swarm, result["placement"], result.get("block_id") or "-"
                )
            )
            return 0
        raise ValueError("Unknown rex action: " + str(ra))

    if action == "plan":
        result = swarm_builds.plan_swarm(_build_spec_from_args(args))
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            ws = result["workspace"]
            sizing = result["cloud_sizing"]
            print(
                "Rust Swarm Plan: {} ({} action, {} packages, lockfile={})".format(
                    result["name"],
                    result["action"],
                    ws["package_count"],
                    ws["lockfile_hash"][:19],
                )
            )
            print(
                "Cloud sizing: {} workers max, pool={}, {} vCPU / {} each (0 local CPU/RAM slots)".format(
                    sizing["max_workers"],
                    sizing["recommended_pool_size"],
                    sizing["cpus_per_worker"],
                    sizing["memory_per_worker"],
                )
            )
            for w in result["workers"]:
                print(
                    "  [w{}] {:18} {}".format(
                        w["wave"], w["id"], " ".join(w["command"])
                    )
                )
        return 0

    if action == "doctor":
        result = swarm_builds.doctor(cwd=args.cwd, base_url=args.base_url)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print("StateSet Sandbox URL: " + result["base_url"])
            print(
                "API key configured: "
                + (
                    "yes"
                    if result["api_key_configured"]
                    else "NO (set STATESET_API_KEY)"
                )
            )
            print(
                "Controller /health reachable: "
                + ("yes" if result["controller_reachable"] else "no")
            )
            if result["rust_template_available"] is not None:
                print(
                    "Rust template available: "
                    + ("yes" if result["rust_template_available"] else "no")
                )
            for line in swarm_builds.format_pool_overview_lines(
                result.get("warm_pool")
            ):
                print(line)
            rex_info = result.get("rex") or {}
            if rex_info:
                print(
                    "Rex multiplexer: {} (installed={}{})".format(
                        "active pane" if rex_info.get("in_rex") else "outside Rex",
                        "yes" if rex_info.get("rex_installed") else "no",
                        (
                            ", block=" + str(rex_info["rex_block"])
                            if rex_info.get("rex_block")
                            else ""
                        ),
                    )
                )
            if result.get("workspace"):
                ws = result["workspace"]
                print(
                    "Cargo workspace: {} ({} package(s): {})".format(
                        ws["cwd"], ws["package_count"], ", ".join(ws["packages"][:12])
                    )
                )
            for err in result["errors"]:
                print("Issue: " + err)
        return 0 if not result["errors"] else 1

    if action == "run":
        spec = _build_spec_from_args(args)
        detach = bool(args.detach or args.rex)
        if args.request_key:
            from .submissions import submit

            submission = submit(
                "buildr_swarm_submit", dict(spec, request_key=args.request_key)
            )
            if submission["submission_state"] == "uncertain":
                print(json.dumps(submission, indent=2))
                return 2
            swarm_id = submission["result"]["swarm_id"]
            if detach:
                rex_res = _maybe_open_rex_watch(swarm_id, args, cwd=spec["cwd"])
                if rex_res is not None:
                    submission["rex"] = rex_res
                print(json.dumps(submission, indent=2))
                return 0
        else:
            store = SwarmStore(read_only=False)
            try:
                swarm_id = swarm_builds.create_build_swarm(store, spec)
                swarm_builds.spawn_controller(store, swarm_id)
            finally:
                store.close()
            if detach:
                out = dict(
                    swarm_id=swarm_id,
                    mode="build",
                    state="submitted",
                    local_cpu_slots_reserved=0,
                )
                rex_res = _maybe_open_rex_watch(swarm_id, args, cwd=spec["cwd"])
                if rex_res is not None:
                    out["rex"] = rex_res
                print(json.dumps(out, indent=2))
                return 0
        reader = SwarmStore(read_only=True)
        try:
            waited = swarm_builds.wait_swarms(reader, [swarm_id], timeout=None)
        finally:
            reader.close()
        swarm = waited["swarms"][0]
        print(
            json.dumps(swarm, indent=2)
            if args.json
            else "\n".join(swarm_builds.format_swarm_lines(swarm))
        )
        return waited["exit_code"]

    if action == "fanout":
        # Unified fan-out entry point: dispatches to multi-repo fleet when --repo/--manifest is given,
        # otherwise fans out coding agents + automatic Cloud Rust verification (when Cargo.toml exists).
        if args.manifest or args.repos:
            args.kind = None
            args.dry_run = bool(args.plan_only)
            args.swarm_action = "fleet"
            return _dispatch_swarm(args)
        args.agent_mode = None
        args.budget_tokens = None
        args.services = []
        args.require_wave_approval = False
        args.wave_gates = []
        args.no_collect_patches = False
        args.keep_sandboxes = False
        args.rust_cwd = None
        args.rust_cpus = args.cpus
        args.rust_memory = args.memory
        args.allow_unverified_rust = False
        args.verify_without_patches = False
        args.template = None
        args.image = None
        has_cargo = (Path(args.cwd).expanduser().resolve() / "Cargo.toml").is_file()
        args.auto_verify_rust = has_cargo and not bool(args.no_verify_rust)
        args.swarm_action = "code"
        return _dispatch_swarm(args)

    if action == "code":
        spec = _code_spec_from_args(args)
        if args.plan_only:
            result = swarm_builds.plan_coding_swarm(spec)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(
                    "Coding Swarm Plan: {} (provider={}, {} workers, budget=${:.2f}, auto_verify_rust={})".format(
                        result["name"],
                        result["provider"],
                        result["total_workers"],
                        result["budget"]["max_usd"],
                        result["auto_verify_rust"],
                    )
                )
                for w in result["workers"]:
                    deps = " <- " + ",".join(w["depends_on"]) if w["depends_on"] else ""
                    print(
                        "  [w{}] {:18} {:20} [{}]{}".format(
                            w["wave"], w["id"], w["role"][:20], w["provider"], deps
                        )
                    )
                if result.get("rust_verification_plan"):
                    rp = result["rust_verification_plan"]
                    print(
                        "Closed-loop Cloud Rust Verify: {} ({} worker(s), 0 local CPU slots)".format(
                            rp["action"], rp["total_workers"]
                        )
                    )
            return 0
        detach = bool(args.detach or args.rex)
        if args.request_key:
            from .submissions import submit

            submission = submit(
                "buildr_swarm_code", dict(spec, request_key=args.request_key)
            )
            if submission["submission_state"] == "uncertain":
                print(json.dumps(submission, indent=2))
                return 2
            swarm_id = submission["result"]["swarm_id"]
            if detach:
                rex_res = _maybe_open_rex_watch(swarm_id, args, cwd=spec["cwd"])
                if rex_res is not None:
                    submission["rex"] = rex_res
                print(json.dumps(submission, indent=2))
                return 0
        else:
            store = SwarmStore(read_only=False)
            try:
                swarm_id = swarm_builds.create_code_swarm(store, spec)
                swarm_builds.spawn_controller(store, swarm_id)
            finally:
                store.close()
            if detach:
                out = dict(
                    swarm_id=swarm_id,
                    mode="code",
                    state="submitted",
                    local_cpu_slots_reserved=0,
                )
                rex_res = _maybe_open_rex_watch(swarm_id, args, cwd=spec["cwd"])
                if rex_res is not None:
                    out["rex"] = rex_res
                print(json.dumps(out, indent=2))
                return 0
        reader = SwarmStore(read_only=True)
        try:
            waited = swarm_builds.wait_swarms(reader, [swarm_id], timeout=None)
        finally:
            reader.close()
        swarm = waited["swarms"][0]
        print(
            json.dumps(swarm, indent=2)
            if args.json
            else "\n".join(swarm_builds.format_swarm_lines(swarm))
        )
        return waited["exit_code"]

    if action == "fleet":
        spec = _fleet_spec_from_args(args)
        if args.dry_run:
            validated = swarm_builds.validate_fleet_spec(spec)
            if args.json:
                print(json.dumps(validated, indent=2))
            else:
                print(
                    "Fleet Plan: {} ({} repo(s), max_parallel={}, coding_budget=${:.2f}, 0 local CPU slots)".format(
                        validated["name"],
                        len(validated["repos"]),
                        validated["max_parallel_repos"],
                        validated["total_coding_budget_usd"],
                    )
                )
                for r in validated["repos"]:
                    print("  {:18} [{:9}] {}".format(r["id"], r["kind"], r["cwd"]))
            return 0
        detach = bool(args.detach or args.rex)
        if args.request_key:
            from .submissions import submit

            submission = submit(
                "buildr_swarm_fleet", dict(spec, request_key=args.request_key)
            )
            if submission["submission_state"] == "uncertain":
                print(json.dumps(submission, indent=2))
                return 2
            swarm_id = submission["result"]["swarm_id"]
            if detach:
                rex_res = _maybe_open_rex_watch(swarm_id, args)
                if rex_res is not None:
                    submission["rex"] = rex_res
                print(json.dumps(submission, indent=2))
                return 0
        else:
            store = SwarmStore(read_only=False)
            try:
                swarm_id = swarm_builds.create_fleet_swarm(store, spec)
                swarm_builds.spawn_controller(store, swarm_id)
            finally:
                store.close()
            if detach:
                out = dict(
                    swarm_id=swarm_id,
                    mode="fleet",
                    state="submitted",
                    local_cpu_slots_reserved=0,
                )
                rex_res = _maybe_open_rex_watch(swarm_id, args)
                if rex_res is not None:
                    out["rex"] = rex_res
                print(json.dumps(out, indent=2))
                return 0
        reader = SwarmStore(read_only=True)
        try:
            waited = swarm_builds.wait_swarms(reader, [swarm_id], timeout=None)
        finally:
            reader.close()
        swarm = waited["swarms"][0]
        print(
            json.dumps(swarm, indent=2)
            if args.json
            else "\n".join(swarm_builds.format_swarm_lines(swarm))
        )
        return waited["exit_code"]

    if action == "verify":
        spec = dict(
            action=args.rust_action,
            max_workers=args.max_workers,
            shard_by=args.shard_by,
            release=args.release,
            test_runner=args.test_runner,
            sccache=args.sccache,
            cache_mode=args.cache_mode,
            cpus=args.cpus,
            memory=args.memory,
            timeout_seconds=args.timeout_seconds,
            template=args.template,
            allow_empty_patches=bool(args.allow_empty_patches),
        )
        if args.swarm:
            spec["swarm_id"] = args.swarm
        if args.cwd:
            spec["cwd"] = str(Path(args.cwd).expanduser().resolve())
        if args.patch_files:
            spec["patch_files"] = [
                str(Path(p).expanduser().resolve()) for p in args.patch_files
            ]
        if args.worker_ids:
            spec["worker_ids"] = list(args.worker_ids)
        if args.packages:
            spec["packages"] = list(args.packages)
        if args.cargo_args:
            spec["cargo_args"] = list(args.cargo_args)
        for opt in ("name", "image", "base_url"):
            if getattr(args, opt, None):
                spec[opt] = getattr(args, opt)
        detach = bool(args.detach or args.rex)
        if args.request_key:
            from .submissions import submit

            submission = submit(
                "buildr_swarm_verify", dict(spec, request_key=args.request_key)
            )
            if submission["submission_state"] == "uncertain":
                print(json.dumps(submission, indent=2))
                return 2
            swarm_id = submission["result"]["swarm_id"]
            if detach:
                rex_res = _maybe_open_rex_watch(swarm_id, args, cwd=spec.get("cwd"))
                if rex_res is not None:
                    submission["rex"] = rex_res
                print(json.dumps(submission, indent=2))
                return 0
        else:
            store = SwarmStore(read_only=False)
            try:
                swarm_id = swarm_builds.create_verify_swarm(store, spec)
                swarm_builds.spawn_controller(store, swarm_id)
            finally:
                store.close()
            if detach:
                out = dict(
                    swarm_id=swarm_id,
                    mode="build",
                    state="submitted",
                    local_cpu_slots_reserved=0,
                )
                rex_res = _maybe_open_rex_watch(swarm_id, args, cwd=spec.get("cwd"))
                if rex_res is not None:
                    out["rex"] = rex_res
                print(json.dumps(out, indent=2))
                return 0
        reader = SwarmStore(read_only=True)
        try:
            waited = swarm_builds.wait_swarms(reader, [swarm_id], timeout=None)
        finally:
            reader.close()
        swarm = waited["swarms"][0]
        print(
            json.dumps(swarm, indent=2)
            if args.json
            else "\n".join(swarm_builds.format_swarm_lines(swarm))
        )
        return waited["exit_code"]

    if action == "fix":
        spec = dict(
            provider=args.provider,
            budget_usd=args.budget_usd,
            max_fix_attempts=args.max_fix_attempts,
            instructions=args.instructions,
            cpus=args.cpus,
            memory=args.memory,
            max_workers=args.max_workers,
            timeout_seconds=args.timeout_seconds,
        )
        if args.swarm:
            spec["swarm_id"] = args.swarm
        if args.cwd:
            spec["cwd"] = str(Path(args.cwd).expanduser().resolve())
        if args.task:
            spec["task"] = args.task
        if args.verify_command:
            spec["verify_command"] = args.verify_command
        for opt in ("model", "effort", "image", "base_url"):
            if getattr(args, opt, None):
                spec[opt] = getattr(args, opt)
        if args.request_key:
            from .submissions import submit

            submission = submit(
                "buildr_swarm_fix", dict(spec, request_key=args.request_key)
            )
            if not args.wait or submission["submission_state"] == "uncertain":
                print(json.dumps(submission, indent=2))
                return 2 if submission["submission_state"] == "uncertain" else 0
            swarm_id = submission["result"]["swarm_id"]
        else:
            store = SwarmStore(read_only=False)
            try:
                swarm_id = swarm_builds.create_fix_swarm(store, spec)
                swarm_builds.spawn_controller(store, swarm_id)
            finally:
                store.close()
            if not args.wait:
                print(
                    json.dumps(
                        dict(
                            swarm_id=swarm_id,
                            mode="fix",
                            state="submitted",
                            local_cpu_slots_reserved=0,
                        ),
                        indent=2,
                    )
                )
                return 0
        reader = SwarmStore(read_only=True)
        try:
            waited = swarm_builds.wait_swarms(reader, [swarm_id], timeout=None)
        finally:
            reader.close()
        swarm = waited["swarms"][0]
        print(
            json.dumps(swarm, indent=2)
            if args.json
            else "\n".join(swarm_builds.format_swarm_lines(swarm))
        )
        return waited["exit_code"]

    read_only = action in (
        "list",
        "show",
        "report",
        "watch",
        "logs",
        "wait",
        "patches",
        "caches",
    )
    store = SwarmStore(read_only=read_only)
    try:
        if action == "list":
            with store.read_snapshot():
                rows = store.list_swarms(
                    active=args.active, repo=args.repo, limit=args.limit
                )
            if args.json:
                print(
                    json.dumps(
                        dict(initialized=store.db is not None, swarms=rows), indent=2
                    )
                )
            elif not rows:
                print("No cloud swarms recorded.")
            else:
                for row in rows:
                    print(
                        "{} {:11} [{:5}] {:>2}w | {} | {}".format(
                            row["id"],
                            row["state"],
                            row["mode"],
                            row["worker_total"],
                            Path(row["cwd"]).name,
                            row["name"],
                        )
                    )
            return 0

        if action == "caches":
            with store.read_snapshot():
                rows = store.list_caches(repo=args.repo, limit=args.limit)
            if args.json:
                print(
                    json.dumps(
                        dict(initialized=store.db is not None, caches=rows), indent=2
                    )
                )
            elif not rows:
                print("No warm Rust swarm caches recorded.")
            else:
                for row in rows:
                    print(
                        "{:10} {:6} hits={:<3} {} | {}".format(
                            row["strategy"],
                            row["status"],
                            row["hits"],
                            row["lockfile_hash"][:19],
                            row["cwd"] or row["repo_url"],
                        )
                    )
            return 0

        if action == "show":
            with store.read_snapshot():
                row = store.get_swarm(args.swarm)
            print(
                json.dumps(row, indent=2)
                if args.json
                else "\n".join(swarm_builds.format_swarm_lines(row))
            )
            return 0

        if action == "report":
            rep = swarm_builds.build_swarm_report(
                store,
                args.swarm,
                check_patches=bool(args.check_patches),
                include_remote=bool(args.include_remote),
            )
            want_json = bool(args.json or args.report_format == "json")
            rendered = json.dumps(rep, indent=2) if want_json else rep["markdown"]
            if args.output:
                out_path = Path(args.output).expanduser().resolve()
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(
                    rendered if rendered.endswith("\n") else rendered + "\n",
                    encoding="utf-8",
                )
            print(rendered.rstrip("\n"))
            return 0

        if action == "watch":
            interval = max(0.2, min(30.0, float(args.interval)))
            deadline = (
                None
                if args.timeout is None
                else (time.monotonic() + float(args.timeout))
            )
            is_tty = bool(sys.stdout.isatty()) and not args.json
            last_rendered = None
            while True:
                with store.read_snapshot():
                    row = store.get_swarm(args.swarm)
                if not args.json:
                    rendered = "\n".join(swarm_builds.format_swarm_lines(row))
                    if is_tty:
                        sys.stdout.write("\x1b[2J\x1b[H" + rendered + "\n")
                        if not row["complete"]:
                            sys.stdout.write(
                                "\nWatching swarm {} (Ctrl+C to detach; cloud work continues)...\n".format(
                                    args.swarm
                                )
                            )
                        sys.stdout.flush()
                    elif rendered != last_rendered:
                        print(rendered, flush=True)
                        last_rendered = rendered
                if row["complete"]:
                    if args.json:
                        print(json.dumps(row, indent=2))
                    return (
                        0
                        if row["state"] == "succeeded"
                        else (2 if row["state"] == "uncertain" else 1)
                    )
                if deadline is not None and time.monotonic() >= deadline:
                    if args.json:
                        print(json.dumps(dict(timed_out=True, swarm=row), indent=2))
                    else:
                        print("Watch timed out; cloud swarm continues.")
                    return 124
                time.sleep(
                    interval
                    if deadline is None
                    else min(interval, max(0.05, deadline - time.monotonic()))
                )

        if action == "wait":
            result = swarm_builds.wait_swarms(store, args.swarms, timeout=args.timeout)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                for row in result["swarms"]:
                    print("\n".join(swarm_builds.format_swarm_lines(row)))
                if result["timed_out"]:
                    print("Wait timed out; cloud swarm continues.")
            return result["exit_code"]

        if action == "logs":
            if args.follow and not args.json:
                swarm = store.get_swarm(args.swarm)
                workers = swarm["workers"]
                if args.worker == "_controller":
                    log_path = Path(swarm["controller_log_path"])
                else:
                    match = (
                        next(
                            (w for w in workers if w["worker_id"] == args.worker), None
                        )
                        if args.worker
                        else (
                            next(
                                (
                                    w
                                    for w in workers
                                    if w["state"] in ("failed", "uncertain", "running")
                                ),
                                workers[0] if workers else None,
                            )
                        )
                    )
                    if match is None:
                        raise ValueError("Unknown worker for swarm " + args.swarm)
                    log_path = Path(match["log_path"])
                offset = 0
                while True:
                    if log_path.exists():
                        with log_path.open("rb") as handle:
                            handle.seek(offset)
                            chunk = handle.read()
                            offset = handle.tell()
                        if chunk:
                            print(
                                chunk.decode("utf-8", errors="replace"),
                                end="",
                                flush=True,
                            )
                    current = store.get_swarm(args.swarm)
                    if current["complete"] and (
                        not log_path.exists() or log_path.stat().st_size <= offset
                    ):
                        break
                    time.sleep(0.3)
                return 0
            result = swarm_builds.read_worker_logs(
                store, args.swarm, worker_id=args.worker, lines=args.lines
            )
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                if not result["available"]:
                    print(
                        "No log available yet for {}/{}".format(
                            result["swarm_id"], result["worker_id"]
                        )
                    )
                else:
                    print("\n".join(result["lines"]))
            return 0

        if action == "patches":
            result = swarm_builds.inspect_swarm_patches(
                store,
                args.swarm,
                check=bool(args.check),
                save_dir=args.save_dir,
                include_diff=bool(args.diff),
                worker_id=args.worker,
                max_lines=args.max_lines,
            )
            if args.json:
                print(json.dumps(result, indent=2))
            elif not result["patches"]:
                print("No patches collected for swarm " + args.swarm)
            else:
                for p in result["patches"]:
                    repo_tag = "[{}] ".format(p["repo_id"]) if p.get("repo_id") else ""
                    check_tag = ""
                    if "clean_apply" in p:
                        check_tag = " | CLEAN" if p["clean_apply"] else " | CONFLICT"
                    print(
                        "{}{} | {} B | sha256:{}{} | {}".format(
                            repo_tag,
                            p["worker_id"],
                            p["bytes"],
                            p["sha256"][:12],
                            check_tag,
                            p["local_path"],
                        )
                    )
                    if p.get("check_error"):
                        print("    " + p["check_error"][:160])
                    if args.diff and p.get("diff"):
                        print(p["diff"])
                        if p.get("diff_truncated"):
                            print(
                                "... (truncated; showing up to {} of {} lines)".format(
                                    args.max_lines, p.get("diff_total_lines", "?")
                                )
                            )
                print(
                    "Review patches before applying explicitly with: git apply <patch-file>"
                )
            return 0

        if action == "steer":
            result = swarm_builds.steer_swarm(
                store, args.swarm, args.message, worker_id=args.worker
            )
            print(
                json.dumps(result, indent=2)
                if args.json
                else "Steered swarm {} (remote={})".format(
                    args.swarm, result.get("remote_status") or "ok"
                )
            )
            return 0

        if action == "approve":
            result = swarm_builds.approve_swarm_wave(
                store, args.swarm, steering_prompt=args.message
            )
            print(
                json.dumps(result, indent=2)
                if args.json
                else "Approved wave gate for swarm {} (remote={})".format(
                    args.swarm, result.get("remote_status") or "running"
                )
            )
            return 0

        if action == "pr":
            opts = dict(draft=not bool(args.ready))
            for opt in ("repo", "base_branch", "branch_name", "title", "body"):
                if getattr(args, opt, None):
                    opts[opt] = getattr(args, opt)
            if args.allow_conflicts:
                opts["allow_conflicts"] = True
            result = swarm_builds.create_swarm_pr(store, args.swarm, options=opts)
            print(
                json.dumps(result, indent=2)
                if args.json
                else "Created PR for swarm {}: {}".format(
                    args.swarm,
                    (result.get("pull_request") or {}).get("url")
                    or json.dumps(result.get("pull_request")),
                )
            )
            return 0

        if action == "cancel":
            result = swarm_builds.cancel_swarm(store, args.swarm)
            print(
                json.dumps(result, indent=2)
                if args.json
                else "\n".join(swarm_builds.format_swarm_lines(result))
            )
            return 0

        if action == "reconcile":
            result = swarm_builds.reconcile_swarm(store, args.swarm)
            print(
                json.dumps(result, indent=2)
                if args.json
                else "\n".join(swarm_builds.format_swarm_lines(result))
            )
            return 0

        raise ValueError("Unknown swarm action: " + str(action))
    finally:
        store.close()
