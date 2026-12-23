import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("ci_watch", SCRIPTS / "ci-watch.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

FAILURE = {"databaseId": 1, "attempt": 3, "headSha": "a", "url": "u", "createdAt": "2026-12-23T00:00:00Z"}


class RoutingTests(unittest.TestCase):
    def route(self, enabled=True, attempt=3, no_runner=True, error=None):
        with patch.object(watch, "deliver") as deliver, patch.object(watch, "log"), \
                patch.object(watch, "no_runner", return_value=no_runner), \
                patch.object(watch, "build", side_effect=error) as build:
            watch.handle({"local_builds": enabled, "thread_id": None}, dict(FAILURE, attempt=attempt))
        return build.called, deliver.call_args

    def test_builds_here_only_after_last_attempt_without_runner(self):
        self.assertEqual(self.route(), (True, None))
        for case in ({"enabled": False}, {"attempt": 2}, {"no_runner": False}):
            built, delivered = self.route(**case)
            self.assertFalse(built, case)
            self.assertEqual(len(delivered.args), 2, case)  # The usual prompt.

    def test_stopped_build_is_reported(self):
        for error in (RuntimeError("not on main"), subprocess.CalledProcessError(1, ["update.py"])):
            built, delivered = self.route(error=error)
            self.assertTrue(built)
            self.assertIn(str(error), delivered.args[2])


class BuildGuardTests(unittest.TestCase):
    def build(self, branch="main", dirty="", runs=(), head="base", origin="base"):
        answers = {"branch": branch, "status": dirty, "fetch": "", "merge": ""}

        def git(*args):
            if args[0] == "rev-parse":
                return head if args[1] == "HEAD" else origin
            return answers[args[0]]

        with patch.object(watch, "git", side_effect=git), patch.object(watch, "stream") as stream, \
                patch.object(watch, "run", return_value=json.dumps(list(runs))):
            try:
                watch.build()
            finally:
                stream.assert_not_called()

    def test_unready_checkout_never_builds(self):
        cases = (
            ({"branch": "topic"}, "not on main"),
            ({"dirty": " M README.md"}, "uncommitted"),
            ({"runs": [{"databaseId": 7, "status": "queued"}]}, "still active"),
            ({"head": "mine"}, "unpushed"),
        )
        for arguments, message in cases:
            with self.subTest(message), self.assertRaisesRegex(RuntimeError, message):
                self.build(**arguments)


if __name__ == "__main__":
    unittest.main()
