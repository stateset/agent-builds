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


if __name__ == "__main__":
    unittest.main()
