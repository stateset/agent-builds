"""CLI subcommands for ``buildr swarm ...`` cloud Rust build swarms."""

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import time

# Kept as lightweight literals so ``buildr --help`` and ``buildr run`` never
# import ``swarm_builds``, ``swarm_store``, or ``store`` while building parsers.
_VALID_ACTIONS = ("check", "clippy", "test", "build", "verify", "custom")
_VALID_SHARD_MODES = ("auto", "package", "action", "single")
_VALID_CACHE_MODES = ("auto", "snapshot", "repo_cache", "none")
_VALID_SYNC_MODES = ("auto", "delta", "archive")
_VALID_TEST_RUNNERS = ("cargo", "nextest", "auto")
_VALID_SCCACHE_MODES = ("off", "auto", "on")
_VALID_FIX_PROVIDERS = ("agy", "claude-code", "codex", "gemini-cli", "opencode")
_VALID_ISOLATION = ("container", "gvisor", "microvm", "kata")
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
        help="Offload Rust builds to a cloud swarm of StateSet Sandbox workers (0 local CPU slots)",
    )
    sw_sub = swarms.add_subparsers(dest="swarm_action", required=True)

    # plan
    plan = sw_sub.add_parser(
        "plan",
        help="Discover Cargo workspace and plan parallel cloud workers (read-only, offline)",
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
    run.add_argument("--base-url", help="Override STATESET_BASE_URL for this swarm")
    run.add_argument("--json", action="store_true")
    run.add_argument("command", nargs=argparse.REMAINDER)

    # list
    listing = sw_sub.add_parser(
        "list", help="List cloud build swarms without initializing state"
    )
    listing.add_argument("--active", action="store_true")
    listing.add_argument("--repo")
    listing.add_argument("--limit", type=int, default=20)
    listing.add_argument("--json", action="store_true")

    # show
    show = sw_sub.add_parser("show", help="Inspect one cloud build swarm handle")
    show.add_argument("swarm")
    show.add_argument("--json", action="store_true")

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

    # cancel
    cancel = sw_sub.add_parser(
        "cancel",
        help="Explicitly cancel a cloud build swarm and stop its remote sandboxes",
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
    fix.add_argument("--effort")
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
        help="Inspect or export unified git patches collected by a Mode 2 fix swarm (never auto-applies)",
    )
    patches.add_argument("swarm")
    patches.add_argument(
        "--save-dir", help="Optional directory to copy patch files into"
    )
    patches.add_argument("--json", action="store_true")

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
        help="Check StateSet Sandbox API connectivity, Rust template, and Cargo workspace (read-only)",
    )
    doc.add_argument("--cwd", default=os.getcwd())
    doc.add_argument("--base-url")
    doc.add_argument("--json", action="store_true")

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
        if args.request_key:
            from .submissions import submit

            submission = submit(
                "buildr_swarm_submit", dict(spec, request_key=args.request_key)
            )
            if args.detach or submission["submission_state"] == "uncertain":
                print(json.dumps(submission, indent=2))
                return 2 if submission["submission_state"] == "uncertain" else 0
            swarm_id = submission["result"]["swarm_id"]
        else:
            store = SwarmStore(read_only=False)
            try:
                swarm_id = swarm_builds.create_build_swarm(store, spec)
                swarm_builds.spawn_controller(store, swarm_id)
            finally:
                store.close()
            if args.detach:
                print(
                    json.dumps(
                        dict(
                            swarm_id=swarm_id,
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

    read_only = action in ("list", "show", "logs", "wait", "patches", "caches")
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
                print("No cloud build swarms recorded.")
            else:
                for row in rows:
                    print(
                        "{} {:11} [{}] {:>2}w | {} | {}".format(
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
            with store.read_snapshot():
                row = store.get_swarm(args.swarm)
            patches = row.get("patches") or []
            if args.save_dir and patches:
                dest_dir = Path(args.save_dir).expanduser().resolve()
                dest_dir.mkdir(parents=True, exist_ok=True)
                for entry in patches:
                    src = Path(entry["local_path"])
                    if src.is_file():
                        copied = dest_dir / src.name
                        shutil.copy2(str(src), str(copied))
                        entry["saved_to"] = str(copied)
            if args.json:
                print(
                    json.dumps(
                        dict(
                            swarm_id=args.swarm,
                            patches=patches,
                            note="Patches are never auto-applied. Review and run git apply explicitly.",
                        ),
                        indent=2,
                    )
                )
            elif not patches:
                print("No patches collected for swarm " + args.swarm)
            else:
                for p in patches:
                    print(
                        "{} | {} B | sha256:{} | {}".format(
                            p["worker_id"],
                            p["bytes"],
                            p["sha256"][:12],
                            p["local_path"],
                        )
                    )
                print(
                    "Review patches before applying explicitly with: git apply <patch-file>"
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
