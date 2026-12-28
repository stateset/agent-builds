"""End-to-end tests for Cloud Rust Build Swarms over a contract-accurate mock StateSet Sandbox API."""

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest

from agent_builds import swarm_builds
from agent_builds.sandbox_client import SandboxClient
from agent_builds.store import SCHEMA_VERSION, Store
from agent_builds.swarm_store import SwarmStore

from mock_sandbox_server import MockSandboxServer


def _git(cwd, *args):
    subprocess.run(
        ["git", "-C", str(cwd)] + list(args),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


class CloudRustSwarmTests(unittest.TestCase):
    def setUp(self):
        self._saved_job_id = os.environ.pop("AGENT_BUILDS_JOB_ID", None)
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_dir = self.root / "state"
        self.repo = self.root / "rust-monorepo"
        self._build_rust_repo(self.repo)

    def tearDown(self):
        if self._saved_job_id is not None:
            os.environ["AGENT_BUILDS_JOB_ID"] = self._saved_job_id
        else:
            os.environ.pop("AGENT_BUILDS_JOB_ID", None)
        self.temp.cleanup()

    def _build_rust_repo(self, repo_dir):
        (repo_dir / ".gitignore").write_text(
            "target/\n", encoding="utf-8"
        ) if repo_dir.exists() else None
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / ".gitignore").write_text("target/\n", encoding="utf-8")
        (repo_dir / "Cargo.toml").write_text(
            '[workspace]\nresolver = "2"\nmembers = ["crates/*"]\n', encoding="utf-8"
        )
        (repo_dir / "Cargo.lock").write_text(
            "# lockfile v1\nversion = 3\n", encoding="utf-8"
        )
        for crate in ("core", "api", "cli"):
            src = repo_dir / "crates" / crate / "src"
            src.mkdir(parents=True)
            (repo_dir / "crates" / crate / "Cargo.toml").write_text(
                '[package]\nname = "{}"\nversion = "0.1.0"\nedition = "2021"\n'.format(
                    crate
                ),
                encoding="utf-8",
            )
            (src / "lib.rs").write_text(
                "pub fn {}_val() -> i32 {{ 1 }}\n".format(crate), encoding="utf-8"
            )
        # Add local target/ bloat that must never be uploaded
        (repo_dir / "target" / "debug").mkdir(parents=True)
        (repo_dir / "target" / "debug" / "ignored.rlib").write_bytes(b"Z" * 16384)
        _git(repo_dir, "init", "-q")
        _git(repo_dir, "config", "user.email", "dev@example.com")
        _git(repo_dir, "config", "user.name", "Dev")
        _git(repo_dir, "add", "-A")
        _git(repo_dir, "commit", "-q", "-m", "initial workspace")

    def test_parallel_ephemeral_fallback_offloads_with_zero_local_slots_and_stops_sandboxes(
        self,
    ):
        with MockSandboxServer(enable_snapshots=False, enable_repo_caches=False) as srv:
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            store = SwarmStore(self.state_dir)
            try:
                swarm_id = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        action="test",
                        max_workers=3,
                        cpus="4",
                        memory="8Gi",
                        cache_mode="auto",
                    ),
                )
                swarm_builds.control(
                    swarm_id,
                    client=client,
                    poll_interval=0.02,
                    state_root=self.state_dir,
                )
                result = store.get_swarm(swarm_id)
                self.assertEqual(result["state"], "succeeded")
                self.assertEqual(result["worker_total"], 3)
                self.assertEqual(result["worker_counts"]["succeeded"], 3)
                self.assertEqual(result["local_reservations"]["cpu_slots"], 0)
                self.assertEqual(result["local_reservations"]["memory_gb"], 0)
                self.assertEqual(result["cache_info"]["strategy"], "ephemeral")
                # Every provisioned sandbox was stopped cleanly and never received local target/ignored.rlib
                self.assertGreaterEqual(len(srv.state.sandboxes), 1)
                for sb in srv.state.sandboxes.values():
                    self.assertTrue(sb["stopped"])
                    self.assertFalse(
                        (
                            Path(sb["workspace"]) / "target" / "debug" / "ignored.rlib"
                        ).exists()
                    )
                    self.assertEqual(sb["env"].get("CARGO_HOME"), "/workspace/.cargo")
                    self.assertEqual(
                        sb["env"].get("CARGO_TARGET_DIR"), "/workspace/target"
                    )
                # Logs captured and diagnostics parsed
                logs = swarm_builds.read_worker_logs(store, swarm_id)
                self.assertTrue(logs["available"])
                self.assertTrue(logs["untrusted_output"])
                self.assertIn("3 passed", "\n".join(logs["lines"]))
                # Live Buildr queue.sqlite3 stays untouched (0 local jobs, schema unchanged)
                q = Store(self.state_dir, read_only=True)
                try:
                    self.assertIsNone(q.db)
                finally:
                    q.close()
            finally:
                store.close()

    def test_snapshot_seed_then_cow_fork_with_incremental_dirty_delta_sync(self):
        with MockSandboxServer(enable_snapshots=True, enable_repo_caches=False) as srv:
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            store = SwarmStore(self.state_dir)
            try:
                # Run 1: creates durable seed, warms cache, captures CSI snapshot, forks remaining workers
                first_id = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        action="test",
                        max_workers=2,
                        cache_mode="snapshot",
                    ),
                )
                swarm_builds.control(
                    first_id,
                    client=client,
                    poll_interval=0.02,
                    state_root=self.state_dir,
                )
                first = store.get_swarm(first_id)
                self.assertEqual(first["state"], "succeeded")
                self.assertEqual(first["cache_info"]["strategy"], "snapshot")
                self.assertFalse(first["cache_info"]["cache_hit"])
                self.assertTrue(first["cache_info"]["snapshot_id"])
                self.assertEqual(len(store.list_caches()), 1)

                # Make local uncommitted edits (modify 1 file, add 1 file, delete 1 file; Cargo.lock unchanged!)
                (self.repo / "crates" / "core" / "src" / "lib.rs").write_text(
                    "pub fn core_val() -> i32 { 77 }\n"
                )
                (self.repo / "crates" / "core" / "src" / "added.rs").write_text(
                    "pub fn added() -> bool { true }\n"
                )
                (self.repo / "crates" / "api" / "src" / "lib.rs").unlink()

                # Run 2: hits warm CSI snapshot, forks instantly, syncs ONLY tiny delta, preserves warm target!
                second_id = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        action="test",
                        max_workers=2,
                        cache_mode="snapshot",
                        sync_mode="auto",
                    ),
                )
                swarm_builds.control(
                    second_id,
                    client=client,
                    poll_interval=0.02,
                    state_root=self.state_dir,
                )
                second = store.get_swarm(second_id)
                self.assertEqual(second["state"], "succeeded")
                self.assertTrue(second["cache_info"]["cache_hit"])
                self.assertIn("delta", second["accounting"]["sync_mode"])

                # Verify forked sandboxes got the edited + added files, removed deleted file, AND kept warm target!
                forked_sbs = [
                    sb for sb in srv.state.sandboxes.values() if sb.get("forked_from")
                ]
                self.assertTrue(forked_sbs)
                latest_ws = Path(forked_sbs[-1]["workspace"])
                self.assertIn(
                    "77", (latest_ws / "crates" / "core" / "src" / "lib.rs").read_text()
                )
                self.assertTrue(
                    (latest_ws / "crates" / "core" / "src" / "added.rs").is_file()
                )
                self.assertFalse(
                    (latest_ws / "crates" / "api" / "src" / "lib.rs").exists()
                )
                self.assertTrue((latest_ws / "target" / "warm.stamp").is_file())
                self.assertEqual(store.list_caches()[0]["hits"], 1)
            finally:
                store.close()

    def test_repo_cache_mode_warms_forks_and_overlays_local_delta(self):
        _git(
            self.repo,
            "remote",
            "add",
            "origin",
            "https://github.com/stateset/demo-rust.git",
        )
        with MockSandboxServer(enable_snapshots=False, enable_repo_caches=True) as srv:
            # Seed the mock repo cache's warm dir with a clone of the repo at initial commit
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            store = SwarmStore(self.state_dir)
            try:
                swarm_id = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        action="check",
                        max_workers=2,
                        cache_mode="repo_cache",
                    ),
                )
                swarm_builds.control(
                    swarm_id,
                    client=client,
                    poll_interval=0.02,
                    state_root=self.state_dir,
                )
                res = store.get_swarm(swarm_id)
                self.assertEqual(res["state"], "succeeded")
                self.assertEqual(res["cache_info"]["strategy"], "repo_cache")
                self.assertTrue(res["cache_info"]["cache_id"].startswith("rc_"))
                self.assertTrue(
                    any(
                        p == "/api/v1/caches/repos/resolve"
                        for _, p in srv.state.requests
                    )
                )
                self.assertTrue(any(p.endswith("/warm") for _, p in srv.state.requests))
                self.assertTrue(any(p.endswith("/fork") for _, p in srv.state.requests))
            finally:
                store.close()

    def test_wave_dependencies_skip_downstream_on_failure_and_parse_rustc_errors(self):
        (self.repo / "crates" / "core" / "src" / "lib.rs").write_text(
            "// COMPILE_ERROR\n", encoding="utf-8"
        )
        with MockSandboxServer(enable_snapshots=False, enable_repo_caches=False) as srv:
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            store = SwarmStore(self.state_dir)
            try:
                swarm_id = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        action="custom",
                        cache_mode="none",
                        workers=[
                            dict(
                                id="check-core",
                                package="core",
                                command=["cargo", "check", "-p", "core"],
                            ),
                            dict(
                                id="test-api",
                                package="api",
                                command=["cargo", "test", "-p", "api"],
                                depends_on=["check-core"],
                            ),
                        ],
                    ),
                )
                swarm_builds.control(
                    swarm_id,
                    client=client,
                    poll_interval=0.02,
                    state_root=self.state_dir,
                )
                res = store.get_swarm(swarm_id)
                self.assertEqual(res["state"], "failed")
                by_id = {w["worker_id"]: w for w in res["workers"]}
                self.assertEqual(by_id["check-core"]["state"], "failed")
                self.assertEqual(by_id["check-core"]["exit_code"], 101)
                self.assertEqual(by_id["check-core"]["diagnostics"]["error_count"], 1)
                self.assertEqual(
                    by_id["check-core"]["diagnostics"]["errors"][0]["code"], "E0308"
                )
                self.assertEqual(by_id["test-api"]["state"], "skipped")
                self.assertIn("check-core", by_id["test-api"]["reason"])
            finally:
                store.close()

    def test_artifact_download_and_sha256_verification(self):
        export_dir = self.root / "exported-artifacts"
        export_dir.mkdir()
        with MockSandboxServer(enable_snapshots=False, enable_repo_caches=False) as srv:
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            store = SwarmStore(self.state_dir)
            try:
                swarm_id = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        action="build",
                        packages=["cli"],
                        release=True,
                        cache_mode="none",
                        artifacts=["target/release/demo-bin"],
                        artifact_dir=str(export_dir),
                    ),
                )
                swarm_builds.control(
                    swarm_id,
                    client=client,
                    poll_interval=0.02,
                    state_root=self.state_dir,
                )
                res = store.get_swarm(swarm_id)
                self.assertEqual(res["state"], "succeeded")
                self.assertEqual(len(res["artifacts"]), 1)
                art = res["artifacts"][0]
                raw = Path(art["local_path"]).read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), art["sha256"])
                self.assertTrue(
                    (export_dir / "target" / "release" / "demo-bin").is_file()
                )
            finally:
                store.close()

    def test_cancellation_stops_remote_process_and_sandboxes(self):
        with MockSandboxServer(enable_snapshots=False, enable_repo_caches=False) as srv:
            srv.state.process_delay = 2.5
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            store = SwarmStore(self.state_dir)
            try:
                swarm_id = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        action="test",
                        packages=["core"],
                        cache_mode="none",
                    ),
                )
                runner = threading.Thread(
                    target=swarm_builds.control,
                    kwargs=dict(
                        swarm_id=swarm_id,
                        client=client,
                        poll_interval=0.02,
                        state_root=self.state_dir,
                    ),
                )
                runner.start()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if store.get_swarm(swarm_id)["workers"][0]["state"] == "running":
                        break
                    time.sleep(0.02)
                swarm_builds.cancel_swarm(store, swarm_id, client=client)
                runner.join(timeout=5.0)
                res = store.get_swarm(swarm_id)
                self.assertEqual(res["state"], "cancelled")
                self.assertTrue(
                    any(
                        m == "DELETE" and "/processes/" in p
                        for m, p in srv.state.requests
                    )
                )
                self.assertTrue(
                    all(sb["stopped"] for sb in srv.state.sandboxes.values())
                )
            finally:
                store.close()

    def test_reconcile_recovers_remote_outcome_without_retrying(self):
        with MockSandboxServer(enable_snapshots=False, enable_repo_caches=False) as srv:
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            store = SwarmStore(self.state_dir)
            try:
                # Start a real remote process in the mock server, then record it as an interrupted controller
                sb = client.create_sandbox(dict(template="rust"))
                sb_id = sb["sandbox_id"]
                proc = client.start_process(sb_id, ["cargo", "test", "-p", "core"])
                proc_id = proc["process_id"]
                time.sleep(0.1)  # let mock process finish

                swarm_id = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        action="test",
                        packages=["core"],
                        cache_mode="none",
                    ),
                )
                wid = store.get_swarm(swarm_id)["workers"][0]["worker_id"]
                store.update_swarm(
                    swarm_id,
                    state="uncertain",
                    owner_pid=None,
                    owner_start=None,
                    reason="Simulated crash",
                )
                store.update_worker(
                    swarm_id,
                    wid,
                    state="uncertain",
                    sandbox_id=sb_id,
                    process_id=proc_id,
                )

                before_posts = sum(
                    1
                    for m, p in srv.state.requests
                    if m == "POST" and p.endswith("/processes")
                )
                reconciled = swarm_builds.reconcile_swarm(
                    store, swarm_id, client=client
                )
                after_posts = sum(
                    1
                    for m, p in srv.state.requests
                    if m == "POST" and p.endswith("/processes")
                )

                self.assertEqual(before_posts, after_posts)  # ZERO automatic retries!
                self.assertEqual(reconciled["state"], "succeeded")
                self.assertEqual(reconciled["workers"][0]["exit_code"], 0)
            finally:
                store.close()

    def test_mode2_agentic_fix_escalation_collects_patches_without_mutating_checkout(
        self,
    ):
        broken_file = self.repo / "crates" / "core" / "src" / "lib.rs"
        broken_file.write_text("// COMPILE_ERROR\n", encoding="utf-8")
        with MockSandboxServer(enable_snapshots=False, enable_repo_caches=False) as srv:
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            store = SwarmStore(self.state_dir)
            try:
                build_id = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        action="check",
                        packages=["core"],
                        cache_mode="none",
                    ),
                )
                swarm_builds.control(
                    build_id,
                    client=client,
                    poll_interval=0.02,
                    state_root=self.state_dir,
                )
                self.assertEqual(store.get_swarm(build_id)["state"], "failed")

                fix_id = swarm_builds.create_fix_swarm(
                    store,
                    dict(
                        swarm_id=build_id,
                        provider="agy",
                        budget_usd=3.5,
                        max_fix_attempts=2,
                    ),
                )
                swarm_builds.control(
                    fix_id, client=client, poll_interval=0.02, state_root=self.state_dir
                )
                fix = store.get_swarm(fix_id)
                self.assertEqual(fix["state"], "succeeded")
                self.assertEqual(fix["mode"], "fix")
                self.assertTrue(fix["managed_swarm_id"].startswith("swm_"))
                self.assertEqual(len(fix["patches"]), 1)
                patch_text = Path(fix["patches"][0]["local_path"]).read_text(
                    encoding="utf-8"
                )
                self.assertIn("pub fn fixed()", patch_text)
                # User's local checkout was NEVER auto-mutated!
                self.assertEqual(
                    broken_file.read_text(encoding="utf-8"), "// COMPILE_ERROR\n"
                )
                # Managed swarm received verify_command + package-registries egress + budget + resolved rust image + durable base sandbox
                managed = list(srv.state.managed_swarms.values())[0]
                self.assertEqual(
                    managed["request"]["egress_profile"], "package-registries"
                )
                self.assertEqual(managed["request"]["budget"]["max_usd"], 3.5)
                self.assertEqual(
                    managed["request"]["image"], "stateset/sandbox-rust:latest"
                )
                self.assertTrue(managed["request"]["collect_git_patches"])
                self.assertIn(
                    "cargo check", managed["request"]["workers"][0]["verify_command"]
                )
                base_sb = srv.state.sandboxes[managed["request"]["base_sandbox_id"]]
                self.assertTrue(base_sb["durable"])
                self.assertEqual(
                    base_sb["session_id"], swarm_builds.swarm_session_id(fix_id)
                )
                self.assertTrue(base_sb["stopped"])
                self.assertEqual(fix["accounting"]["budget"]["spent_usd"], 0.05)

                # Remote Managed Swarm error string is surfaced cleanly in fix["reason"]
                orig_get = client.get_managed_swarm

                def failing_get(mid):
                    data = orig_get(mid)
                    data["status"] = "failed"
                    data["error"] = "Provider quota exceeded on worker fix-rust"
                    return data

                client.get_managed_swarm = failing_get
                err_fix_id = swarm_builds.create_fix_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        task="Fix compile error",
                        verify_command="cargo check",
                        budget_usd=1.0,
                    ),
                )
                swarm_builds.control(
                    err_fix_id,
                    client=client,
                    poll_interval=0.02,
                    state_root=self.state_dir,
                )
                err_fix = store.get_swarm(err_fix_id)
                self.assertEqual(err_fix["state"], "failed")
                self.assertIn("Provider quota exceeded", err_fix["reason"])
            finally:
                store.close()

    def test_read_only_swarm_store_never_initializes_and_preserves_queue_schema(self):
        missing = self.root / "uninitialized-state"
        ro = SwarmStore(missing, read_only=True)
        try:
            self.assertIsNone(ro.db)
            self.assertEqual(ro.list_swarms(), [])
            self.assertEqual(ro.list_caches(), [])
            self.assertEqual(ro.counts()["running"], 0)
            self.assertFalse(missing.exists())
        finally:
            ro.close()

        # Verify queue.sqlite3 stays at SCHEMA_VERSION=2 even after swarms.sqlite3 is used
        q = Store(self.state_dir)
        sw = SwarmStore(self.state_dir)
        try:
            self.assertEqual(
                q.db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION
            )
            self.assertTrue((self.state_dir / "swarms.sqlite3").exists())
        finally:
            sw.close()
            q.close()

    @unittest.skipUnless(
        shutil.which("cargo") and shutil.which("rustc"),
        "Real cargo/rustc not installed",
    )
    def test_real_rustc_compilation_and_diagnostics_through_swarm_pipeline(self):
        real_repo = self.root / "real-rust-ws"
        (real_repo / "crates" / "math" / "src").mkdir(parents=True)
        (real_repo / "crates" / "app" / "src").mkdir(parents=True)
        (real_repo / ".gitignore").write_text("target/\n", encoding="utf-8")
        (real_repo / "Cargo.toml").write_text(
            '[workspace]\nresolver = "2"\nmembers = ["crates/math", "crates/app"]\n',
            encoding="utf-8",
        )
        (real_repo / "crates" / "math" / "Cargo.toml").write_text(
            '[package]\nname = "math"\nversion = "0.1.0"\nedition = "2021"\n',
            encoding="utf-8",
        )
        (real_repo / "crates" / "math" / "src" / "lib.rs").write_text(
            "pub fn add(a: i32, b: i32) -> i32 { a + b }\n"
            "#[cfg(test)]\nmod tests {\n    use super::*;\n    #[test]\n    fn adds() { assert_eq!(add(2, 3), 5); }\n}\n",
            encoding="utf-8",
        )
        (real_repo / "crates" / "app" / "Cargo.toml").write_text(
            '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\nmath = { path = "../math" }\n',
            encoding="utf-8",
        )
        (real_repo / "crates" / "app" / "src" / "lib.rs").write_text(
            "pub fn doubled(x: i32) -> i32 { math::add(x, x) }\n"
            "#[cfg(test)]\nmod tests {\n    use super::*;\n    #[test]\n    fn doubles() { assert_eq!(doubled(4), 8); }\n}\n",
            encoding="utf-8",
        )
        _git(real_repo, "init", "-q")
        _git(real_repo, "config", "user.email", "dev@example.com")
        _git(real_repo, "config", "user.name", "Dev")
        _git(real_repo, "add", "-A")
        _git(real_repo, "commit", "-q", "-m", "real rust base")

        def run_real_cargo(ws_path, command, env):
            clean_env = dict(env)
            clean_env["CARGO_HOME"] = str(ws_path / ".cargo")
            clean_env["CARGO_TARGET_DIR"] = str(ws_path / "target")
            clean_env["CARGO_BUILD_JOBS"] = "1"
            res = subprocess.run(
                command,
                cwd=str(ws_path),
                env=clean_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=60,
            )
            return res.returncode, res.stdout, res.stderr

        with MockSandboxServer(
            enable_snapshots=True,
            enable_repo_caches=False,
            cargo_handler=run_real_cargo,
        ) as srv:
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            store = SwarmStore(self.state_dir)
            try:
                # 1. Real parallel `cargo test` across both crates -> passes & captures warm snapshot
                ok_id = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(real_repo),
                        action="test",
                        max_workers=2,
                        cpus="1",
                        memory="2Gi",
                        cache_mode="snapshot",
                    ),
                )
                swarm_builds.control(
                    ok_id, client=client, poll_interval=0.05, state_root=self.state_dir
                )
                ok_res = store.get_swarm(ok_id)
                self.assertEqual(ok_res["state"], "succeeded", ok_res)
                self.assertEqual(ok_res["worker_counts"]["succeeded"], 2)
                self.assertEqual(
                    sum(w["diagnostics"]["passed_tests"] for w in ok_res["workers"]), 2
                )

                # 2. Introduce a real Rust type mismatch -> incremental delta sync -> real E0308 parsed!
                (real_repo / "crates" / "math" / "src" / "lib.rs").write_text(
                    'pub fn add(a: i32, b: i32) -> i32 { "not an int" }\n',
                    encoding="utf-8",
                )
                err_id = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(real_repo),
                        action="check",
                        packages=["math"],
                        cpus="1",
                        memory="2Gi",
                        cache_mode="snapshot",
                    ),
                )
                swarm_builds.control(
                    err_id, client=client, poll_interval=0.05, state_root=self.state_dir
                )
                err_res = store.get_swarm(err_id)
                self.assertEqual(err_res["state"], "failed")
                self.assertTrue(err_res["cache_info"]["cache_hit"])
                self.assertEqual(err_res["accounting"]["sync_mode"], "delta")
                diag = err_res["workers"][0]["diagnostics"]
                self.assertGreaterEqual(diag["error_count"], 1)
                self.assertEqual(diag["errors"][0]["code"], "E0308")
                self.assertIn("crates/math/src/lib.rs", diag["errors"][0]["location"])
            finally:
                store.close()

    def test_nested_queue_marker_blocks_swarm_submission(self):
        os.environ["AGENT_BUILDS_JOB_ID"] = "outer-queued-job"
        store = SwarmStore(self.state_dir)
        try:
            with self.assertRaises(ValueError) as build_err:
                swarm_builds.create_build_swarm(
                    store, dict(cwd=str(self.repo), action="check")
                )
            self.assertIn("nested", str(build_err.exception).lower())
            with self.assertRaises(ValueError) as fix_err:
                swarm_builds.create_fix_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        task="Fix build",
                        verify_command="cargo check",
                    ),
                )
            self.assertIn("nested", str(fix_err.exception).lower())
        finally:
            store.close()

    def test_snapshot_feature_disabled_reuses_warmed_seed_sandbox(self):
        with MockSandboxServer(enable_snapshots=False, enable_repo_caches=False) as srv:
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            store = SwarmStore(self.state_dir)
            try:
                swarm_id = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        action="test",
                        max_workers=2,
                        cache_mode="snapshot",
                    ),
                )
                swarm_builds.control(
                    swarm_id,
                    client=client,
                    poll_interval=0.02,
                    state_root=self.state_dir,
                )
                res = store.get_swarm(swarm_id)
                self.assertEqual(res["state"], "succeeded")
                self.assertEqual(res["cache_info"]["strategy"], "ephemeral")
                # Only 2 total sandboxes provisioned (warmed seed reused as slot 0 + 1 ephemeral), not 3!
                self.assertEqual(len(srv.state.sandboxes), 2)
                self.assertTrue(
                    all(sb["stopped"] for sb in srv.state.sandboxes.values())
                )
                self.assertTrue(
                    any(
                        "reusing warmed seed sandbox" in note
                        for note in res["cache_info"].get("fallback_notes", [])
                    )
                )
            finally:
                store.close()

    def test_partial_pool_create_failure_degrades_cleanly_without_leaking_sandboxes(
        self,
    ):
        from agent_builds.sandbox_client import SandboxApiError

        with MockSandboxServer(enable_snapshots=False, enable_repo_caches=False) as srv:
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            orig_create = client.create_sandbox
            call_lock = threading.Lock()
            calls = [0]

            def flaky_create(options=None, idempotency_key=None):
                with call_lock:
                    calls[0] += 1
                    n = calls[0]
                if n == 2:
                    raise SandboxApiError(
                        "Transient GKE pod timeout",
                        status=500,
                        code="INTERNAL_ERROR",
                        outcome_unknown=True,
                    )
                time.sleep(0.05)
                return orig_create(options=options, idempotency_key=idempotency_key)

            client.create_sandbox = flaky_create
            store = SwarmStore(self.state_dir)
            try:
                swarm_id = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        action="test",
                        max_workers=3,
                        cache_mode="none",
                    ),
                )
                swarm_builds.control(
                    swarm_id,
                    client=client,
                    poll_interval=0.02,
                    state_root=self.state_dir,
                )
                res = store.get_swarm(swarm_id)
                self.assertEqual(res["state"], "succeeded")
                self.assertEqual(res["worker_counts"]["succeeded"], 3)
                # 2 healthy pods completed all 3 shards and were both cleanly stopped (0 leaks!)
                self.assertEqual(len(srv.state.sandboxes), 2)
                self.assertTrue(
                    all(sb["stopped"] for sb in srv.state.sandboxes.values())
                )
                self.assertTrue(
                    any(
                        "Provisioned 2/3" in note
                        for note in res["cache_info"].get("fallback_notes", [])
                    )
                )
            finally:
                store.close()

    def test_transient_429_during_readonly_process_poll_backs_off_and_succeeds(self):
        from agent_builds.sandbox_client import SandboxApiError

        with MockSandboxServer(enable_snapshots=False, enable_repo_caches=False) as srv:
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            orig_get_process = client.get_process
            calls = [0]

            def rate_limited_get_process(sandbox_id, process_id):
                calls[0] += 1
                if calls[0] <= 2:
                    raise SandboxApiError(
                        "Too many requests, please try again later.",
                        status=429,
                        code="HTTP_429",
                        outcome_unknown=False,
                        retry_after=0.02,
                    )
                return orig_get_process(sandbox_id, process_id)

            client.get_process = rate_limited_get_process
            store = SwarmStore(self.state_dir)
            try:
                swarm_id = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        action="test",
                        packages=["core"],
                        cache_mode="none",
                    ),
                )
                swarm_builds.control(
                    swarm_id,
                    client=client,
                    poll_interval=0.02,
                    state_root=self.state_dir,
                )
                res = store.get_swarm(swarm_id)
                self.assertEqual(res["state"], "succeeded")
                self.assertEqual(res["worker_counts"]["succeeded"], 1)
                self.assertGreaterEqual(calls[0], 3)
            finally:
                store.close()

    def test_rust_toolchain_toml_overrides_to_installed_toolchain_or_writable_nightly(
        self,
    ):
        (self.repo / "rust-toolchain.toml").write_text(
            '[toolchain]\nchannel = "1.90.0"\n', encoding="utf-8"
        )
        definition = dict(cwd=str(self.repo), cpus="4", env={})
        slot = dict(
            sync_info=dict(detected_toolchain="1.99.0-x86_64-unknown-linux-gnu")
        )
        env = swarm_builds._effective_worker_env(definition, slot)
        self.assertEqual(env.get("RUSTUP_TOOLCHAIN"), "1.99.0-x86_64-unknown-linux-gnu")
        self.assertNotIn("RUSTUP_HOME", env)

        # Explicit user override wins
        custom_env = swarm_builds._effective_worker_env(
            dict(cwd=str(self.repo), cpus="4", env={"RUSTUP_TOOLCHAIN": "1.91.0"}),
            slot,
        )
        self.assertEqual(custom_env.get("RUSTUP_TOOLCHAIN"), "1.91.0")

        # Nightly toolchain moves RUSTUP_HOME into writable /workspace/.rustup
        (self.repo / "rust-toolchain.toml").write_text(
            '[toolchain]\nchannel = "nightly-2026-01-01"\n', encoding="utf-8"
        )
        nightly_env = swarm_builds._effective_worker_env(definition, slot)
        self.assertEqual(nightly_env.get("RUSTUP_HOME"), "/workspace/.rustup")
        self.assertNotIn("RUSTUP_TOOLCHAIN", nightly_env)

    def test_create_timeout_orphan_sandbox_is_swept_by_deterministic_session_id(self):
        from agent_builds.sandbox_client import SandboxApiError

        with MockSandboxServer(enable_snapshots=False, enable_repo_caches=False) as srv:
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            orig_create = client.create_sandbox
            call_lock = threading.Lock()
            calls = [0]
            orphan_ids = []

            def timeout_after_server_create(options=None, idempotency_key=None):
                with call_lock:
                    calls[0] += 1
                    n = calls[0]
                created = orig_create(options=options, idempotency_key=idempotency_key)
                if n == 2:
                    # Simulate client HTTP socket timeout AFTER server created the pod!
                    orphan_ids.append(created["sandbox_id"])
                    raise SandboxApiError(
                        "Transport error calling POST /sandbox/create: timed out",
                        code="NETWORK_ERROR",
                        outcome_unknown=True,
                    )
                return created

            client.create_sandbox = timeout_after_server_create
            store = SwarmStore(self.state_dir)
            try:
                swarm_id = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        action="test",
                        max_workers=2,
                        cache_mode="none",
                    ),
                )
                swarm_builds.control(
                    swarm_id,
                    client=client,
                    poll_interval=0.02,
                    state_root=self.state_dir,
                )
                res = store.get_swarm(swarm_id)
                self.assertEqual(res["state"], "succeeded")
                self.assertEqual(len(orphan_ids), 1)
                self.assertEqual(
                    res["accounting"].get("session_id"),
                    swarm_builds.swarm_session_id(swarm_id),
                )
                # Every single sandbox (including the unreturned timeout orphan) was stopped!
                self.assertEqual(len(srv.state.sandboxes), 2)
                self.assertTrue(srv.state.sandboxes[orphan_ids[0]]["stopped"])
                self.assertTrue(
                    all(sb["stopped"] for sb in srv.state.sandboxes.values())
                )
                self.assertTrue(
                    any(
                        "Swept 1 orphaned" in note
                        for note in res["cache_info"].get("fallback_notes", [])
                    )
                )
            finally:
                store.close()

    def test_reconcile_surfaces_live_session_orphans_and_cancel_stops_them(self):
        with MockSandboxServer(enable_snapshots=False, enable_repo_caches=False) as srv:
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            store = SwarmStore(self.state_dir)
            try:
                swarm_id = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        action="check",
                        packages=["core"],
                        cache_mode="none",
                    ),
                )
                # Simulate a cloud pod started with this swarm's session_id before controller crashed
                orphan = client.create_sandbox(
                    dict(session_id=swarm_builds.swarm_session_id(swarm_id))
                )["sandbox_id"]
                store.update_swarm(swarm_id, state="preparing", owner_pid=999999)

                # 1. Reconcile inspects read-only, marks uncertain, reports orphan without silently killing it
                rec = swarm_builds.reconcile_swarm(store, swarm_id, client=client)
                self.assertEqual(rec["state"], "uncertain")
                self.assertEqual(rec["accounting"].get("orphaned_sandboxes"), [orphan])
                self.assertIn(orphan, rec["reason"])
                self.assertFalse(srv.state.sandboxes[orphan]["stopped"])

                # 2. Explicit cancel cleans up reconciled live orphans even after terminal uncertain state
                cleaned = swarm_builds.cancel_swarm(store, swarm_id, client=client)
                self.assertEqual(cleaned["state"], "uncertain")
                self.assertEqual(cleaned["accounting"].get("orphaned_sandboxes"), [])
                self.assertEqual(
                    cleaned["accounting"].get("orphaned_sandboxes_stopped"), [orphan]
                )
                self.assertTrue(srv.state.sandboxes[orphan]["stopped"])
            finally:
                store.close()

    def test_mode2_fix_poll_deadline_marks_uncertain_without_hanging(self):
        from unittest import mock

        with MockSandboxServer(enable_snapshots=False, enable_repo_caches=False) as srv:
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            orig_get = client.get_managed_swarm

            def always_running(mid):
                data = orig_get(mid)
                data["status"] = "running"
                return data

            client.get_managed_swarm = always_running
            store = SwarmStore(self.state_dir)
            try:
                fix_id = swarm_builds.create_fix_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        task="Fix compile error",
                        verify_command="cargo check",
                        budget_usd=1.0,
                        timeout_seconds=60,
                    ),
                )
                ticks = iter([0.0, 1000.0, 1000.0, 1000.0])
                with mock.patch.object(
                    swarm_builds.time,
                    "monotonic",
                    side_effect=lambda: next(ticks, 1000.0),
                ):
                    swarm_builds.control(
                        fix_id,
                        client=client,
                        poll_interval=0.01,
                        state_root=self.state_dir,
                    )
                res = store.get_swarm(fix_id)
                self.assertEqual(res["state"], "uncertain")
                self.assertIn("Controller wait deadline exceeded", res["reason"])
                self.assertTrue(
                    all(sb["stopped"] for sb in srv.state.sandboxes.values())
                )
            finally:
                store.close()

    def test_auto_nextest_and_sccache_detection_and_opt_out(self):
        captured = []

        def cargo_handler(ws, cmd, env):
            captured.append((list(cmd), dict(env)))
            out = (
                "        PASS [   0.005s] core::lib works\n"
                "     Summary [   0.010s] 1 tests run: 1 passed, 0 skipped\n"
                if cmd[:2] == ["cargo", "nextest"]
                else "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n"
            )
            return 0, out, ""

        with MockSandboxServer(
            enable_snapshots=False,
            enable_repo_caches=False,
            cargo_handler=cargo_handler,
        ) as srv:
            client = SandboxClient(base_url=srv.url, api_key="sk-mock-stateset")
            orig_execute = client.execute

            def execute_with_tools(sb_id, command, **kwargs):
                res = orig_execute(sb_id, command, **kwargs)
                res["stdout"] = (
                    res.get("stdout") or ""
                ) + "\nBUILDR_HAS_NEXTEST=1\nBUILDR_HAS_SCCACHE=1\n"
                return res

            client.execute = execute_with_tools
            store = SwarmStore(self.state_dir)
            try:
                # 1. auto nextest + auto sccache upgrades test runner & sets sccache env
                sw1 = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        action="test",
                        packages=["core"],
                        cache_mode="none",
                        test_runner="auto",
                        sccache="auto",
                    ),
                )
                swarm_builds.control(
                    sw1, client=client, poll_interval=0.02, state_root=self.state_dir
                )
                row1 = store.get_swarm(sw1)
                self.assertEqual(row1["state"], "succeeded")
                self.assertEqual(captured[-1][0][:3], ["cargo", "nextest", "run"])
                self.assertEqual(captured[-1][1].get("RUSTC_WRAPPER"), "sccache")
                self.assertEqual(
                    captured[-1][1].get("SCCACHE_DIR"), "/workspace/.cache/sccache"
                )
                self.assertEqual(captured[-1][1].get("CARGO_INCREMENTAL"), "0")
                self.assertEqual(row1["accounting"].get("test_runner_used"), "nextest")
                self.assertTrue(row1["accounting"].get("sccache_enabled"))
                rendered = "\n".join(swarm_builds.format_swarm_lines(row1))
                self.assertIn(
                    "Toolchain: test_runner=nextest | sccache=enabled", rendered
                )

                # 2. explicit cargo + sccache=off keeps cargo test and omits RUSTC_WRAPPER
                sw2 = swarm_builds.create_build_swarm(
                    store,
                    dict(
                        cwd=str(self.repo),
                        action="test",
                        packages=["core"],
                        cache_mode="none",
                        test_runner="cargo",
                        sccache="off",
                    ),
                )
                swarm_builds.control(
                    sw2, client=client, poll_interval=0.02, state_root=self.state_dir
                )
                row2 = store.get_swarm(sw2)
                self.assertEqual(row2["state"], "succeeded")
                self.assertEqual(captured[-1][0][:2], ["cargo", "test"])
                self.assertNotIn("RUSTC_WRAPPER", captured[-1][1])
                self.assertEqual(captured[-1][1].get("CARGO_INCREMENTAL"), "1")
                self.assertFalse(row2["accounting"].get("sccache_enabled", False))
            finally:
                store.close()

    def test_doctor_and_tui_pool_overview_are_read_only_and_graceful(self):
        from agent_builds import tui_data
        from unittest import mock

        with MockSandboxServer() as srv:
            report = swarm_builds.doctor(
                cwd=str(self.repo), base_url=srv.url, api_key="sk-mock-stateset"
            )
            self.assertEqual(report["errors"], [])
            self.assertIsInstance(report["warm_pool"], dict)
            lines = swarm_builds.format_pool_overview_lines(report["warm_pool"])
            self.assertTrue(any("3 ready, 1 creating" in line for line in lines))
            self.assertTrue(any("hits=7 misses=3 (70%)" in line for line in lines))
            self.assertTrue(any("2vCPU/4Gi 1/2" in line for line in lines))

            # Older controller without /pool/overview stays non-fatal in doctor
            srv.state.pool_overview = None
            report_404 = swarm_builds.doctor(
                cwd=str(self.repo), base_url=srv.url, api_key="sk-mock-stateset"
            )
            self.assertEqual(report_404["errors"], [])
            self.assertIsNone(report_404["warm_pool"])

        # Disabled warm pool formats cleanly
        self.assertEqual(
            swarm_builds.format_pool_overview_lines({"enabled": False}),
            ["Cloud Warm Pool: disabled"],
        )

        # Unauthenticated TUI swarm_pool read returns None without touching filesystem state
        missing_root = Path(self.temp.name) / "uninitialized-state"
        with mock.patch.dict(os.environ, {"STATESET_API_KEY": ""}, clear=False):
            result = tui_data.tool(missing_root, ("swarm_pool", None))
        self.assertIsNone(result)
        self.assertFalse(missing_root.exists())


if __name__ == "__main__":
    unittest.main()
