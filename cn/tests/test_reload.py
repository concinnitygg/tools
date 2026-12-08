import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cn import verdict
from cn.commands import reload

SOURCE = b"float4 f() {\r\n    return color;\r\n}\n"


class EditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.path = self.dir / "glass.hlsl"
        self.path.write_bytes(SOURCE)
        self.backup = self.dir / "out" / "glass.hlsl.orig"

    def tearDown(self):
        self.tmp.cleanup()

    def edit(self, find="return color;", replace="return color * 2;"):
        return reload.Edit(self.path, find, replace, self.backup)

    def test_an_edit_applies_and_restores_the_file_byte_for_byte(self):
        edit = self.edit()
        edit.apply()
        self.assertEqual(self.path.read_bytes(), SOURCE.replace(b"color;", b"color * 2;"))
        self.assertEqual(self.backup.read_bytes(), SOURCE)
        self.assertIsNone(edit.restore())
        self.assertEqual(self.path.read_bytes(), SOURCE)
        self.assertFalse(self.backup.exists())

    def test_a_file_changed_by_something_else_is_left_and_reported(self):
        edit = self.edit()
        edit.apply()
        self.path.write_bytes(b"theirs")
        for _ in range(2):
            self.assertEqual(edit.restore()[0], verdict.FAIL)
        self.assertEqual(self.path.read_bytes(), b"theirs")
        self.assertEqual(self.backup.read_bytes(), SOURCE)

    def test_a_file_changed_before_the_edit_is_not_overwritten(self):
        edit = self.edit()
        self.path.write_bytes(b"theirs")
        with self.assertRaises(verdict.ToolError):
            edit.apply()
        self.assertEqual(self.path.read_bytes(), b"theirs")
        self.assertFalse(self.backup.exists())
        # Nothing was edited, so there is nothing to restore or report.
        self.assertIsNone(edit.restore())
        self.assertEqual(self.path.read_bytes(), b"theirs")

    def test_bad_input_is_a_precondition(self):
        for find, replace in (("absent", "x"), ("o", "x"), ("return color;", "return color;")):
            with self.assertRaises(verdict.Precondition):
                self.edit(find, replace)
        with self.assertRaises(verdict.Precondition) as caught:
            reload.Edit(self.dir / "missing.hlsl", "a", "b", self.backup)
        self.assertIn(str(self.dir), str(caught.exception))

    def test_a_copy_left_by_a_killed_run_is_honored(self):
        self.backup.parent.mkdir()
        self.backup.write_bytes(b"older")
        with self.assertRaises(verdict.Precondition):
            self.edit()
        self.backup.write_bytes(SOURCE)
        self.edit()
        self.assertFalse(self.backup.exists())


class FakeApi:
    """Answers the session's calls, logging a rebuild per reload, and raises on
    the screenshot named in `fail_on`."""

    def __init__(self, path, fail_on=None):
        self.path = path
        self.fail_on = fail_on
        self.log = ""
        self.seen = []

    def call(self, name, arguments=None):
        if name == "reload-shaders":
            self.seen.append(self.path.read_bytes())
            self.log += reload.REBUILT + "\n"
        if name == "screenshot" and arguments["path"].endswith(f"{self.fail_on}.png"):
            raise verdict.ToolError("screenshot failed")
        return "{}"

    def step(self, frames):
        self.call("session-step", {"frames": frames})


class SessionTests(unittest.TestCase):
    def run_session(self, fail_on=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "glass.hlsl"
        path.write_bytes(SOURCE)
        edit = reload.Edit(path, "return color;", "return color * 2;", Path(tmp.name) / "glass.hlsl.orig")
        api = FakeApi(path, fail_on)
        shots = [Path(tmp.name) / f"w.{tag}.png" for tag in ("before", "still", "edited", "restored")]
        try:
            reload.session(api, edit, shots, lambda: api.log, 1)
        except verdict.ToolError:
            pass
        return path, edit, api

    def test_the_edit_reloads_then_the_restore_does(self):
        path, edit, api = self.run_session()
        self.assertEqual(api.seen, [edit.edited, SOURCE])
        self.assertEqual(path.read_bytes(), SOURCE)

    def test_a_failed_screenshot_restores_the_file_before_anything_reloads_again(self):
        path, edit, api = self.run_session(fail_on="edited")
        self.assertEqual(api.seen, [edit.edited])
        self.assertEqual(path.read_bytes(), SOURCE)


def _reply(body):
    def urlopen(_request, timeout):
        return io.BytesIO(json.dumps(body).encode())

    return urlopen


class ApiTests(unittest.TestCase):
    def test_a_reply_yields_its_text(self):
        api = reload.Api(1, urlopen=_reply({"result": {"content": [{"text": "pong"}]}}))
        self.assertEqual(api.call("ping"), "pong")

    def test_a_tool_error_and_a_protocol_error_are_tool_errors(self):
        for body in (
            {"result": {"isError": True, "content": [{"text": "not available"}]}},
            {"error": {"code": -32601, "message": "no such tool"}},
        ):
            with self.assertRaises(verdict.ToolError) as caught:
                reload.Api(1, urlopen=_reply(body)).call("reload-shaders")
            self.assertIn("reload-shaders", str(caught.exception))


class JudgeTests(unittest.TestCase):
    still = {"rmse": 0.001, "changed": 5, "max": 3}
    shown = {"rmse": 0.05, "changed": 5000, "max": 200}
    apart = {"rmse": 0.05, "changed": 5000, "max": 200}

    def test_a_shown_edit_that_restores_passes(self):
        self.assertEqual(reload.judge(self.still, self.shown, self.still, self.apart), [])

    def test_an_edit_within_the_scenes_own_motion_fails(self):
        moving = {"rmse": 0.04, "changed": 90000, "max": 200}
        [(code, text)] = reload.judge(moving, self.shown, moving, self.apart)
        self.assertEqual(code, verdict.FAIL)
        self.assertIn("does not show", text)

    def test_a_restore_that_does_not_come_back_fails(self):
        [(code, text)] = reload.judge(self.still, self.shown, self.shown, self.apart)
        self.assertEqual(code, verdict.FAIL)
        self.assertIn("restored", text)

    def test_mismatched_sizes_fail(self):
        self.assertEqual(reload.judge(None, None, None, None)[0][0], verdict.FAIL)


class LogTests(unittest.TestCase):
    def test_two_rebuilds_are_clean(self):
        self.assertEqual(reload.log_problems(f"{reload.REBUILT}\n" * 2), [])

    def test_a_failed_or_missing_rebuild_is_a_problem(self):
        failed = f"{reload.REBUILT}\nERROR x: {reload.FAILED}: bad\n"
        [(code, text)] = reload.log_problems(failed)
        self.assertEqual(code, verdict.FAIL)
        self.assertIn("rebuild failed", text)
        [(_, text)] = reload.log_problems(reload.REBUILT)
        self.assertIn("1 rebuilds", text)


class ShutdownTests(unittest.TestCase):
    def test_the_server_hears_from_its_client_before_stdin_closes(self):
        server = (
            "import sys; lines = sys.stdin.read().splitlines();"
            "sys.exit(0 if len(lines) == 1 and 'jsonrpc' in lines[0] else 1)"
        )
        with subprocess.Popen([sys.executable, "-c", server], stdin=subprocess.PIPE) as child:
            self.assertEqual(reload.shutdown(child), [])
        self.assertEqual(child.returncode, 0)


class TreeTests(unittest.TestCase):
    def test_a_binary_under_the_scratch_directory_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp)
            with self.assertRaises(verdict.Precondition):
                reload.require_this_tree(checkout / "tmp" / "cn" / "target" / "debug" / "concinnity", checkout)
            reload.require_this_tree(checkout / "target" / "debug" / "concinnity", checkout)
