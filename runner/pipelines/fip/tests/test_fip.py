import json
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from contraqctor.qc.results import RESULTS_FILE, RESULTS_FOLDER, read_results, write_results
from qc_fip import run_qc

from qc_runner.discover import SessionRow
from qc_runner.process import ChildSetupError, process_session


class FipPipelineTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.session = self.root / "session"
        self.output = self.root / "output"

    def record(self, name, end):
        recording = self.session / "fib" / name
        events = recording / "SoftwareEvents"
        events.mkdir(parents=True)
        for label, minute in [("Start", 0), ("End", end)]:
            event = {"data": f"2026-01-01T00:{minute:02}:00+00:00"}
            (events / f"{label}SessionTime.json").write_text(json.dumps(event), encoding="utf-8")
        return recording

    def process(self):
        row = SessionRow("session", str(self.session), "session", None, None)
        return process_session(
            row, pipeline="fip", session_path=self.session, output_root=str(self.output), timeout_s=45
        )

    def test_imports_only_longest_and_keeps_original_timestamp(self):
        shorter = self.record("fip_a", 1)
        selected = self.record("fip_b", 4)
        for recording in (shorter, selected):
            source = self.session / "fib" / RESULTS_FOLDER / recording.name
            write_results({}, source)
            results = read_results(source)
            results.created = datetime(2026, 1, 1, tzinfo=UTC)
            (source / RESULTS_FILE).write_text(results.model_dump_json(), encoding="utf-8")

        result = self.process()
        self.assertEqual(result.results.created, datetime(2026, 1, 1, tzinfo=UTC))
        selection = json.loads((self.output / "session" / "fip-recording.json").read_bytes())
        self.assertEqual(selection, {"recording": selected.name, "duration_seconds": 240, "imported": True})

    def test_recomputes_only_selected_recording_using_camera_fallback(self):
        self.record("fip_b", 2)
        tied = self.session / "fib" / "fip_a"
        tied.mkdir()
        (tied / "camera_red_metadata.csv").write_text(
            "CpuTime\n2026-01-01T00:00:00Z\n2026-01-01T00:02:00Z\n", encoding="utf-8"
        )
        with patch("qc_fip.DataQcCli") as qc:
            qc.return_value.cli_cmd.side_effect = lambda: write_results({}, self.output)
            run_qc(self.session, self.output)
        qc.assert_called_once_with(data_path=tied, output_path=self.output)

    def test_does_not_cache_partial_upload_as_qc_error(self):
        self.record("fip_a", 4)
        (self.session / "fib" / "fip_b").mkdir()
        with self.assertRaisesRegex(ChildSetupError, "No usable FIP timestamps"):
            self.process()
        self.assertFalse((self.output / "session").exists())
