"""First-class Rex multiplexer integration for Buildr coding & Rust build swarms.

Strictly read-only during detection and inspection; tabs, splits, and panes are
only created when explicitly invoked by the operator or an explicit MCP/CLI
action. Never passes secret environment variables via ``rex --env`` and never
kills or restarts Rex servers.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional

VALID_SPLIT_DIRECTIONS = ("right", "left", "above", "below")
_DEFAULT_TIMEOUT = 10.0


def buildr_executable():
    """Return the preferred Buildr executable path for Rex pane launches."""
    repo_script = Path(__file__).resolve().parent.parent / "buildr"
    if repo_script.is_file() and os.access(str(repo_script), os.X_OK):
        return [str(repo_script)]
    found = shutil.which("buildr")
    if found:
        return [found]
    return [sys.executable, "-m", "agent_builds"]


def rex_binary(override=None):
    """Locate the installed ``rex`` CLI executable without executing it."""
    if override:
        return str(override)
    env_bin = os.environ.get("BUILDR_REX_BIN", "").strip()
    if env_bin:
        return env_bin
    return shutil.which("rex")


def detect_rex_env():
    """Inspect Rex environment variables and binary presence without spawning processes."""
    block = os.environ.get("REX_BLOCK", "").strip() or None
    client = os.environ.get("REX_CLIENT", "").strip() or None
    runtime_dir = os.environ.get("REX_RUNTIME_DIR", "").strip() or None
    binary = rex_binary()
    return dict(
        in_rex=bool(block),
        rex_block=block,
        rex_client=client,
        rex_runtime_dir=runtime_dir,
        rex_installed=bool(binary),
        rex_path=binary,
    )


def _run_rex(args, timeout=_DEFAULT_TIMEOUT, binary=None, server=None):
    exe = rex_binary(binary)
    if not exe:
        raise ValueError(
            "Rex CLI (`rex`) was not found on PATH. Install Rex or set BUILDR_REX_BIN."
        )
    cmd: List[str] = [exe, "--autostart=false"]
    if server:
        cmd.extend(["-S", str(server)])
    cmd.extend(list(args))
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=float(timeout),
        )
    except FileNotFoundError:
        raise ValueError("Rex executable not found: " + exe)
    except subprocess.TimeoutExpired:
        raise ValueError(
            "Rex command timed out after {:.1f}s: {}".format(
                float(timeout), " ".join(args[:4])
            )
        )
    return proc


def _parse_json_stdout(proc, label):
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise ValueError(
            "Rex {} failed (exit {}): {}".format(
                label, proc.returncode, err[:400] or "unknown error"
            )
        )
    raw = (proc.stdout or "").strip()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise ValueError("Rex {} returned invalid JSON: {}".format(label, exc))


def _resolve_target_flags(session=None, block=None):
    flags: List[str] = []
    if session:
        flags.extend(["-s", str(session)])
    if block:
        flags.extend(["-b", str(block)])
    return flags


def rex_status(timeout=5.0, binary=None, server=None):
    """Read-only inspection of Rex installation, active pane, session, and sessions list."""
    env = detect_rex_env()
    if binary:
        env["rex_path"] = str(binary)
        env["rex_installed"] = True
    report: Dict[str, Any] = dict(
        env,
        connected=False,
        version=None,
        whoami=None,
        sessions=[],
        windows=[],
        errors=[],
    )
    if not env["rex_installed"]:
        report["errors"].append("Rex CLI not installed on PATH")
        return report

    try:
        ver_proc = _run_rex(["version"], timeout=timeout, binary=binary, server=None)
        if ver_proc.returncode == 0 and ver_proc.stdout.strip():
            report["version"] = ver_proc.stdout.strip().splitlines()[0]
    except ValueError as exc:
        report["errors"].append(str(exc))

    try:
        whoami_proc = _run_rex(
            ["whoami", "--json"], timeout=timeout, binary=binary, server=server
        )
        if whoami_proc.returncode == 0 and whoami_proc.stdout.strip():
            whoami = _parse_json_stdout(whoami_proc, "whoami")
            report["whoami"] = whoami
            report["connected"] = True
        else:
            err = (whoami_proc.stderr or whoami_proc.stdout or "").strip()
            if err:
                report["errors"].append("whoami: " + err[:300])
    except ValueError as exc:
        report["errors"].append(str(exc))

    if report["connected"]:
        try:
            ls_proc = _run_rex(
                ["ls", "--json"], timeout=timeout, binary=binary, server=server
            )
            if ls_proc.returncode == 0 and ls_proc.stdout.strip():
                ls_data = _parse_json_stdout(ls_proc, "ls")
                if isinstance(ls_data, list):
                    report["sessions"] = ls_data
                elif isinstance(ls_data, dict):
                    report["sessions"] = list(ls_data.get("sessions") or [])
        except ValueError as exc:
            report["errors"].append(str(exc))

        try:
            win_args = ["window", "ls", "--json"]
            if env["rex_block"] and not server:
                win_args = ["window", "ls", "-s", env["rex_block"], "--json"]
            win_proc = _run_rex(win_args, timeout=timeout, binary=binary, server=server)
            if win_proc.returncode == 0 and win_proc.stdout.strip():
                win_data = _parse_json_stdout(win_proc, "window ls")
                if isinstance(win_data, list):
                    report["windows"] = win_data
                elif isinstance(win_data, dict):
                    report["windows"] = list(win_data.get("windows") or [])
        except ValueError:
            pass

    return report


def launch_in_rex(
    command,
    *,
    cwd=None,
    label="Buildr Swarm",
    session=None,
    block=None,
    split=None,
    ratio=40,
    focus=False,
    keep_open=True,
    server=None,
    binary=None,
    timeout=_DEFAULT_TIMEOUT,
):
    """Explicitly open a Rex tab or split pane running ``command``.

    Uses ``rex split`` when ``split`` is given (``right|left|above|below``) or
    ``rex window new`` otherwise. Never passes secrets via ``--env``.
    """
    if not isinstance(command, (list, tuple)) or not command:
        raise ValueError("command must be a nonempty argv list")
    cmd_argv = [str(part) for part in command]
    clean_label = str(label or "Buildr Swarm").strip()[:80] or "Buildr Swarm"
    ratio_int = int(ratio)
    if not 1 <= ratio_int <= 99:
        raise ValueError("split ratio must be between 1 and 99")

    if split is not None:
        direction = str(split).strip().lower()
        if direction not in VALID_SPLIT_DIRECTIONS:
            raise ValueError(
                "split direction must be one of: " + ", ".join(VALID_SPLIT_DIRECTIONS)
            )
        anchor = block or (os.environ.get("REX_BLOCK", "").strip() or None)
        args: List[str] = ["split", "--split=" + direction, "--ratio", str(ratio_int)]
        args.extend(_resolve_target_flags(session=session, block=anchor))
        args.extend(["--label", clean_label])
        if cwd:
            args.extend(["-c", str(Path(cwd).expanduser().resolve())])
        if keep_open:
            args.append("--keep-open")
        if not focus:
            args.append("--focus=false")
        args.append("--json")
        args.append("--")
        args.extend(cmd_argv)
        proc = _run_rex(args, timeout=timeout, binary=binary, server=server)
        created = _parse_json_stdout(proc, "split")
        placement = "split:" + direction
    else:
        args = ["window", "new"]
        if session:
            args.extend(["-s", str(session)])
        args.append(clean_label)
        if cwd:
            args.extend(["-c", str(Path(cwd).expanduser().resolve())])
        if keep_open:
            args.append("--keep-open")
        if not focus:
            args.append("--focus=false")
        args.append("--json")
        args.append("--")
        args.extend(cmd_argv)
        proc = _run_rex(args, timeout=timeout, binary=binary, server=server)
        created = _parse_json_stdout(proc, "window new")
        placement = "window"

    block_ids = list(created.get("block_ids") or [])
    return dict(
        launched=True,
        placement=placement,
        label=clean_label,
        window_id=created.get("window_id"),
        block_ids=block_ids,
        block_id=block_ids[0] if block_ids else None,
        command=cmd_argv,
        raw=created,
    )


def open_dashboard(
    *,
    cwd=None,
    view="swarms",
    session=None,
    block=None,
    split=None,
    ratio=40,
    focus=True,
    label="Buildr Swarms",
    server=None,
    binary=None,
):
    """Explicitly open the Buildr TUI (defaulting to View 16 Cloud Swarms) inside Rex."""
    target_cwd = str(Path(cwd or os.getcwd()).expanduser().resolve())
    cmd = buildr_executable() + ["tui", "--cwd", target_cwd, "--view", str(view)]
    return launch_in_rex(
        cmd,
        cwd=target_cwd,
        label=label,
        session=session,
        block=block,
        split=split,
        ratio=ratio,
        focus=focus,
        keep_open=False,
        server=server,
        binary=binary,
    )


def watch_swarm_in_rex(
    swarm_id,
    *,
    worker=None,
    cwd=None,
    session=None,
    block=None,
    split="right",
    ratio=40,
    focus=False,
    keep_open=True,
    server=None,
    binary=None,
):
    """Explicitly open a Rex pane or tab live-watching a cloud coding/build/fleet swarm."""
    if worker:
        cmd = buildr_executable() + [
            "swarm",
            "logs",
            str(swarm_id),
            "--worker",
            str(worker),
            "--follow",
        ]
        label = "Swarm {} ({})".format(str(swarm_id)[:8], str(worker)[:24])
    else:
        cmd = buildr_executable() + ["swarm", "watch", str(swarm_id)]
        label = "Swarm " + str(swarm_id)[:12]
    return launch_in_rex(
        cmd,
        cwd=cwd,
        label=label,
        session=session,
        block=block,
        split=split,
        ratio=ratio,
        focus=focus,
        keep_open=keep_open,
        server=server,
        binary=binary,
    )


def capture_block(block_id, lines=80, timeout=5.0, binary=None, server=None):
    """Read-only capture of bounded recent scrollback from a Rex pane."""
    if not isinstance(block_id, str) or not block_id.strip():
        raise ValueError("block_id is required")
    lines = max(1, min(500, int(lines)))
    proc = _run_rex(
        ["capture", "-b", block_id.strip(), "--trim", "--unwrap"],
        timeout=timeout,
        binary=binary,
        server=server,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise ValueError(
            "Rex capture failed (exit {}): {}".format(proc.returncode, err[:300])
        )
    all_lines = proc.stdout.splitlines()
    return dict(
        block_id=block_id.strip(),
        lines=all_lines[-lines:],
        total_lines=len(all_lines),
        untrusted_output=True,
    )


def generate_init_lua(buildr_bin=None):
    """Return a ready-to-add Rex ``init.lua`` module for Buildr Coding & Rust Swarms.

    Users can append or ``dofile(...)`` this in ``~/.config/rex/init.lua`` to run
    swarms from Rex's command palette, keybindings, or ``rex do``.
    """
    exe = buildr_bin or buildr_executable()[0]
    escaped = str(exe).replace("\\", "\\\\").replace('"', '\\"')
    return """-- Buildr Coding & Cloud Rust Build Swarms integration for Rex (~/.config/rex/init.lua)
-- Actions can be run from the Rex command palette or CLI via `rex do <action> ...`
local BUILDR = "{buildr}"

rex.action({{
  name = "buildr_swarms_dashboard",
  title = "Buildr: Open Cloud Swarms Dashboard",
  run = function(ctx)
    local cwd = (ctx and ctx.cwd) or "."
    return rex.call("session.new_window", {{
      session_id = ctx and ctx.session_id or nil,
      label = "Buildr Swarms",
      cwd = cwd,
      command = {{ BUILDR, "tui", "--cwd", cwd, "--view", "swarms" }},
    }})
  end,
}})

rex.action({{
  name = "buildr_rust_verify",
  title = "Buildr: Cloud Rust Verify (0 Local CPU)",
  args = {{
    action = "string?",
    max_workers = "integer?",
    test_runner = "string?",
  }},
  run = function(ctx, args)
    local cwd = (ctx and ctx.cwd) or "."
    local act = (args and args.action) or "verify"
    local workers = tostring((args and args.max_workers) or 4)
    local runner = (args and args.test_runner) or "auto"
    return rex.call("session.new_split", {{
      session_id = ctx and ctx.session_id or nil,
      block_id = ctx and ctx.block_id or nil,
      direction = "right",
      ratio = 40,
      label = "Rust " .. act,
      cwd = cwd,
      keep_open = true,
      command = {{
        BUILDR, "swarm", "run",
        "--cwd", cwd,
        "--action", act,
        "--max-workers", workers,
        "--test-runner", runner,
        "--sccache", "auto",
      }},
    }})
  end,
}})

rex.action({{
  name = "buildr_code_fanout",
  title = "Buildr: Fan Out Coding & Rust Swarm",
  args = {{
    task = "string",
    preset = "string?",
    provider = "string?",
    execution_mode = "string?",
    inference = "string?",
    rust_verify_strategy = "string?",
    budget_usd = "number?",
  }},
  run = function(ctx, args)
    local cwd = (ctx and ctx.cwd) or "."
    local cmd = {{
      BUILDR, "swarm", "fanout",
      "--cwd", cwd,
      "--task", args.task,
      "--provider", (args and args.provider) or "agy",
      "--budget-usd", tostring((args and args.budget_usd) or 5),
    }}
    if args and args.preset and args.preset ~= "" then
      table.insert(cmd, "--preset")
      table.insert(cmd, args.preset)
    end
    if args and args.execution_mode and args.execution_mode ~= "" then
      table.insert(cmd, "--execution-mode")
      table.insert(cmd, args.execution_mode)
    end
    if args and args.inference and args.inference ~= "" then
      table.insert(cmd, "--inference")
      table.insert(cmd, args.inference)
    end
    if args and args.rust_verify_strategy and args.rust_verify_strategy ~= "" then
      table.insert(cmd, "--rust-verify-strategy")
      table.insert(cmd, args.rust_verify_strategy)
    end
    return rex.call("session.new_split", {{
      session_id = ctx and ctx.session_id or nil,
      block_id = ctx and ctx.block_id or nil,
      direction = "right",
      ratio = 40,
      label = "Swarm Fanout",
      cwd = cwd,
      keep_open = true,
      command = cmd,
    }})
  end,
}})

rex.action({{
  name = "buildr_swarm_verify_patches",
  title = "Buildr: Verify Swarm Patches on sandbox-rust",
  args = {{
    swarm_id = "string",
    action = "string?",
    test_runner = "string?",
  }},
  run = function(ctx, args)
    local cwd = (ctx and ctx.cwd) or "."
    local act = (args and args.action) or "verify"
    local runner = (args and args.test_runner) or "auto"
    return rex.call("session.new_split", {{
      session_id = ctx and ctx.session_id or nil,
      block_id = ctx and ctx.block_id or nil,
      direction = "right",
      ratio = 40,
      label = "Verify " .. string.sub(args.swarm_id, 1, 12),
      cwd = cwd,
      keep_open = true,
      command = {{
        BUILDR, "swarm", "verify", args.swarm_id,
        "--action", act,
        "--test-runner", runner,
        "--sccache", "auto",
      }},
    }})
  end,
}})

rex.action({{
  name = "buildr_swarm_watch",
  title = "Buildr: Watch Cloud Swarm",
  args = {{
    swarm_id = "string?",
  }},
  run = function(ctx, args)
    local sid = args and args.swarm_id or ""
    if sid == "" then
      return rex.call("session.new_split", {{
        session_id = ctx and ctx.session_id or nil,
        block_id = ctx and ctx.block_id or nil,
        direction = "right",
        ratio = 40,
        label = "Buildr Swarms",
        command = {{ BUILDR, "tui", "--view", "swarms" }},
      }})
    end
    return rex.call("session.new_split", {{
      session_id = ctx and ctx.session_id or nil,
      block_id = ctx and ctx.block_id or nil,
      direction = "right",
      ratio = 40,
      label = "Swarm " .. string.sub(sid, 1, 12),
      keep_open = true,
      command = {{ BUILDR, "swarm", "watch", sid }},
    }})
  end,
}})

rex.action({{
  name = "buildr_swarm_report",
  title = "Buildr: Swarm Report & Diff Preview",
  args = {{
    swarm_id = "string",
    diff = "boolean?",
  }},
  run = function(ctx, args)
    local sid = args.swarm_id
    local cmd = (args and args.diff)
      and {{ BUILDR, "swarm", "patches", sid, "--check", "--diff" }}
      or {{ BUILDR, "swarm", "report", sid, "--check-patches" }}
    return rex.call("session.new_split", {{
      session_id = ctx and ctx.session_id or nil,
      block_id = ctx and ctx.block_id or nil,
      direction = "right",
      ratio = 40,
      label = ((args and args.diff) and "Diff " or "Report ") .. string.sub(sid, 1, 12),
      keep_open = true,
      command = cmd,
    }})
  end,
}})

-- Optional keybindings (uncomment to enable in ~/.config/rex/init.lua):
-- rex.bind("alt+shift+s", "buildr_swarms_dashboard")
-- rex.bind("alt+shift+r", "buildr_rust_verify")
""".format(buildr=escaped)
