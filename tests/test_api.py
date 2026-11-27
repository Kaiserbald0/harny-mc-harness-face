"""Offline tests for the POST /api/runs endpoint in api/main.py.

The DB reader and the harness subprocess spawn are mocked; nothing is
spawned and nothing touches trace.db.
Run from the repo root:  PYTHONPATH=. .venv/bin/python tests/test_api.py
"""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException
from pydantic import ValidationError

import api.main as api_main
from api.main import NewRunRequest


class CreateRunEndpointTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        root_patcher = mock.patch.object(api_main, "_REPO_ROOT", self.root)
        root_patcher.start()
        self.addCleanup(root_patcher.stop)

        self.active: list[str] = []
        reader = SimpleNamespace(
            execute=lambda *a, **k: SimpleNamespace(
                fetchall=lambda: [(run_id,) for run_id in self.active]
            ),
            close=lambda: None,
        )
        reader_patcher = mock.patch.object(api_main, "get_reader", lambda: reader)
        reader_patcher.start()
        self.addCleanup(reader_patcher.stop)
        self.popen = mock.patch.object(api_main.subprocess, "Popen").start()
        self.addCleanup(self.popen.stop)

    def test_happy_path_spawns_harness_with_spec_and_mode(self):
        result = api_main.create_run(NewRunRequest(spec="Build a /health API", mode="all"))

        self.assertEqual(result["status"], "running")
        run_id = result["run_id"]
        request_dir = self.root / "artifacts" / "requests" / run_id
        self.assertEqual((request_dir / "spec.md").read_text(), "Build a /health API")
        self.assertTrue((request_dir / "run.log").exists())

        self.popen.assert_called_once()
        cmd = self.popen.call_args.args[0]
        self.assertIn("--mode", cmd)
        self.assertIn("all", cmd)
        self.assertIn("--run-id", cmd)
        self.assertIn(run_id, cmd)
        spec_flag = cmd.index("--spec-file")
        self.assertEqual(cmd[spec_flag + 1], str(request_dir / "spec.md"))
        self.assertEqual(self.popen.call_args.kwargs["cwd"], self.root)
        self.assertTrue(self.popen.call_args.kwargs["start_new_session"])

    def test_plan_mode_is_passed_through(self):
        result = api_main.create_run(NewRunRequest(spec="spec", mode="plan"))

        cmd = self.popen.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--mode") + 1], "plan")
        self.assertTrue((self.root / "artifacts" / "requests" / result["run_id"]).is_dir())

    def test_active_run_is_rejected_with_409(self):
        self.active.append("some-run-id")

        with self.assertRaises(HTTPException) as cm:
            api_main.create_run(NewRunRequest(spec="spec", mode="all"))
        self.assertEqual(cm.exception.status_code, 409)
        self.popen.assert_not_called()

    def test_code_mode_spawns_with_from_run_and_no_spec_file(self):
        plan_dir = self.root / "artifacts" / "src-run"
        plan_dir.mkdir(parents=True)
        (plan_dir / "plan.md").write_text("1. do the thing")

        result = api_main.create_run(NewRunRequest(mode="code", from_run="src-run"))

        cmd = self.popen.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--mode") + 1], "code")
        self.assertEqual(cmd[cmd.index("--from-run") + 1], "src-run")
        self.assertIn(result["run_id"], cmd)
        self.assertNotIn("--spec-file", cmd)

    def test_code_mode_without_saved_plan_is_404(self):
        with self.assertRaises(HTTPException) as cm:
            api_main.create_run(NewRunRequest(mode="code", from_run="ghost-run"))
        self.assertEqual(cm.exception.status_code, 404)
        self.popen.assert_not_called()


class NewRunRequestValidationTests(unittest.TestCase):
    def test_code_mode_requires_from_run(self):
        with self.assertRaises(ValidationError):
            NewRunRequest(mode="code")

    def test_code_mode_does_not_require_spec(self):
        req = NewRunRequest(mode="code", from_run="some-run")
        self.assertIsNone(req.spec)

    def test_plan_and_all_require_a_spec(self):
        with self.assertRaises(ValidationError):
            NewRunRequest(mode="plan")
        with self.assertRaises(ValidationError):
            NewRunRequest(mode="all", spec="   ")

    def test_plan_and_all_accept_a_spec(self):
        self.assertEqual(NewRunRequest(spec="s").mode, "all")
        self.assertEqual(NewRunRequest(spec="s", mode="plan").mode, "plan")


class RunPlanEndpointTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        root_patcher = mock.patch.object(api_main, "_REPO_ROOT", self.root)
        root_patcher.start()
        self.addCleanup(root_patcher.stop)

    def test_saved_plan_is_returned(self):
        plan_dir = self.root / "artifacts" / "run-1"
        plan_dir.mkdir(parents=True)
        (plan_dir / "plan.md").write_text("1. do the thing")

        result = api_main.get_run_plan("run-1")

        self.assertEqual(result["run_id"], "run-1")
        self.assertEqual(result["plan"], "1. do the thing")

    def test_missing_plan_is_404(self):
        with self.assertRaises(HTTPException) as cm:
            api_main.get_run_plan("no-such-run")
        self.assertEqual(cm.exception.status_code, 404)

    def test_path_escape_is_404(self):
        with self.assertRaises(HTTPException) as cm:
            api_main.get_run_plan("../../etc")
        self.assertEqual(cm.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
