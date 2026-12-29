"""TUI Cloud Swarms view (View 16) rendering and read-only safety tests."""

import os
from pathlib import Path
import tempfile
import unittest

from agent_builds import swarm_builds, tui, tui_data
from agent_builds.store import DEFAULTS
from agent_builds.swarm_store import SwarmStore
from agent_builds.tui_views import VIEWS, ViewPicker, footer


class TUISwarmViewTests(unittest.TestCase):
    def setUp(self):
        self._saved_job_id = os.environ.pop("AGENT_BUILDS_JOB_ID", None)
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        if self._saved_job_id is not None:
            os.environ["AGENT_BUILDS_JOB_ID"] = self._saved_job_id
        else:
            os.environ.pop("AGENT_BUILDS_JOB_ID", None)
        self.temp.cleanup()

    def test_view_picker_finds_cloud_swarms_and_footers_fit_all_widths(self):
        picker = ViewPicker(0)
        picker.search("cloud swarm")
        self.assertEqual([v.number for v in picker.matches], [16])
        self.assertEqual(VIEWS[16].name, "Cloud swarms")
        self.assertFalse(VIEWS[16].full)
        self.assertFalse(VIEWS[16].job)
        for width in (20, 40, 65, 100):
            for compact in (False, True):
                text = footer(16, width, compact=compact)
                self.assertLessEqual(len(text), width - 1)
                self.assertIn("V", text)
                self.assertIn("q", text)

    def test_tui_tool_read_swarms_is_read_only_on_missing_state(self):
        missing = self.root / "absent-state"
        rows = tui_data.tool(missing, ("swarms", None))
        self.assertEqual(rows, [])
        self.assertFalse(missing.exists())

    def test_compact_lines_render_cloud_swarms_in_narrow_split_panes(self):
        repo = self.root / "demo-crate"
        (repo / "src").mkdir(parents=True)
        (repo / "Cargo.toml").write_text(
            '[package]\nname = "demo-crate"\nversion = "0.1.0"\n', encoding="utf-8"
        )
        (repo / "src" / "lib.rs").write_text("pub fn ok() {}\n", encoding="utf-8")
        sw_store = SwarmStore(self.root / "state")
        try:
            sid = swarm_builds.create_build_swarm(
                sw_store, dict(cwd=str(repo), action="check")
            )
            rows = tui_data.tool(self.root / "state", ("swarms", None))
            self.assertEqual(len(rows), 1)
            lines = tui.compact_lines(
                [], 0, [], 0, 16, DEFAULTS, 12, 30, swarms=rows, swarm_index=0
            )
            joined = "\n".join(lines)
            self.assertIn(sid, joined)
            self.assertIn("0 local CPU/RAM slots", joined)
            empty_lines = tui.compact_lines(
                [], 0, [], 0, 16, DEFAULTS, 10, 24, swarms=[], swarm_index=0
            )
            self.assertIn("No cloud swarms", "\n".join(empty_lines))
        finally:
            sw_store.close()

    def test_format_swarm_lines_surfaces_session_budget_image_and_orphan_alerts(self):
        sample = dict(
            id="abc123def456",
            name="fix-demo",
            mode="fix",
            cwd="/tmp/demo",
            state="uncertain",
            elapsed_seconds=12.4,
            worker_total=1,
            worker_counts=dict(
                succeeded=0,
                failed=0,
                running=0,
                provisioning=0,
                syncing=0,
                pending=0,
                uncertain=1,
            ),
            managed_swarm_id="swarm_xyz",
            reason="Controller wait deadline exceeded",
            cache_info=dict(
                strategy="ephemeral",
                cache_hit=False,
                fallback_notes=["Provisioned 1/2 ephemeral workers; continuing"],
            ),
            accounting=dict(
                cloud_vcpus_per_worker="4",
                cloud_memory_per_worker="8Gi",
                sync_mode="archive",
                sync_bytes=1024,
                session_id="11111111-1111-5111-8111-111111111111",
                cloud_image="stateset/sandbox-rust:latest",
                budget=dict(
                    max_usd=2.0, spent_usd=0.1234, spent_tokens=4500, exceeded=False
                ),
                orphaned_sandboxes=["sb-orphan-1"],
                orphaned_sandboxes_stopped=["sb-swept-2"],
            ),
            workers=[],
            artifacts=[],
            patches=[],
        )
        rendered = "\n".join(swarm_builds.format_swarm_lines(sample))
        self.assertIn("Session ID: 11111111-1111-5111-8111-111111111111", rendered)
        self.assertIn("Cloud Image: stateset/sandbox-rust:latest", rendered)
        self.assertIn("Budget: $0.1234 / $2.00 | 4500 tokens", rendered)
        self.assertIn("Orphaned cloud sandboxes (ACTIVE): sb-orphan-1", rendered)
        self.assertIn("buildr swarm cancel abc123def456", rendered)
        self.assertIn("Orphaned cloud sandboxes stopped: 1", rendered)
        self.assertIn("Provisioned 1/2 ephemeral workers", rendered)

    def test_pool_overview_lines_render_live_and_empty_states(self):
        self.assertEqual(swarm_builds.format_pool_overview_lines(None), [])
        self.assertEqual(
            swarm_builds.format_pool_overview_lines({"enabled": False}),
            ["Cloud Warm Pool: disabled"],
        )
        lines = swarm_builds.format_pool_overview_lines(
            dict(
                enabled=True,
                summary=dict(total=3, ready=3, creating=0, claimed=0),
                profiles=[
                    dict(cpus="2", memory="4Gi", ready=1, target=2),
                    dict(cpus="4", memory="8Gi", ready=0, target=0),
                ],
                metrics=dict(totalHits=4, totalMisses=1, hitRate=0.8),
            )
        )
        joined = "\n".join(lines)
        self.assertIn(
            "3 ready, 0 creating, 0 claimed (3 total across 2 profiles)", joined
        )
        self.assertIn("hits=4 misses=1 (80%)", joined)
        self.assertIn("2vCPU/4Gi 1/2, 4vCPU/8Gi 0/0", joined)

    def test_format_swarm_lines_renders_coding_wave_gate_per_worker_rust_and_fleet(
        self,
    ):
        self.assertEqual(tui.resolve_initial_view("swarms"), 16)
        self.assertEqual(tui.resolve_initial_view("cloud"), 16)
        code_sample = dict(
            id="code12345678",
            name="code-feature-ship-demo",
            mode="code",
            cwd="/tmp/demo",
            state="running",
            elapsed_seconds=5.5,
            worker_total=2,
            worker_counts=dict(
                succeeded=1,
                failed=0,
                running=1,
                provisioning=0,
                syncing=0,
                pending=0,
                uncertain=0,
            ),
            managed_swarm_id="swm_abc123",
            reason="",
            cache_info={},
            accounting=dict(
                cloud_vcpus_per_worker="4",
                cloud_memory_per_worker="8Gi",
                preset="feature-ship",
                provider="claude-code",
                sync_mode="archive",
                sync_bytes=2048,
                forked=True,
                base_snapshot_id="workspace-snapshot-abcd1234",
                awaiting_approval=True,
                rust_verification=dict(
                    strategy="per_worker",
                    state="failed",
                    patches_verified=1,
                    patches_total=2,
                    per_worker={
                        "task-1": dict(state="succeeded", verified=True),
                        "task-2": dict(state="failed", verified=False),
                    },
                ),
            ),
            workers=[],
            artifacts=[],
            patches=[
                dict(
                    worker_id="task-1",
                    local_path="/tmp/task-1.patch",
                    bytes=120,
                    sha256="abcdef0123456789",
                )
            ],
        )
        rendered = "\n".join(swarm_builds.format_swarm_lines(code_sample))
        self.assertIn(
            "Sync: archive (2048 B uploaded) | CSI CoW workspace-snapshot-abcd1234",
            rendered,
        )
        self.assertIn(
            "Coding Swarm: preset=feature-ship | provider=claude-code", rendered
        )
        self.assertIn(
            "Wave Gate: AWAITING APPROVAL (run `buildr swarm approve code12345678`)",
            rendered,
        )
        self.assertIn(
            "Rust Verification (per_worker): 1/2 verified (failed) [task-1=succeeded, task-2=failed]",
            rendered,
        )
        self.assertIn("buildr swarm patches code12345678 --check", rendered)

        fleet_sample = dict(
            id="f1ee71234567",
            name="fleet-2repos",
            mode="fleet",
            cwd="/tmp/repo-a",
            state="succeeded",
            elapsed_seconds=18.2,
            worker_total=2,
            worker_counts=dict(
                succeeded=2,
                failed=0,
                running=0,
                provisioning=0,
                syncing=0,
                pending=0,
                uncertain=0,
            ),
            reason="",
            cache_info={},
            accounting=dict(
                cloud_vcpus_per_worker="4",
                cloud_memory_per_worker="8Gi",
                fleet_summary=dict(
                    total_repos=2, succeeded=2, failed=0, total_patches=3
                ),
            ),
            workers=[],
            artifacts=[],
            patches=[],
        )
        fleet_text = "\n".join(swarm_builds.format_swarm_lines(fleet_sample))
        self.assertIn(
            "Fleet: 2 repo(s) (2 ok, 0 fail, 3 patches collected)", fleet_text
        )


if __name__ == "__main__":
    unittest.main()
