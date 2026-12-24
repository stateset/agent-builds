"""Tests for Rust Cargo workspace discovery, DAG sharding, delta sync and diagnostics."""

import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

from agent_builds import rust_workspace as rw


def _git(cwd, *args):
    subprocess.run(
        ["git", "-C", str(cwd)] + list(args),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


class RustWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def _make_workspace(self):
        (self.root / "Cargo.toml").write_text(
            "# root workspace manifest\n"
            "[workspace]\n"
            'resolver = "2"\n'
            "members = [\n"
            '    "crates/*",\n'
            "]\n"
            'exclude = ["crates/ignored"]\n',
            encoding="utf-8",
        )
        (self.root / "Cargo.lock").write_text(
            "# lock v1\nversion = 3\n", encoding="utf-8"
        )
        for name, deps in (
            ("core", ""),
            ("api", 'my_core = { path = "../core", package = "core" }\n'),
            ("cli", 'api = { path = "../api" }\ncore = { path = "../core" }\n'),
            ("ignored", ""),
        ):
            cdir = self.root / "crates" / name
            (cdir / "src").mkdir(parents=True)
            (cdir / "Cargo.toml").write_text(
                '[package]\nname = "{}"\nversion = "0.1.0"\nedition = "2021"\n\n[dependencies]\n{}'.format(
                    name, deps
                ),
                encoding="utf-8",
            )
            (cdir / "src" / ("main.rs" if name == "cli" else "lib.rs")).write_text(
                "pub fn hello() -> i32 { 42 }\n", encoding="utf-8"
            )
        # Simulated target/ bloat that must NEVER be packed
        (self.root / "target" / "debug").mkdir(parents=True)
        (self.root / "target" / "debug" / "huge.rlib").write_bytes(b"X" * 4096)

    def test_discover_workspace_members_excludes_deps_and_lockfile_hash(self):
        self._make_workspace()
        ws = rw.discover_workspace(self.root)
        self.assertTrue(ws["is_workspace"])
        self.assertTrue(ws["has_lockfile"])
        self.assertEqual([p["name"] for p in ws["packages"]], ["api", "cli", "core"])
        by_name = {p["name"]: p for p in ws["packages"]}
        self.assertEqual(by_name["core"]["internal_deps"], [])
        self.assertEqual(by_name["api"]["internal_deps"], ["core"])
        self.assertEqual(by_name["cli"]["internal_deps"], ["api", "core"])
        self.assertTrue(by_name["cli"]["has_bin"])
        self.assertTrue(by_name["core"]["has_lib"])

        h1 = ws["lockfile_hash"]
        # Source edits do not invalidate lockfile hash
        (self.root / "crates" / "core" / "src" / "lib.rs").write_text(
            "pub fn hello() -> i32 { 99 }\n"
        )
        self.assertEqual(rw.discover_workspace(self.root)["lockfile_hash"], h1)
        # Lockfile change DOES invalidate hash
        (self.root / "Cargo.lock").write_text("# lock v2\nversion = 3\n")
        self.assertNotEqual(rw.discover_workspace(self.root)["lockfile_hash"], h1)

    def test_plan_rust_swarm_sharding_verify_and_dag_validation(self):
        self._make_workspace()
        # 3 crates, max_workers=4 -> 1 worker per crate
        plan = rw.plan_rust_swarm(self.root, action="test", max_workers=4)
        self.assertEqual(plan["dag"]["total_workers"], 3)
        self.assertEqual(plan["dag"]["recommended_pool_size"], 3)
        self.assertTrue(all("--locked" in w["command"] for w in plan["dag"]["workers"]))

        # 3 crates, max_workers=2 -> bin-packed into 2 shards
        sharded = rw.plan_rust_swarm(
            self.root, action="build", max_workers=2, release=True
        )
        self.assertEqual(sharded["dag"]["total_workers"], 2)
        self.assertTrue(
            all("--release" in w["command"] for w in sharded["dag"]["workers"])
        )

        # verify action with max_workers=4 -> clippy + parallel crate test workers
        verify = rw.plan_rust_swarm(self.root, action="verify", max_workers=4)
        ids = [w["id"] for w in verify["dag"]["workers"]]
        self.assertIn("cargo-clippy", ids)
        self.assertEqual(len(ids), 4)

        # Unknown package rejected cleanly
        with self.assertRaisesRegex(ValueError, "Unknown Cargo package"):
            rw.plan_rust_swarm(self.root, action="test", packages=["nonexistent"])

        # Cycle and unsafe artifact rejected
        with self.assertRaisesRegex(ValueError, "cycle"):
            rw.analyze_worker_dag(
                [
                    dict(id="a", command=["cargo", "check"], depends_on=["b"]),
                    dict(id="b", command=["cargo", "check"], depends_on=["a"]),
                ]
            )
        with self.assertRaisesRegex(ValueError, "relative path"):
            rw.analyze_worker_dag(
                [
                    dict(id="a", command=["cargo", "build"], artifacts=["../escape"]),
                ]
            )

    def test_pack_workspace_archive_excludes_target_and_escaping_symlinks(self):
        self._make_workspace()
        outside = tempfile.NamedTemporaryFile(delete=False)
        try:
            outside.write(b"secret")
            outside.close()
            os.symlink(outside.name, str(self.root / "escape.txt"))
            packed = rw.pack_workspace_archive(self.root)
            with tarfile.open(
                fileobj=io.BytesIO(packed["archive_bytes"]), mode="r:gz"
            ) as tar:
                names = tar.getnames()
            self.assertIn("Cargo.toml", names)
            self.assertIn("crates/core/src/lib.rs", names)
            self.assertFalse(any(n.startswith("target/") for n in names))
            self.assertNotIn("escape.txt", names)
        finally:
            os.unlink(outside.name)

    def test_pack_git_delta_tracks_modified_added_deleted_and_binary_files(self):
        self._make_workspace()
        (self.root / ".gitignore").write_text("target/\n*.tmp\n", encoding="utf-8")
        _git(self.root, "init", "-q")
        _git(self.root, "config", "user.email", "test@example.com")
        _git(self.root, "config", "user.name", "Test User")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-q", "-m", "base")
        base = subprocess.check_output(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True
        ).strip()

        # Modify a tracked file, delete another, add a new source + binary file + ignored file
        (self.root / "crates" / "core" / "src" / "lib.rs").write_text(
            "pub fn hello() -> i32 { 7 }\n"
        )
        (self.root / "crates" / "api" / "src" / "lib.rs").unlink()
        (self.root / "crates" / "core" / "src" / "extra.rs").write_text(
            "pub const X: u8 = 1;\n"
        )
        (self.root / "crates" / "core" / "fixture.bin").write_bytes(b"\x00\x01\x02\xff")
        (self.root / "ignored.tmp").write_text("skip me")

        delta = rw.pack_git_delta(self.root, base)
        self.assertTrue(delta["can_delta"])
        self.assertEqual(delta["deleted_files"], ["crates/api/src/lib.rs"])
        self.assertIn("crates/core/src/lib.rs", delta["changed_files"])
        self.assertIn("crates/core/src/extra.rs", delta["changed_files"])
        self.assertIn("crates/core/fixture.bin", delta["changed_files"])
        self.assertNotIn("ignored.tmp", delta["changed_files"])
        self.assertNotIn("Cargo.lock", delta["changed_files"])
        with tarfile.open(
            fileobj=io.BytesIO(delta["archive_bytes"]), mode="r:gz"
        ) as tar:
            names = set(tar.getnames())
        self.assertEqual(
            names,
            {
                "crates/core/src/lib.rs",
                "crates/core/src/extra.rs",
                "crates/core/fixture.bin",
            },
        )

        # Unknown base commit gracefully reports can_delta=False
        missing = rw.pack_git_delta(self.root, "deadbeef" * 5)
        self.assertFalse(missing["can_delta"])

    def test_parse_rust_diagnostics_compiler_and_test_output(self):
        sample = (
            "   Compiling core v0.1.0 (/workspace/crates/core)\n"
            "warning: unused variable: `x`\n"
            " --> crates/core/src/lib.rs:3:9\n"
            "error[E0308]: mismatched types\n"
            " --> crates/core/src/lib.rs:5:5\n"
            "error: could not compile `core` (lib) due to 1 previous error; 1 warning emitted\n"
            "test auth::token_expired ... FAILED\n"
            "test auth::token_valid ... ok\n"
            "test result: FAILED. 12 passed; 1 failed; 2 ignored; 0 measured; 0 filtered out\n"
        )
        diag = rw.parse_rust_diagnostics(sample)
        self.assertEqual(diag["error_count"], 1)
        self.assertEqual(diag["warning_count"], 1)
        self.assertEqual(diag["errors"][0]["code"], "E0308")
        self.assertEqual(diag["errors"][0]["location"], "crates/core/src/lib.rs:5:5")
        self.assertEqual(diag["passed_tests"], 12)
        self.assertEqual(diag["failed_test_count"], 1)
        self.assertEqual(diag["ignored_tests"], 2)
        self.assertEqual(diag["failed_tests"], ["auth::token_expired"])
        self.assertIn("E0308", diag["summary"])
        self.assertIn("12 passed", diag["summary"])

    def test_normalize_git_remote_https_strips_credentials(self):
        self.assertEqual(
            rw.normalize_git_remote_https("git@github.com:stateset/agent-builds.git"),
            "https://github.com/stateset/agent-builds",
        )
        self.assertEqual(
            rw.normalize_git_remote_https(
                "https://ghp_secret@github.com/stateset/agent-builds.git"
            ),
            "https://github.com/stateset/agent-builds",
        )
        self.assertIsNone(rw.normalize_git_remote_https("/local/bare/repo.git"))

    def test_subdirectory_rust_workspace_archive_and_git_delta_are_relative_to_cwd(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp) / "monorepo"
            rust_dir = repo_root / "rust"
            (rust_dir / "src").mkdir(parents=True)
            (repo_root / ".gitignore").write_text("*.generated\n", encoding="utf-8")
            (repo_root / "README.md").write_text("root readme\n", encoding="utf-8")
            (rust_dir / "Cargo.toml").write_text(
                '[package]\nname = "sub"\nversion = "0.1.0"\n', encoding="utf-8"
            )
            (rust_dir / "src" / "lib.rs").write_text(
                "pub fn v() -> i32 { 1 }\n", encoding="utf-8"
            )
            (rust_dir / "src" / "old.rs").write_text(
                "pub fn old() {}\n", encoding="utf-8"
            )
            (rust_dir / "ignored.generated").write_text("ignore me\n", encoding="utf-8")
            _git(repo_root, "init", "-q")
            _git(repo_root, "config", "user.email", "dev@example.com")
            _git(repo_root, "config", "user.name", "Dev")
            _git(repo_root, "add", "-A")
            _git(repo_root, "commit", "-q", "-m", "init monorepo")
            base = subprocess.check_output(
                ["git", "-C", str(repo_root), "rev-parse", "HEAD"], text=True
            ).strip()

            # Clean archive respects parent .gitignore and stays relative to rust_dir
            files = rw.collect_workspace_files(rust_dir)
            self.assertEqual(files, ["Cargo.toml", "src/lib.rs", "src/old.rs"])

            # Modify root file (outside rust_dir), modify rust file, delete rust file, add untracked rust file
            (repo_root / "README.md").write_text("root edited\n", encoding="utf-8")
            (rust_dir / "src" / "lib.rs").write_text(
                "pub fn v() -> i32 { 2 }\n", encoding="utf-8"
            )
            (rust_dir / "src" / "old.rs").unlink()
            (rust_dir / "src" / "new.rs").write_text(
                "pub fn n() {}\n", encoding="utf-8"
            )

            delta = rw.pack_git_delta(rust_dir, base)
            self.assertTrue(delta["can_delta"])
            self.assertEqual(delta["changed_files"], ["src/lib.rs", "src/new.rs"])
            self.assertEqual(delta["deleted_files"], ["src/old.rs"])

    def test_buildrignore_filters_archive_git_delta_and_non_git_workspaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "monorepo"
            (repo / "src").mkdir(parents=True)
            (repo / "docs" / "guides").mkdir(parents=True)
            (repo / "bindings" / "python").mkdir(parents=True)
            (repo / "assets").mkdir(parents=True)
            (repo / ".buildrignore").write_text(
                "# Skip non-Rust docs, bindings, and large binary assets\n"
                "docs/\n"
                "!docs/keep.md\n"
                "bindings/*\n"
                "*.wasm\n"
                "**/*.bin\n",
                encoding="utf-8",
            )
            (repo / "Cargo.toml").write_text(
                '[package]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8"
            )
            (repo / "src" / "lib.rs").write_text("pub fn v() {}\n", encoding="utf-8")
            (repo / "docs" / "intro.md").write_text("skip\n", encoding="utf-8")
            (repo / "docs" / "guides" / "deep.md").write_text(
                "skip\n", encoding="utf-8"
            )
            (repo / "docs" / "keep.md").write_text("keep\n", encoding="utf-8")
            (repo / "bindings" / "python" / "sdk.py").write_text(
                "skip\n", encoding="utf-8"
            )
            (repo / "assets" / "app.wasm").write_bytes(b"\x00asm")
            (repo / "assets" / "blob.bin").write_bytes(b"\x01\x02")
            (repo / "root.bin").write_bytes(b"\x03\x04")

            # 1. Non-git workspace respects .buildrignore + negation!
            non_git_files = rw.collect_workspace_files(repo)
            self.assertEqual(
                non_git_files,
                [".buildrignore", "Cargo.toml", "docs/keep.md", "src/lib.rs"],
            )

            # 2. Git workspace archive respects .buildrignore even for tracked files
            _git(repo, "init", "-q")
            _git(repo, "config", "user.email", "dev@example.com")
            _git(repo, "config", "user.name", "Dev")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "base")
            base = subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
            ).strip()

            git_files = rw.collect_workspace_files(repo)
            self.assertEqual(
                git_files,
                [".buildrignore", "Cargo.toml", "docs/keep.md", "src/lib.rs"],
            )

            # 3. Git delta filters ignored modifications, untracked ignored files, and ignored deletions
            (repo / "docs" / "intro.md").unlink()
            (repo / "bindings" / "python" / "sdk.py").write_text(
                "edited skip\n", encoding="utf-8"
            )
            (repo / "assets" / "extra.wasm").write_bytes(b"\x00asm2")
            (repo / "docs" / "keep.md").write_text("keep updated\n", encoding="utf-8")
            (repo / "src" / "lib.rs").write_text(
                "pub fn v() -> i32 { 1 }\n", encoding="utf-8"
            )

            delta = rw.pack_git_delta(repo, base)
            self.assertTrue(delta["can_delta"])
            self.assertEqual(delta["changed_files"], ["docs/keep.md", "src/lib.rs"])
            self.assertEqual(delta["deleted_files"], [])

    def test_nextest_planning_and_diagnostics_parsing(self):
        self._make_workspace()
        root = self.root

        plan = rw.plan_rust_swarm(
            root, action="test", max_workers=2, test_runner="nextest"
        )
        self.assertEqual(plan["test_runner"], "nextest")
        for w in plan["dag"]["workers"]:
            self.assertEqual(w["command"][:3], ["cargo", "nextest", "run"])
            self.assertIn("cargo nextest run", w["name"])

        # --doc falls back to cargo test since cargo-nextest does not run doctests
        doc_plan = rw.plan_rust_swarm(
            root,
            action="test",
            max_workers=1,
            cargo_args=["--doc"],
            test_runner="nextest",
        )
        self.assertEqual(
            doc_plan["dag"]["workers"][0]["command"][:2], ["cargo", "test"]
        )

        # verify action uses nextest for test workers while keeping clippy unchanged
        vplan = rw.plan_rust_swarm(
            root, action="verify", max_workers=4, test_runner="nextest"
        )
        by_id = {w["id"]: w for w in vplan["dag"]["workers"]}
        self.assertEqual(by_id["cargo-clippy"]["command"][:2], ["cargo", "clippy"])
        test_workers = [w for wid, w in by_id.items() if wid != "cargo-clippy"]
        self.assertTrue(test_workers)
        for w in test_workers:
            self.assertEqual(w["command"][:3], ["cargo", "nextest", "run"])

        with self.assertRaises(ValueError):
            rw.plan_rust_swarm(root, action="test", test_runner="bogus")

        nx_log = (
            "    Starting 12 tests across 2 binaries\n"
            "        PASS [   0.004s] (1/12) core::math add_ok\n"
            "        FAIL [   0.012s] (2/12) core::math divide_zero\n"
            "     TIMEOUT [   5.001s] app::cli hang_case\n"
            "------------\n"
            "     Summary [   5.120s] 12 tests run: 10 passed (1 flaky), 1 failed, 1 timed out, 2 skipped\n"
        )
        diag = rw.parse_rust_diagnostics(nx_log)
        self.assertEqual(diag["passed_tests"], 10)
        self.assertEqual(diag["failed_test_count"], 2)
        self.assertEqual(diag["ignored_tests"], 2)
        self.assertEqual(
            diag["failed_tests"], ["core::math divide_zero", "app::cli hang_case"]
        )
        self.assertIn("10 passed, 2 failed, 2 ignored", diag["summary"])


if __name__ == "__main__":
    unittest.main()
