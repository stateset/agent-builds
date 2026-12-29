"""End-to-end stdio MCP and CLI tests for Buildr Cloud Rust Build Swarms."""

import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile
import time
import unittest

from agent_builds.store import Store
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
        clientInfo=dict(name="swarm-fixture", version="1"),
    ),
)
READY = dict(jsonrpc="2.0", method="notifications/initialized")


class SwarmMCPAndCLITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.repo = self.root / "crate-app"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "Cargo.toml").write_text(
            '[package]\nname = "crate-app"\nversion = "0.1.0"\nedition = "2021"\n',
            encoding="utf-8",
        )
        (self.repo / "Cargo.lock").write_text("# lock\nversion = 3\n", encoding="utf-8")
        (self.repo / "src" / "lib.rs").write_text(
            "pub fn answer() -> i32 { 42 }\n", encoding="utf-8"
        )
        self.clients = []
        self.server = MockSandboxServer(
            enable_snapshots=True, enable_repo_caches=False
        ).start()
        self.env = dict(
            os.environ,
            AGENT_BUILDS_STATE=str(self.state),
            PYTHONPATH=ROOT,
            STATESET_BASE_URL=self.server.url,
            STATESET_API_KEY="sk-mock-stateset",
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
        self.temp.cleanup()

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

    def test_profile_swarm_and_read_only_discovery_do_not_initialize_state(self):
        missing = self.root / "never-created"
        env = dict(self.env, AGENT_BUILDS_STATE=str(missing))
        proc = self._spawn_mcp(["--profile", "swarm", "--read-only"], env=env)
        tools = self._request(proc, dict(jsonrpc="2.0", id=2, method="tools/list"))[
            "result"
        ]["tools"]
        names = {t["name"] for t in tools}
        self.assertEqual(
            names,
            {
                "buildr_submission",
                "buildr_swarm_doctor",
                "buildr_swarm_presets",
                "buildr_swarm_plan",
                "buildr_swarm_code_plan",
                "buildr_swarm_patches",
                "buildr_swarm_report",
                "buildr_swarm_get",
                "buildr_swarm_list",
                "buildr_swarm_wait",
                "buildr_swarm_logs",
                "buildr_swarm_caches",
                "buildr_swarm_rex_status",
            },
        )
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in tools))

        # Offline planning + read-only listing must not create state directory
        plan = self._call(
            proc,
            "buildr_swarm_plan",
            dict(cwd=str(self.repo), action="verify"),
            req_id=3,
        )["result"]
        self.assertFalse(plan["isError"])
        self.assertEqual(plan["structuredContent"]["total_workers"], 3)
        self.assertEqual(
            plan["structuredContent"]["cloud_sizing"]["local_cpu_slots_reserved"], 0
        )

        listed = self._call(proc, "buildr_swarm_list", {}, req_id=4)["result"]
        self.assertFalse(listed["isError"])
        self.assertFalse(listed["structuredContent"]["initialized"])
        self.assertEqual(listed["structuredContent"]["swarms"], [])
        self.assertFalse(missing.exists())

    def test_mcp_swarm_submit_idempotency_wait_logs_fix_and_allow_root(self):
        # 1. --allow-root rejects outside directories cleanly
        allowed_only = self.root / "allowed-only"
        allowed_only.mkdir()
        scoped = self._spawn_mcp(
            ["--profile", "swarm", "--allow-root", str(allowed_only)]
        )
        rejected = self._call(
            scoped, "buildr_swarm_plan", dict(cwd=str(self.repo)), req_id=2
        )["result"]
        self.assertTrue(rejected["isError"])

        # 2. Full submit -> reconnect replay with same request_key -> wait -> get -> logs -> caches
        c1 = self._spawn_mcp(["--profile", "swarm", "--allow-root", str(self.root)])
        args = dict(
            request_key="swarm-rust-req-001",
            cwd=str(self.repo),
            action="verify",
            max_workers=3,
            cache_mode="snapshot",
        )
        first = self._call(c1, "buildr_swarm_submit", args, req_id=2)["result"]
        self.assertFalse(first["isError"], first)
        submitted = first["structuredContent"]
        self.assertEqual(submitted["submission_state"], "submitted")
        swarm_id = submitted["result"]["swarm_id"]
        self.assertEqual(submitted["result"]["local_cpu_slots_reserved"], 0)

        # Conflict on changed arguments with same key
        conflict = self._call(
            c1, "buildr_swarm_submit", dict(args, action="build"), req_id=3
        )["result"]
        self.assertTrue(conflict["isError"])

        # Non-loopback plaintext http:// base_url rejected synchronously before creating state
        bad_url = self._call(
            c1,
            "buildr_swarm_submit",
            dict(
                request_key="swarm-bad-url-001",
                cwd=str(self.repo),
                action="check",
                base_url="http://remote.example.com",
            ),
            req_id=31,
        )["result"]
        self.assertTrue(bad_url["isError"])

        # Disconnect & reconnect with identical request_key -> replays same swarm_id
        c1.stdin.close()
        c1.wait(timeout=5)
        c2 = self._spawn_mcp(["--profile", "swarm", "--allow-root", str(self.root)])
        replayed = self._call(c2, "buildr_swarm_submit", args, req_id=2)["result"][
            "structuredContent"
        ]
        self.assertEqual(replayed["result"]["swarm_id"], swarm_id)

        # Wait until cloud swarm finishes
        deadline = time.monotonic() + 15.0
        waited = None
        while time.monotonic() < deadline:
            waited = self._call(
                c2, "buildr_swarm_wait", dict(swarm_ids=[swarm_id], timeout=2), req_id=3
            )["result"]["structuredContent"]
            if waited["complete"]:
                break
        self.assertTrue(waited["complete"])
        self.assertEqual(waited["exit_code"], 0)

        detail = self._call(c2, "buildr_swarm_get", dict(swarm_id=swarm_id), req_id=4)[
            "result"
        ]["structuredContent"]
        self.assertEqual(detail["state"], "succeeded")
        self.assertEqual(detail["worker_total"], 3)
        self.assertEqual(detail["local_reservations"]["cpu_slots"], 0)

        logs = self._call(
            c2, "buildr_swarm_logs", dict(swarm_id=swarm_id, lines=20), req_id=5
        )["result"]["structuredContent"]
        self.assertTrue(logs["available"])
        self.assertTrue(logs["untrusted_output"])

        caches = self._call(
            c2, "buildr_swarm_caches", dict(repo=str(self.repo)), req_id=6
        )["result"]["structuredContent"]
        self.assertEqual(len(caches["caches"]), 1)

        # 3. Failing build -> Mode 2 buildr_swarm_fix escalation over MCP!
        (self.repo / "src" / "lib.rs").write_text(
            "// COMPILE_ERROR\n", encoding="utf-8"
        )
        fail_sub = self._call(
            c2,
            "buildr_swarm_submit",
            dict(
                request_key="swarm-rust-fail-002",
                cwd=str(self.repo),
                action="check",
                cache_mode="none",
            ),
            req_id=7,
        )["result"]["structuredContent"]
        fail_id = fail_sub["result"]["swarm_id"]
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            w = self._call(
                c2, "buildr_swarm_wait", dict(swarm_ids=[fail_id], timeout=2), req_id=8
            )["result"]["structuredContent"]
            if w["complete"]:
                break
        self.assertEqual(w["exit_code"], 1)

        fix_sub = self._call(
            c2,
            "buildr_swarm_fix",
            dict(
                request_key="swarm-rust-fix-003",
                swarm_id=fail_id,
                provider="agy",
                budget_usd=4.0,
            ),
            req_id=9,
        )["result"]
        self.assertFalse(fix_sub["isError"], fix_sub)
        fix_id = fix_sub["structuredContent"]["result"]["swarm_id"]
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            fw = self._call(
                c2, "buildr_swarm_wait", dict(swarm_ids=[fix_id], timeout=2), req_id=10
            )["result"]["structuredContent"]
            if fw["complete"]:
                break
        self.assertTrue(fw["complete"])
        self.assertEqual(fw["exit_code"], 0)
        self.assertEqual(len(fw["swarms"][0]["patches"]), 1)

    def test_cli_swarm_plan_doctor_run_show_logs_list_and_patches(self):
        def run_cli(*args):
            return subprocess.run(
                [sys.executable, "-m", "agent_builds"] + list(args),
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=20,
            )

        plan_res = run_cli(
            "swarm", "plan", "--cwd", str(self.repo), "--action", "verify", "--json"
        )
        self.assertEqual(plan_res.returncode, 0, plan_res.stderr)
        self.assertEqual(json.loads(plan_res.stdout)["total_workers"], 3)

        doc_res = run_cli("swarm", "doctor", "--cwd", str(self.repo), "--json")
        self.assertEqual(doc_res.returncode, 0, doc_res.stderr)
        doc = json.loads(doc_res.stdout)
        self.assertTrue(doc["controller_reachable"])
        self.assertTrue(doc["rust_template_available"])
        self.assertTrue(doc["warm_pool"]["enabled"])

        doc_text = run_cli("swarm", "doctor", "--cwd", str(self.repo))
        self.assertEqual(doc_text.returncode, 0, doc_text.stderr)
        self.assertIn("Cloud Warm Pool:", doc_text.stdout)

        plan_nx = run_cli(
            "swarm",
            "plan",
            "--cwd",
            str(self.repo),
            "--action",
            "test",
            "--test-runner",
            "nextest",
            "--sccache",
            "on",
            "--json",
        )
        self.assertEqual(plan_nx.returncode, 0, plan_nx.stderr)
        planned = json.loads(plan_nx.stdout)
        self.assertEqual(planned["test_runner"], "nextest")
        self.assertEqual(planned["sccache"], "on")
        self.assertEqual(
            planned["workers"][0]["command"][:3], ["cargo", "nextest", "run"]
        )

        run_res = run_cli(
            "swarm",
            "run",
            "--cwd",
            str(self.repo),
            "--action",
            "check",
            "--cache",
            "none",
            "--json",
        )
        self.assertEqual(run_res.returncode, 0, run_res.stderr)
        sw = json.loads(run_res.stdout)
        self.assertEqual(sw["state"], "succeeded")

        show_res = run_cli("swarm", "show", sw["id"])
        self.assertEqual(show_res.returncode, 0, show_res.stderr)
        self.assertIn("0 CPU / 0 GiB", show_res.stdout)

        list_res = run_cli("swarm", "list", "--json")
        self.assertEqual(list_res.returncode, 0, list_res.stderr)
        self.assertEqual(len(json.loads(list_res.stdout)["swarms"]), 1)

        logs_res = run_cli("swarm", "logs", sw["id"], "--json")
        self.assertEqual(logs_res.returncode, 0, logs_res.stderr)
        self.assertTrue(json.loads(logs_res.stdout)["available"])

    def test_swarm_cli_literals_stay_in_sync_with_runtime_constants(self):
        from agent_builds import (
            coding_swarms,
            rex,
            rust_workspace,
            swarm_builds,
            swarm_cli,
        )

        self.assertEqual(swarm_cli._VALID_ACTIONS, rust_workspace.VALID_ACTIONS)
        self.assertEqual(swarm_cli._VALID_SHARD_MODES, rust_workspace.VALID_SHARD_MODES)
        self.assertEqual(swarm_cli._VALID_CACHE_MODES, swarm_builds.VALID_CACHE_MODES)
        self.assertEqual(swarm_cli._VALID_SYNC_MODES, swarm_builds.VALID_SYNC_MODES)
        self.assertEqual(
            swarm_cli._VALID_TEST_RUNNERS, rust_workspace.VALID_TEST_RUNNERS
        )
        self.assertEqual(
            swarm_cli._VALID_SCCACHE_MODES, swarm_builds.VALID_SCCACHE_MODES
        )
        self.assertEqual(
            swarm_cli._VALID_FIX_PROVIDERS, swarm_builds.VALID_FIX_PROVIDERS
        )
        self.assertEqual(swarm_cli._VALID_ISOLATION, swarm_builds.VALID_ISOLATION)
        self.assertEqual(swarm_cli._VALID_PRESETS, coding_swarms.VALID_CODING_PRESETS)
        self.assertEqual(swarm_cli._VALID_EGRESS, coding_swarms.VALID_EGRESS_PROFILES)
        self.assertEqual(swarm_cli._VALID_EFFORTS, coding_swarms.VALID_EFFORTS)
        self.assertEqual(swarm_cli._VALID_AGENT_MODES, coding_swarms.VALID_AGENT_MODES)
        self.assertEqual(
            swarm_cli._VALID_SIDECARS, coding_swarms.VALID_SIDECAR_SERVICES
        )
        self.assertEqual(swarm_cli._VALID_FLEET_KINDS, coding_swarms.VALID_FLEET_KINDS)
        self.assertEqual(
            swarm_cli._VALID_RUST_VERIFY_STRATEGIES,
            coding_swarms.VALID_RUST_VERIFY_STRATEGIES,
        )
        self.assertEqual(
            swarm_cli._VALID_EXECUTION_MODES, coding_swarms.VALID_EXECUTION_MODES
        )
        self.assertEqual(swarm_cli._VALID_REX_SPLITS, rex.VALID_SPLIT_DIRECTIONS)


if __name__ == "__main__":
    unittest.main()
