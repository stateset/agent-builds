"""End-to-end tests for unified AI coding swarms, Cloud Rust patch verification,
multi-repo fleets, unified MCP tools, CLI commands, and Rex multiplexer integration.
"""

import json
import os
from pathlib import Path
import selectors
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from agent_builds import rex, swarm_builds, tui
from agent_builds.sandbox_client import SandboxClient
from agent_builds.swarm_store import SwarmStore

from mock_sandbox_server import MockSandboxServer

ROOT = str(Path(__file__).resolve().parent.parent)
INIT = dict(
    jsonrpc="2.0",
    id=1,
    method="initialize",
    params=dict(
        protocolVersion="2025-11-25",
        capabilities={},
        clientInfo=dict(name="coding-swarm-test", version="1"),
    ),
)
READY = dict(jsonrpc="2.0", method="notifications/initialized")


def _git(cwd, *args):
    subprocess.run(
        ["git", "-C", str(cwd)] + list(args),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _init_rust_repo(path, lib_content="pub fn val() -> i32 { 1 }\n"):
    path.mkdir(parents=True, exist_ok=True)
    (path / ".gitignore").write_text("target/\n", encoding="utf-8")
    (path / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (path / "Cargo.lock").write_text("# lock\nversion = 3\n", encoding="utf-8")
    (path / "src").mkdir(exist_ok=True)
    (path / "src" / "lib.rs").write_text(lib_content, encoding="utf-8")
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "dev@example.com")
    _git(path, "config", "user.name", "Dev")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial")


def _init_python_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    (path / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "dev@example.com")
    _git(path, "config", "user.name", "Dev")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial")


def _make_fake_rex(script_path, log_path):
    script = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open({log!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(dict(args=args, rex_block=os.environ.get("REX_BLOCK"))) + "\\n")
# strip global flags
clean = []
i = 0
while i < len(args):
    a = args[i]
    if a.startswith("--autostart"):
        i += 1
        continue
    if a in ("-S", "--server", "-C", "--client") and i + 1 < len(args):
        i += 2
        continue
    clean.append(a)
    i += 1
if not clean:
    sys.exit(0)
if clean[0] == "version":
    print("rex 1.0.1")
elif clean[0] == "whoami":
    print(json.dumps(dict(session_id="sess-test-1", block_id="blk-self-1", window_id="win-1")))
elif clean[0] == "ls":
    print(json.dumps([dict(session_id="sess-test-1", label="main")]))
elif clean[:2] == ["window", "ls"]:
    print(json.dumps([dict(window_id="win-1", label="Editor")]))
elif clean[:2] == ["window", "new"]:
    print(json.dumps(dict(window_id="win-new-9", block_ids=["blk-win-9"])))
elif clean[0] == "split":
    print(json.dumps(dict(window_id="win-1", block_ids=["blk-split-7"])))
elif clean[0] == "capture":
    print("line-1\\nline-2\\nSwarm completed OK")
else:
    print(json.dumps(dict(ok=True, cmd=clean)))
""".format(log=str(log_path))
    script_path.write_text(script, encoding="utf-8")
    os.chmod(str(script_path), stat.S_IRWXU)


class CodingFleetAndRexTests(unittest.TestCase):
    def setUp(self):
        self._saved_job_id = os.environ.pop("AGENT_BUILDS_JOB_ID", None)
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.rust_repo = self.root / "rust-service"
        self.py_repo = self.root / "py-service"
        self.rust_build_repo = self.root / "rust-lib"
        _init_rust_repo(self.rust_repo, "// COMPILE_ERROR\n")
        _init_python_repo(self.py_repo)
        _init_rust_repo(self.rust_build_repo, "pub fn ok() -> i32 { 7 }\n")
        self.clients = []
        self.server = MockSandboxServer(
            enable_snapshots=False, enable_repo_caches=False
        ).start()
        self.fake_rex_log = self.root / "rex-calls.jsonl"
        self.fake_rex = self.root / "fake-rex"
        _make_fake_rex(self.fake_rex, self.fake_rex_log)
        self.env = dict(
            os.environ,
            AGENT_BUILDS_STATE=str(self.state),
            PYTHONPATH=ROOT,
            STATESET_BASE_URL=self.server.url,
            STATESET_API_KEY="sk-mock-stateset",
            BUILDR_REX_BIN=str(self.fake_rex),
            REX_BLOCK="sess-test-1:blk-self-1",
        )
        self.env.pop("AGENT_BUILDS_JOB_ID", None)

    def tearDown(self):
        for client in self.clients:
            if client.poll() is None:
                client.stdin.close()
                try:
                    client.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    client.kill()
                    client.wait()
            client.stdout.close()
            client.stderr.close()
        self.server.stop()
        if self._saved_job_id is not None:
            os.environ["AGENT_BUILDS_JOB_ID"] = self._saved_job_id
        self.temp.cleanup()

    def _run_cli(self, *args, env=None):
        return subprocess.run(
            [sys.executable, "-m", "agent_builds"] + list(args),
            env=env or self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=25,
        )

    def _spawn_mcp(self, extra_args=(), env=None):
        cmd = [sys.executable, "-m", "agent_builds", "mcp", "serve"] + list(extra_args)
        proc = subprocess.Popen(
            cmd,
            env=env or self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self.clients.append(proc)
        self._request(proc, INIT)
        self._send(proc, READY)
        return proc

    def _send(self, proc, msg):
        proc.stdin.write(json.dumps(msg).encode("utf-8") + b"\n")
        proc.stdin.flush()

    def _recv(self, proc):
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            self.assertTrue(sel.select(10), "MCP response timeout")
        line = proc.stdout.readline()
        self.assertTrue(line, "Unexpected MCP EOF")
        return json.loads(line)

    def _request(self, proc, msg):
        self._send(proc, msg)
        return self._recv(proc)

    def _call(self, proc, name, arguments=None, req_id=2):
        return self._request(
            proc,
            dict(
                jsonrpc="2.0",
                id=req_id,
                method="tools/call",
                params=dict(name=name, arguments=arguments or {}),
            ),
        )

    def test_coding_swarm_presets_dag_validation_and_offline_plan(self):
        presets = swarm_builds.list_coding_presets()
        self.assertEqual(presets["source"], "builtin")
        self.assertEqual(presets["count"], 6)
        ids = {p["id"] for p in presets["presets"]}
        self.assertIn("feature-ship", ids)
        self.assertIn("code-review", ids)

        # Cycle detection
        with self.assertRaises(ValueError):
            swarm_builds.analyze_coding_dag(
                [
                    dict(id="a", role="r", prompt="p", depends_on=["b"]),
                    dict(id="b", role="r", prompt="p", depends_on=["a"]),
                ]
            )

        # Offline coding plan with auto_verify_rust
        plan = swarm_builds.plan_coding_swarm(
            dict(
                cwd=str(self.rust_repo),
                preset="feature-ship",
                task="Fix compile error and add tests",
                provider="claude-code",
                auto_verify_rust=True,
                rust_action="verify",
            )
        )
        self.assertTrue(plan["valid"])
        self.assertEqual(plan["total_workers"], 4)
        self.assertEqual(
            plan["waves"], [["design", "test-spec"], ["implement"], ["verify"]]
        )
        self.assertEqual(plan["cloud_sizing"]["local_cpu_slots_reserved"], 0)
        self.assertTrue(plan["auto_verify_rust"])
        self.assertIsNotNone(plan["rust_verification_plan"])
        self.assertEqual(plan["rust_verification_plan"]["action"], "verify")

        # Coding swarms select the coding provider template (not sandbox-rust!), while
        # closed-loop Rust verification keeps sandbox-rust so coding and build images stay cleanly separated.
        agy_spec = swarm_builds.validate_code_spec(
            dict(
                cwd=str(self.rust_repo),
                task="Fix bug",
                provider="agy",
                auto_verify_rust=True,
            )
        )
        self.assertEqual(agy_spec["template"], "agy")
        self.assertEqual(agy_spec["workspace_size"], "10Gi")
        claude_spec = swarm_builds.validate_code_spec(
            dict(
                cwd=str(self.rust_repo),
                task="Fix bug",
                provider="claude-code",
                auto_verify_rust=True,
            )
        )
        self.assertEqual(claude_spec["template"], "claude-code")
        codex_spec = swarm_builds.validate_code_spec(
            dict(cwd=str(self.rust_repo), task="Fix bug", provider="codex")
        )
        self.assertEqual(codex_spec["template"], "base")
        override_spec = swarm_builds.validate_code_spec(
            dict(
                cwd=str(self.rust_repo), task="Fix bug", provider="agy", template="rust"
            )
        )
        self.assertEqual(override_spec["template"], "rust")

    def test_coding_swarm_closed_loop_rust_patch_verification_never_mutates_local(self):
        client = SandboxClient(base_url=self.server.url, api_key="sk-mock-stateset")
        store = SwarmStore(self.state)
        try:
            # Local rust_repo has // COMPILE_ERROR!
            # Coding swarm generates a clean patch replacing // COMPILE_ERROR with valid Rust,
            # then auto_verify_rust spins up isolated sandbox-rust pods, applies the patch in cloud,
            # and passes cargo verify while local checkout remains 100% untouched!
            code_id = swarm_builds.create_code_swarm(
                store,
                dict(
                    cwd=str(self.rust_repo),
                    preset="feature-ship",
                    task="Fix compile error in src/lib.rs",
                    provider="claude-code",
                    inference=dict(
                        anthropic=dict(secret_name="ANTHROPIC_PROD"),
                        max_output_tokens_per_hour=500000,
                    ),
                    budget_usd=4.0,
                    auto_verify_rust=True,
                    rust_action="verify",
                    rust_cache_mode="none",
                ),
            )
            swarm_builds.control(
                code_id, client=client, poll_interval=0.02, state_root=self.state
            )
            result = store.get_swarm(code_id)
            self.assertEqual(result["state"], "succeeded", result)
            self.assertEqual(result["mode"], "code")
            self.assertEqual(len(result["patches"]), 1)
            managed_rec = self.server.state.managed_swarms[result["managed_swarm_id"]]
            self.assertEqual(
                managed_rec["request"]["inference"],
                dict(
                    anthropic=dict(secret_name="ANTHROPIC_PROD"),
                    max_output_tokens_per_hour=500000,
                ),
            )

            # Verify linked Cloud Rust Build Swarm succeeded with patch verification
            verify_id = result["accounting"]["rust_verify_swarm_id"]
            self.assertTrue(verify_id)
            rv = result["accounting"]["rust_verification"]
            self.assertEqual(rv["state"], "succeeded")
            self.assertEqual(rv["patches_verified"], 1)

            verify_row = store.get_swarm(verify_id)
            self.assertEqual(verify_row["state"], "succeeded")
            self.assertEqual(verify_row["parent_swarm_id"], code_id)
            self.assertEqual(verify_row["local_reservations"]["cpu_slots"], 0)
            self.assertTrue(verify_row["accounting"]["patch_verification"]["verified"])

            # Local checkout MUST remain completely unmodified!
            self.assertEqual(
                (self.rust_repo / "src" / "lib.rs").read_text(encoding="utf-8"),
                "// COMPILE_ERROR\n",
            )

            # Read-only git apply --check confirms patch applies cleanly without mutating checkout!
            checked = swarm_builds.inspect_swarm_patches(store, code_id, check=True)
            self.assertEqual(checked["check_summary"]["clean"], 1)
            self.assertEqual(checked["check_summary"]["conflicts"], 0)
            self.assertTrue(checked["patches"][0]["clean_apply"])
            self.assertEqual(
                (self.rust_repo / "src" / "lib.rs").read_text(encoding="utf-8"),
                "// COMPILE_ERROR\n",
            )

            # Standalone verify swarm from coding swarm handle also succeeds
            standalone_id = swarm_builds.create_verify_swarm(
                store,
                dict(swarm_id=code_id, action="test", cache_mode="none"),
            )
            swarm_builds.control(
                standalone_id, client=client, poll_interval=0.02, state_root=self.state
            )
            self.assertEqual(store.get_swarm(standalone_id)["state"], "succeeded")
        finally:
            store.close()

    def test_coding_swarm_auto_verify_fails_when_patch_still_breaks_rust(self):
        # Return a patch that leaves COMPILE_ERROR in place -> Rust verification catches it!
        self.server.state.managed_patch_factory = lambda body, st: [
            dict(
                worker_id="coder-1",
                files=["src/lib.rs"],
                patch=(
                    "diff --git a/src/lib.rs b/src/lib.rs\n"
                    "--- a/src/lib.rs\n"
                    "+++ b/src/lib.rs\n"
                    "@@ -1 +1,2 @@\n"
                    " // COMPILE_ERROR\n"
                    "+// still broken\n"
                ),
            )
        ]
        client = SandboxClient(base_url=self.server.url, api_key="sk-mock-stateset")
        store = SwarmStore(self.state)
        try:
            code_id = swarm_builds.create_code_swarm(
                store,
                dict(
                    cwd=str(self.rust_repo),
                    task="Try fixing compile error",
                    auto_verify_rust=True,
                    rust_action="check",
                    rust_cache_mode="none",
                ),
            )
            swarm_builds.control(
                code_id, client=client, poll_interval=0.02, state_root=self.state
            )
            res = store.get_swarm(code_id)
            self.assertEqual(res["state"], "failed")
            self.assertIn("Cloud Rust patch verification", res["reason"])
            self.assertEqual(res["accounting"]["rust_verification"]["state"], "failed")
        finally:
            store.close()

    def test_wave_gate_approval_live_steering_and_pr_creation(self):
        client = SandboxClient(base_url=self.server.url, api_key="sk-mock-stateset")
        store = SwarmStore(self.state)
        try:
            code_id = swarm_builds.create_code_swarm(
                store,
                dict(
                    cwd=str(self.py_repo),
                    task="Refactor greeting helper",
                    require_wave_approval=True,
                ),
            )
            t = threading.Thread(
                target=swarm_builds.control,
                kwargs=dict(
                    swarm_id=code_id,
                    client=client,
                    poll_interval=0.02,
                    state_root=self.state,
                ),
                daemon=True,
            )
            t.start()

            # Wait until paused at wave gate
            deadline = time.monotonic() + 5.0
            paused = False
            while time.monotonic() < deadline:
                cur = store.get_swarm(code_id)
                if (cur.get("accounting") or {}).get("awaiting_approval"):
                    paused = True
                    break
                time.sleep(0.03)
            self.assertTrue(paused, "Expected swarm to pause at wave approval gate")

            # Live steer + approve
            steered = swarm_builds.steer_swarm(
                store, code_id, "Keep function signature unchanged", client=client
            )
            self.assertTrue(steered["steered"])
            approved = swarm_builds.approve_swarm_wave(
                store, code_id, steering_prompt="Proceed cleanly", client=client
            )
            self.assertTrue(approved["approved"])

            t.join(timeout=5.0)
            final = store.get_swarm(code_id)
            self.assertEqual(final["state"], "succeeded")
            self.assertEqual(len(final["accounting"]["steering_history"]), 1)
            self.assertEqual(len(final["accounting"]["approved_waves"]), 1)

            # Explicit PR creation
            pr = swarm_builds.create_swarm_pr(
                store, code_id, options=dict(repo="stateset/py-service"), client=client
            )
            self.assertEqual(pr["pull_request"]["number"], 42)
            self.assertTrue(pr["pull_request"]["draft"])
        finally:
            store.close()

    def test_multi_repo_fleet_fans_out_coding_and_rust_builds_with_zero_local_slots(
        self,
    ):
        # Provide a real patch for py_repo (app.py) and rust_repo (src/lib.rs)
        def _patch_for_base(body, st):
            base_sb = st.sandboxes.get(body.get("base_sandbox_id") or "")
            if base_sb and (Path(base_sb["workspace"]) / "app.py").is_file():
                return [
                    dict(
                        worker_id="coder-1",
                        files=["app.py"],
                        patch=(
                            "diff --git a/app.py b/app.py\n"
                            "--- a/app.py\n"
                            "+++ b/app.py\n"
                            "@@ -1,2 +1,2 @@\n"
                            " def greet():\n"
                            "-    return 'hi'\n"
                            "+    return 'hello'\n"
                        ),
                    )
                ]
            return [
                dict(
                    worker_id="coder-1",
                    files=["src/lib.rs"],
                    patch=(
                        "diff --git a/src/lib.rs b/src/lib.rs\n"
                        "--- a/src/lib.rs\n"
                        "+++ b/src/lib.rs\n"
                        "@@ -1 +1 @@\n"
                        "-// COMPILE_ERROR\n"
                        "+pub fn val() -> i32 { 99 }\n"
                    ),
                )
            ]

        self.server.state.managed_patch_factory = _patch_for_base
        client = SandboxClient(base_url=self.server.url, api_key="sk-mock-stateset")
        store = SwarmStore(self.state)
        try:
            # Budget cap check fails fast before creating state
            with self.assertRaises(ValueError):
                swarm_builds.validate_fleet_spec(
                    dict(
                        repos=[
                            dict(
                                cwd=str(self.rust_repo),
                                kind="code+rust",
                                task="Fix",
                                budget_usd=4.0,
                            ),
                            dict(
                                cwd=str(self.py_repo),
                                kind="code",
                                task="Fix",
                                budget_usd=4.0,
                            ),
                        ],
                        fleet_budget_usd=5.0,
                    )
                )

            fleet_id = swarm_builds.create_fleet_swarm(
                store,
                dict(
                    name="stateset-multi-repo-sprint",
                    max_parallel_repos=3,
                    fleet_budget_usd=10.0,
                    rust_cache_mode="none",
                    repos=[
                        dict(
                            id="rust-svc",
                            cwd=str(self.rust_repo),
                            kind="code+rust",
                            task="Fix compile error",
                            budget_usd=3.0,
                            rust_action="check",
                        ),
                        dict(
                            id="py-svc",
                            cwd=str(self.py_repo),
                            kind="code",
                            task="Improve greeting",
                            budget_usd=2.0,
                        ),
                        dict(
                            id="rust-lib",
                            cwd=str(self.rust_build_repo),
                            kind="build",
                            action="test",
                            cache_mode="none",
                        ),
                    ],
                ),
            )
            swarm_builds.control(
                fleet_id, client=client, poll_interval=0.02, state_root=self.state
            )
            fleet = store.get_swarm(fleet_id)
            self.assertEqual(fleet["state"], "succeeded", fleet)
            self.assertEqual(fleet["mode"], "fleet")
            self.assertEqual(fleet["local_reservations"]["cpu_slots"], 0)
            summary = fleet["accounting"]["fleet_summary"]
            self.assertEqual(summary["total_repos"], 3)
            self.assertEqual(summary["succeeded"], 3)
            self.assertEqual(summary["total_patches"], 2)

            # Verify child swarms exist and patches check cleanly against each repo!
            children = fleet["accounting"]["children"]
            self.assertEqual(children["rust-svc"]["rust_verify_state"], "succeeded")
            self.assertEqual(children["py-svc"]["state"], "succeeded")
            self.assertEqual(children["rust-lib"]["state"], "succeeded")

            checked = swarm_builds.inspect_swarm_patches(store, fleet_id, check=True)
            self.assertEqual(checked["check_summary"]["clean"], 2)
            self.assertEqual(checked["check_summary"]["conflicts"], 0)
            lines = "\n".join(swarm_builds.format_swarm_lines(fleet))
            self.assertIn("Fleet: 3 repo(s)", lines)
        finally:
            store.close()

    def test_rex_adapter_cli_and_tui_view_resolution(self):
        # TUI initial view aliases
        self.assertEqual(tui.resolve_initial_view("swarms"), 16)
        self.assertEqual(tui.resolve_initial_view("16"), 16)
        self.assertEqual(tui.resolve_initial_view("jobs"), 0)
        with self.assertRaises(ValueError):
            tui.resolve_initial_view("bogus")

        # Rex status & open dashboard & watch swarm via mock rex executable
        old_bin = os.environ.get("BUILDR_REX_BIN")
        old_blk = os.environ.get("REX_BLOCK")
        os.environ["BUILDR_REX_BIN"] = str(self.fake_rex)
        os.environ["REX_BLOCK"] = "sess-test-1:blk-self-1"
        try:
            st = rex.rex_status()
            self.assertTrue(st["rex_installed"])
            self.assertTrue(st["in_rex"])
            self.assertTrue(st["connected"])
            self.assertEqual(st["version"], "rex 1.0.1")
            self.assertEqual(st["whoami"]["session_id"], "sess-test-1")
            self.assertEqual(len(st["sessions"]), 1)

            dash = rex.open_dashboard(cwd=str(self.rust_repo), split="right", ratio=35)
            self.assertTrue(dash["launched"])
            self.assertEqual(dash["placement"], "split:right")
            self.assertEqual(dash["block_id"], "blk-split-7")
            self.assertIn("--view", dash["command"])
            self.assertIn("swarms", dash["command"])

            watched = rex.watch_swarm_in_rex("abcdef012345", split=None)
            self.assertTrue(watched["launched"])
            self.assertEqual(watched["placement"], "window")
            self.assertEqual(watched["block_id"], "blk-win-9")
            self.assertEqual(
                watched["command"][-3:], ["swarm", "watch", "abcdef012345"]
            )

            cap = rex.capture_block("blk-split-7", lines=20)
            self.assertTrue(cap["untrusted_output"])
            self.assertIn("Swarm completed OK", cap["lines"])

            # Verify no secret env flags were ever passed to rex
            logged_calls = [
                json.loads(line)
                for line in self.fake_rex_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            for entry in logged_calls:
                self.assertNotIn("--env", entry["args"])
                self.assertNotIn("STATESET_API_KEY", " ".join(entry["args"]))

            lua = rex.generate_init_lua("/usr/local/bin/buildr")
            self.assertIn('name = "buildr_swarms_dashboard"', lua)
            self.assertIn('name = "buildr_rust_verify"', lua)
            self.assertIn('name = "buildr_code_fanout"', lua)
            self.assertIn('name = "buildr_swarm_verify_patches"', lua)
            self.assertIn('name = "buildr_swarm_watch"', lua)
            self.assertIn('name = "buildr_swarm_report"', lua)
            self.assertIn('execution_mode = "string?"', lua)
            self.assertIn('inference = "string?"', lua)
        finally:
            if old_bin is None:
                os.environ.pop("BUILDR_REX_BIN", None)
            else:
                os.environ["BUILDR_REX_BIN"] = old_bin
            if old_blk is None:
                os.environ.pop("REX_BLOCK", None)
            else:
                os.environ["REX_BLOCK"] = old_blk

    def test_unified_mcp_coding_verify_fleet_and_rex_tools(self):
        proc = self._spawn_mcp(["--profile", "swarm", "--allow-root", str(self.root)])

        # 1. Presets, doctor, and Rex status (read-only)
        presets = self._call(proc, "buildr_swarm_presets", {}, req_id=2)["result"]
        self.assertFalse(presets["isError"])
        self.assertEqual(presets["structuredContent"]["count"], 6)

        doc = self._call(
            proc, "buildr_swarm_doctor", dict(cwd=str(self.rust_repo)), req_id=3
        )["result"]
        self.assertFalse(doc["isError"])
        self.assertTrue(doc["structuredContent"]["rex"]["in_rex"])

        rex_st = self._call(proc, "buildr_swarm_rex_status", {}, req_id=4)["result"]
        self.assertFalse(rex_st["isError"])
        self.assertTrue(rex_st["structuredContent"]["connected"])

        # 2. Offline coding plan
        plan = self._call(
            proc,
            "buildr_swarm_code_plan",
            dict(
                cwd=str(self.rust_repo),
                preset="feature-ship",
                task="Fix compile error",
                auto_verify_rust=True,
            ),
            req_id=5,
        )["result"]
        self.assertFalse(plan["isError"])
        self.assertEqual(plan["structuredContent"]["total_workers"], 4)

        # 3. Submit coding swarm with auto_verify_rust=True + durable request_key replay
        code_args = dict(
            request_key="mcp-code-rust-001",
            cwd=str(self.rust_repo),
            task="Fix compile error in src/lib.rs",
            provider="claude-code",
            budget_usd=3.0,
            auto_verify_rust=True,
            rust_action="check",
            rust_cache_mode="none",
        )
        sub = self._call(proc, "buildr_swarm_code", code_args, req_id=6)["result"]
        self.assertFalse(sub["isError"], sub)
        code_id = sub["structuredContent"]["result"]["swarm_id"]
        self.assertEqual(sub["structuredContent"]["result"]["mode"], "code")

        # Idempotent replay returns identical swarm_id
        sub_replay = self._call(proc, "buildr_swarm_code", code_args, req_id=7)[
            "result"
        ]
        self.assertEqual(sub_replay["structuredContent"]["result"]["swarm_id"], code_id)

        deadline = time.monotonic() + 15.0
        waited = None
        while time.monotonic() < deadline:
            waited = self._call(
                proc,
                "buildr_swarm_wait",
                dict(swarm_ids=[code_id], timeout=2),
                req_id=8,
            )["result"]["structuredContent"]
            if waited["complete"]:
                break
        self.assertTrue(waited["complete"])
        self.assertEqual(waited["exit_code"], 0)

        # 4. Inspect patches with read-only git apply --check + diff preview via MCP
        patches = self._call(
            proc,
            "buildr_swarm_patches",
            dict(swarm_id=code_id, check=True, include_diff=True, max_lines=50),
            req_id=9,
        )["result"]
        self.assertFalse(patches["isError"])
        self.assertEqual(patches["structuredContent"]["check_summary"]["clean"], 1)
        self.assertTrue(patches["structuredContent"]["untrusted_output"])
        self.assertIn("diff --git", patches["structuredContent"]["patches"][0]["diff"])

        # 4b. Generate read-only Markdown + JSON executive report via MCP
        rep = self._call(
            proc,
            "buildr_swarm_report",
            dict(swarm_id=code_id, check_patches=True),
            req_id=91,
        )["result"]
        self.assertFalse(rep["isError"], rep)
        self.assertEqual(rep["structuredContent"]["state"], "succeeded")
        self.assertIn("0 CPU slots / 0 GiB RAM", rep["structuredContent"]["markdown"])
        self.assertIn("CLEAN", rep["structuredContent"]["markdown"])

        # 5. Standalone Cloud Rust verify via MCP
        ver_sub = self._call(
            proc,
            "buildr_swarm_verify",
            dict(
                request_key="mcp-verify-rust-002",
                swarm_id=code_id,
                action="test",
                cache_mode="none",
            ),
            req_id=10,
        )["result"]
        self.assertFalse(ver_sub["isError"], ver_sub)
        ver_id = ver_sub["structuredContent"]["result"]["swarm_id"]
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            vw = self._call(
                proc,
                "buildr_swarm_wait",
                dict(swarm_ids=[ver_id], timeout=2),
                req_id=11,
            )["result"]["structuredContent"]
            if vw["complete"]:
                break
        self.assertEqual(vw["exit_code"], 0)

        # 6. Explicit Rex open via MCP
        rex_open = self._call(
            proc,
            "buildr_swarm_rex_open",
            dict(mode="watch", swarm_id=code_id, split="right", ratio=40),
            req_id=12,
        )["result"]
        self.assertFalse(rex_open["isError"], rex_open)
        self.assertEqual(rex_open["structuredContent"]["block_id"], "blk-split-7")

        # 7. Explicit PR creation via MCP (draft by default)
        pr_res = self._call(
            proc,
            "buildr_swarm_pr",
            dict(swarm_id=code_id, title="Fix compile error via swarm"),
            req_id=13,
        )["result"]
        self.assertFalse(pr_res["isError"], pr_res)
        pr_info = pr_res["structuredContent"]["pull_request"]
        self.assertIn("github.com", pr_info.get("url") or pr_info.get("pr_url") or "")

        # 8. Direct execution mode + zero-key-in-pod inference gateway offline plan via MCP
        dplan = self._call(
            proc,
            "buildr_swarm_code_plan",
            dict(
                cwd=str(self.rust_repo),
                task="Fix compile error",
                execution_mode="direct",
                inference=dict(
                    anthropic=dict(secret_name="ANTHROPIC_PROD"),
                    max_output_tokens_per_hour=500000,
                ),
                auto_verify_rust=True,
            ),
            req_id=14,
        )["result"]
        self.assertFalse(dplan["isError"], dplan)
        self.assertEqual(dplan["structuredContent"]["execution_mode"], "direct")
        self.assertEqual(
            dplan["structuredContent"]["inference"],
            dict(
                anthropic=dict(secret_name="ANTHROPIC_PROD"),
                max_output_tokens_per_hour=500000,
            ),
        )

    def test_cli_coding_fleet_verify_rex_and_mcp_config(self):
        # presets
        p_res = self._run_cli("swarm", "presets", "--json")
        self.assertEqual(p_res.returncode, 0, p_res.stderr)
        self.assertEqual(json.loads(p_res.stdout)["count"], 6)

        # code --plan
        cp_res = self._run_cli(
            "swarm",
            "code",
            "--cwd",
            str(self.rust_repo),
            "--preset",
            "feature-ship",
            "--task",
            "Fix compile error",
            "--auto-verify-rust",
            "--plan",
            "--json",
        )
        self.assertEqual(cp_res.returncode, 0, cp_res.stderr)
        self.assertEqual(json.loads(cp_res.stdout)["total_workers"], 4)

        # code --auto-verify-rust --rex (detaches and opens Rex watcher pane!)
        run_code = self._run_cli(
            "swarm",
            "code",
            "--cwd",
            str(self.rust_repo),
            "--task",
            "Fix compile error",
            "--auto-verify-rust",
            "--rust-action",
            "check",
            "--rust-cache-mode",
            "none",
            "--rex",
        )
        self.assertEqual(run_code.returncode, 0, run_code.stderr)
        submitted = json.loads(run_code.stdout)
        code_id = submitted["swarm_id"]
        self.assertEqual(submitted["rex"]["block_id"], "blk-split-7")

        # watch until done
        watch_res = self._run_cli(
            "swarm", "watch", code_id, "--interval", "0.2", "--json"
        )
        self.assertEqual(watch_res.returncode, 0, watch_res.stderr)
        watched = json.loads(watch_res.stdout)
        self.assertEqual(watched["state"], "succeeded")

        # patches --check --diff + report --check-patches --output
        patch_res = self._run_cli(
            "swarm", "patches", code_id, "--check", "--diff", "--json"
        )
        self.assertEqual(patch_res.returncode, 0, patch_res.stderr)
        patch_data = json.loads(patch_res.stdout)
        self.assertEqual(patch_data["check_summary"]["clean"], 1)
        self.assertTrue(patch_data["untrusted_output"])
        self.assertIn("diff --git", patch_data["patches"][0]["diff"])

        report_out = self.root / "swarm-report.md"
        rep_res = self._run_cli(
            "swarm",
            "report",
            code_id,
            "--check-patches",
            "--output",
            str(report_out),
        )
        self.assertEqual(rep_res.returncode, 0, rep_res.stderr)
        self.assertTrue(report_out.is_file())
        md_text = report_out.read_text(encoding="utf-8")
        self.assertIn("# Cloud Swarm Report:", md_text)
        self.assertIn("0 CPU slots / 0 GiB RAM", md_text)
        self.assertIn("CLEAN", md_text)

        # fleet --dry-run
        fleet_dry = self._run_cli(
            "swarm",
            "fleet",
            "--repo",
            str(self.rust_repo),
            "--repo",
            str(self.py_repo),
            "--task",
            "Tighten errors",
            "--dry-run",
            "--json",
        )
        self.assertEqual(fleet_dry.returncode, 0, fleet_dry.stderr)
        dry_data = json.loads(fleet_dry.stdout)
        self.assertEqual([r["kind"] for r in dry_data["repos"]], ["code+rust", "code"])

        # rex status, dashboard, init-lua
        rs = self._run_cli("swarm", "rex", "status", "--json")
        self.assertEqual(rs.returncode, 0, rs.stderr)
        self.assertTrue(json.loads(rs.stdout)["connected"])

        rd = self._run_cli(
            "swarm", "rex", "dashboard", "--cwd", str(self.rust_repo), "--json"
        )
        self.assertEqual(rd.returncode, 0, rd.stderr)
        self.assertEqual(json.loads(rd.stdout)["block_id"], "blk-win-9")

        rl = self._run_cli("swarm", "rex", "init-lua")
        self.assertEqual(rl.returncode, 0, rl.stderr)
        self.assertIn("buildr_swarms_dashboard", rl.stdout)

        # buildr mcp config
        cfg_json = self._run_cli(
            "mcp", "config", "--client", "json", "--include-sandbox-mcp"
        )
        self.assertEqual(cfg_json.returncode, 0, cfg_json.stderr)
        parsed = json.loads(cfg_json.stdout)
        self.assertIn("buildr-rust-swarm", parsed["mcpServers"])
        self.assertIn("stateset-sandbox", parsed["mcpServers"])

        cfg_codex = self._run_cli("mcp", "config", "--client", "codex")
        self.assertEqual(cfg_codex.returncode, 0, cfg_codex.stderr)
        self.assertIn("[mcp_servers.buildr-rust-swarm]", cfg_codex.stdout)

        # Unified `buildr swarm fanout` CLI (single-repo subtasks + multi-repo fleet)
        fan_plan = self._run_cli(
            "swarm",
            "fanout",
            "--cwd",
            str(self.rust_repo),
            "--subtask",
            "Fix src/lib.rs compile error",
            "--subtask",
            "Add unit test",
            "--rust-verify-strategy",
            "per_worker",
            "--plan",
            "--json",
        )
        self.assertEqual(fan_plan.returncode, 0, fan_plan.stderr)
        fp = json.loads(fan_plan.stdout)
        self.assertEqual(fp["total_workers"], 2)
        self.assertTrue(fp["auto_verify_rust"])

        fan_fleet = self._run_cli(
            "swarm",
            "fanout",
            "--repo",
            str(self.rust_repo),
            "--repo",
            str(self.py_repo),
            "--task",
            "Polish both repos",
            "--plan",
            "--json",
        )
        self.assertEqual(fan_fleet.returncode, 0, fan_fleet.stderr)
        ff = json.loads(fan_fleet.stdout)
        self.assertEqual(len(ff["repos"]), 2)

    def test_parallel_subtasks_with_per_worker_rust_verification_fanout(self):
        # Two coding workers each produce their own patch; task-1 fixes COMPILE_ERROR,
        # task-2 leaves COMPILE_ERROR -> per_worker Rust verification fans out TWO
        # parallel sandbox-rust build swarms and reports exact per-worker pass/fail!
        self.server.state.managed_patch_factory = lambda body, st: [
            dict(
                worker_id="task-1",
                files=["src/lib.rs"],
                patch=(
                    "diff --git a/src/lib.rs b/src/lib.rs\n"
                    "--- a/src/lib.rs\n"
                    "+++ b/src/lib.rs\n"
                    "@@ -1 +1 @@\n"
                    "-// COMPILE_ERROR\n"
                    "+pub fn fixed_one() -> i32 { 1 }\n"
                ),
            ),
            dict(
                worker_id="task-2",
                files=["src/lib.rs"],
                patch=(
                    "diff --git a/src/lib.rs b/src/lib.rs\n"
                    "--- a/src/lib.rs\n"
                    "+++ b/src/lib.rs\n"
                    "@@ -1 +1,2 @@\n"
                    " // COMPILE_ERROR\n"
                    "+// broken candidate\n"
                ),
            ),
        ]
        client = SandboxClient(base_url=self.server.url, api_key="sk-mock-stateset")
        store = SwarmStore(self.state)
        try:
            code_id = swarm_builds.create_code_swarm(
                store,
                dict(
                    cwd=str(self.rust_repo),
                    subtasks=["Candidate fix A", "Candidate fix B"],
                    auto_verify_rust=True,
                    rust_action="check",
                    rust_cache_mode="none",
                    rust_verify_strategy="per_worker",
                    require_rust_verification=True,
                ),
            )
            swarm_builds.control(
                code_id, client=client, poll_interval=0.02, state_root=self.state
            )
            res = store.get_swarm(code_id)
            self.assertEqual(res["state"], "failed")
            rv = res["accounting"]["rust_verification"]
            self.assertEqual(rv["strategy"], "per_worker")
            self.assertEqual(rv["patches_total"], 2)
            self.assertEqual(rv["patches_verified"], 1)
            self.assertTrue(rv["per_worker"]["task-1"]["verified"])
            self.assertFalse(rv["per_worker"]["task-2"]["verified"])
            self.assertEqual(len(rv["swarm_ids"]), 2)
            # Local repo still completely untouched!
            self.assertEqual(
                (self.rust_repo / "src" / "lib.rs").read_text(encoding="utf-8"),
                "// COMPILE_ERROR\n",
            )
        finally:
            store.close()

    def test_direct_execution_mode_multi_wave_verify_retry_and_rust_patch_verification(
        self,
    ):
        # Create a deterministic fake `agy` CLI script that:
        # - On worker `fixer` attempt 1: writes a partial fix (missing sentinel), failing verify_command
        # - On worker `fixer` attempt 2 (--continue): finishes fixing src/lib.rs cleanly
        # - On wave-1 worker `reviewer`: verifies upstream context was staged into prompt.md
        fake_bin = self.root / "direct-bin"
        fake_bin.mkdir(exist_ok=True)
        fake_agy = fake_bin / "agy"
        fake_agy.write_text(
            "#!/usr/bin/env python3\n"
            "import os, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "wid = os.environ.get('STATESET_WORKER_ID', '')\n"
            "continued = '--continue' in args\n"
            "print_args = [a[len('--print='):] for a in args if a.startswith('--print=')]\n"
            "assert print_args, f'expected --print= flag, got {args}'\n"
            "prompt = print_args[-1]\n"
            "if wid == 'fixer':\n"
            "    if not continued:\n"
            "        pathlib.Path('src/lib.rs').write_text('pub fn fixed() -> i32 { 1 }\\n', encoding='utf-8')\n"
            '        print(\'{"type":"result","result":"Attempt 1 wrote partial fix"}\')\n'
            "    else:\n"
            "        pathlib.Path('src/lib.rs').write_text('pub fn fixed() -> i32 { 42 }\\n', encoding='utf-8')\n"
            '        print(\'{"type":"result","result":"Attempt 2 fixed value to 42"}\')\n'
            "elif wid == 'reviewer':\n"
            "    assert 'Upstream Worker Context' in prompt, prompt\n"
            "    assert 'Attempt 2 fixed value to 42' in prompt, prompt\n"
            '    print(\'{"type":"result","result":"Reviewed fixer patch OK"}\')\n',
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)

        client = SandboxClient(base_url=self.server.url, api_key="sk-mock-stateset")
        store = SwarmStore(self.state)
        try:
            code_id = swarm_builds.create_code_swarm(
                store,
                dict(
                    cwd=str(self.rust_repo),
                    execution_mode="direct",
                    provider="agy",
                    inference=dict(
                        anthropic=dict(secret_name="ANTHROPIC_PROD"),
                        max_output_tokens_per_hour=250000,
                    ),
                    env=dict(
                        PATH=str(fake_bin) + os.pathsep + os.environ.get("PATH", "")
                    ),
                    workers=[
                        dict(
                            id="fixer",
                            role="implementer",
                            prompt="Fix src/lib.rs so fixed() returns 42",
                            verify_command="grep -q '42' src/lib.rs",
                            max_fix_attempts=2,
                        ),
                        dict(
                            id="reviewer",
                            role="reviewer",
                            depends_on=["fixer"],
                            prompt="Confirm the fixer summary",
                        ),
                    ],
                    auto_verify_rust=True,
                    rust_action="check",
                    rust_cache_mode="none",
                ),
            )
            swarm_builds.control(
                code_id, client=client, poll_interval=0.02, state_root=self.state
            )
            res = store.get_swarm(code_id)
            self.assertEqual(res["state"], "succeeded", res)
            self.assertEqual(res["accounting"]["execution_mode"], "direct")
            self.assertEqual(res["managed_swarm_id"], "")
            self.assertEqual(res["local_reservations"]["cpu_slots"], 0)
            self.assertEqual(res["local_reservations"]["memory_gb"], 0)

            workers_by_id = {w["worker_id"]: w for w in res["workers"]}
            self.assertEqual(workers_by_id["fixer"]["state"], "succeeded")
            fixer_sb = self.server.state.sandboxes[workers_by_id["fixer"]["sandbox_id"]]
            self.assertEqual(
                fixer_sb["inference"],
                dict(
                    anthropic=dict(secret_name="ANTHROPIC_PROD"),
                    max_output_tokens_per_hour=250000,
                ),
            )
            self.assertEqual(workers_by_id["fixer"]["diagnostics"]["attempts"], 2)
            self.assertTrue(workers_by_id["fixer"]["diagnostics"]["verified"])
            self.assertEqual(workers_by_id["reviewer"]["state"], "succeeded")

            # Real git diff patch collected (excluding .stateset/) and verified in sandbox-rust!
            self.assertEqual(len(res["patches"]), 1)
            patch = res["patches"][0]
            self.assertEqual(patch["worker_id"], "fixer")
            self.assertEqual(patch["files"], ["src/lib.rs"])
            patch_text = Path(patch["local_path"]).read_text(encoding="utf-8")
            self.assertIn("pub fn fixed() -> i32 { 42 }", patch_text)
            self.assertNotIn(".stateset", patch_text)

            rv = res["accounting"]["rust_verification"]
            self.assertEqual(rv["state"], "succeeded")
            self.assertEqual(rv["patches_verified"], 1)

            # Read-only git apply --check is CLEAN and local checkout is untouched!
            checked = swarm_builds.inspect_swarm_patches(store, code_id, check=True)
            self.assertEqual(checked["check_summary"]["clean"], 1)
            self.assertEqual(
                (self.rust_repo / "src" / "lib.rs").read_text(encoding="utf-8"),
                "// COMPILE_ERROR\n",
            )

            # All direct sandboxes cleaned up with zero leaks
            active_sbs = [
                sb for sb in self.server.state.sandboxes.values() if not sb["stopped"]
            ]
            self.assertEqual(active_sbs, [])

            # create_swarm_pr on a direct swarm gives clear guidance instead of crashing
            with self.assertRaises(ValueError) as ctx:
                swarm_builds.create_swarm_pr(store, code_id, client=client)
            self.assertIn("direct sandbox execution", str(ctx.exception))

            # format_swarm_lines surfaces execution_mode=direct and inference providers (never secrets)
            rendered = "\n".join(swarm_builds.format_swarm_lines(res))
            self.assertIn("mode=direct", rendered)
            self.assertIn("inference=anthropic", rendered)
            self.assertNotIn("ANTHROPIC_PROD", rendered)

            # Inference validation rejects bad secret names and forwards valid shorthand/dicts
            self.assertEqual(
                swarm_builds.validate_inference_config("both"),
                dict(anthropic={}, openai={}),
            )
            with self.assertRaises(ValueError):
                swarm_builds.validate_inference_config(
                    dict(anthropic=dict(secret_name="bad secret!"))
                )

            # CLI --direct + --inference flags work cleanly with --plan
            cli_plan = self._run_cli(
                "swarm",
                "fanout",
                "--cwd",
                str(self.rust_repo),
                "--task",
                "Fix compile error",
                "--direct",
                "--inference",
                "anthropic",
                "--inference-secret",
                "ANTHROPIC_PROD",
                "--max-output-tokens-per-hour",
                "500000",
                "--plan",
                "--json",
            )
            self.assertEqual(cli_plan.returncode, 0, cli_plan.stderr)
            parsed_cli_plan = json.loads(cli_plan.stdout)
            self.assertEqual(parsed_cli_plan["execution_mode"], "direct")
            self.assertEqual(
                parsed_cli_plan["inference"],
                dict(
                    anthropic=dict(secret_name="ANTHROPIC_PROD"),
                    max_output_tokens_per_hour=500000,
                ),
            )
            # Direct mode sync & CSI fork accounting
            self.assertIn(res["accounting"]["sync_mode"], ("snapshot_fork", "archive"))
            self.assertGreater(res["accounting"]["sync_bytes"], 0)
        finally:
            store.close()

    def test_managed_worker_logs_timestamps_sync_accounting_and_markdown_escaping(self):
        """Managed swarm persists controller `output`/`error` logs, ISO timestamps, sync stats, and safe GFM reports."""
        client = SandboxClient(base_url=self.server.url, api_key="sk-mock-stateset")
        store = SwarmStore(self.state)
        try:
            # 1) Succeeding managed run: output persisted, timestamps parsed, sync & CSI fork recorded
            ok_id = swarm_builds.create_code_swarm(
                store,
                dict(
                    cwd=str(self.rust_repo),
                    task="Fix compile error",
                    provider="agy",
                    auto_verify_rust=False,
                ),
            )
            swarm_builds.control(
                ok_id, client=client, poll_interval=0.02, state_root=self.state
            )
            ok_row = store.get_swarm(ok_id)
            self.assertEqual(ok_row["state"], "succeeded", ok_row)
            self.assertEqual(ok_row["accounting"]["sync_mode"], "archive")
            self.assertGreater(ok_row["accounting"]["sync_bytes"], 0)
            self.assertTrue(ok_row["accounting"]["forked"])
            self.assertTrue(
                str(ok_row["accounting"].get("base_snapshot_id") or "").startswith(
                    "workspace-snapshot-"
                )
            )
            w_ok = ok_row["workers"][0]
            self.assertEqual(w_ok["exit_code"], 0)
            self.assertAlmostEqual(w_ok["elapsed_seconds"], 12.5, places=1)
            self.assertEqual(
                w_ok["diagnostics"]["summary"], "Verified fix: cargo test passed"
            )
            self.assertEqual(w_ok["diagnostics"]["cost_usd"], 0.05)

            ok_logs = swarm_builds.read_worker_logs(store, ok_id, w_ok["worker_id"])
            self.assertTrue(ok_logs["available"])
            self.assertTrue(
                any("Verified fix: cargo test passed" in ln for ln in ok_logs["lines"])
            )

            # 2) Failed managed run where controller returns output="" and multiline/pipe error
            self.server.state.managed_fail_reason = (
                "warning: auth missing | fallback\n"
                "Authentication required.\n"
                "Please visit https://example.test/auth"
            )
            try:
                fail_id = swarm_builds.create_code_swarm(
                    store,
                    dict(
                        cwd=str(self.rust_repo),
                        task="Trigger multiline auth error",
                        provider="agy",
                        auto_verify_rust=False,
                    ),
                )
                swarm_builds.control(
                    fail_id, client=client, poll_interval=0.02, state_root=self.state
                )
            finally:
                self.server.state.managed_fail_reason = None

            fail_row = store.get_swarm(fail_id)
            self.assertEqual(fail_row["state"], "failed")
            w_fail = fail_row["workers"][0]
            self.assertEqual(w_fail["exit_code"], 1)
            self.assertAlmostEqual(w_fail["elapsed_seconds"], 60.6, places=1)

            fail_logs = swarm_builds.read_worker_logs(
                store, fail_id, w_fail["worker_id"]
            )
            self.assertTrue(fail_logs["available"])
            joined_logs = "\n".join(fail_logs["lines"])
            self.assertIn("Authentication required.", joined_logs)
            self.assertIn("https://example.test/auth", joined_logs)

            # Markdown report keeps every table row on a single valid GFM line (no raw newlines/unescaped pipes)
            rep = swarm_builds.build_swarm_report(store, fail_id)
            self.assertEqual(rep["sync_mode"], "archive")
            self.assertGreater(rep["sync_bytes"], 0)
            self.assertTrue(rep["forked"])
            md = rep["markdown"]
            self.assertIn("| Workspace Sync | `archive`", md)
            self.assertIn("CSI CoW `workspace-snapshot-", md)
            self.assertIn("auth missing \\| fallback Authentication required.", md)
            table_lines = [ln for ln in md.splitlines() if ln.startswith("|")]
            self.assertTrue(table_lines)
            for ln in table_lines:
                self.assertTrue(
                    ln.endswith("|"),
                    f"Broken Markdown table row (likely unescaped newline): {ln!r}",
                )
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
