"""Unit tests for autopilot. Run with: python3 -m unittest discover -v"""

import contextlib
import datetime
import http.server
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
from unittest import mock

import autopilot


class _StubHTTPHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/fail":
            self.send_response(500)
            self.end_headers()
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        _ = self.rfile.read(length)
        self.send_response(201)
        self.end_headers()
        self.wfile.write(b'{"received": true}')

    def log_message(self, format, *args):
        return  # silence HTTP server stderr in tests


@contextlib.contextmanager
def _local_http_server():
    server = http.server.HTTPServer(("127.0.0.1", 0), _StubHTTPHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class TriggerTests(unittest.TestCase):
    def test_interval_trigger_fires_first_time_and_after_elapsed(self):
        trigger = autopilot.IntervalTrigger(seconds=10)
        self.assertTrue(trigger.due(None, 100))
        self.assertFalse(trigger.due(100, 105))
        self.assertTrue(trigger.due(100, 111))

    def test_daily_trigger_fires_once_after_scheduled_time(self):
        trigger = autopilot.DailyTrigger(hour=9, minute=0)
        today_830 = datetime.datetime(2026, 1, 1, 8, 30).timestamp()
        today_905 = datetime.datetime(2026, 1, 1, 9, 5).timestamp()
        today_910 = datetime.datetime(2026, 1, 1, 9, 10).timestamp()
        tomorrow_905 = datetime.datetime(2026, 1, 2, 9, 5).timestamp()

        self.assertFalse(trigger.due(None, today_830))
        self.assertTrue(trigger.due(None, today_905))
        self.assertFalse(trigger.due(today_905, today_910))
        self.assertTrue(trigger.due(today_905, tomorrow_905))

    def test_daily_trigger_weekday_filter(self):
        # 2026-01-05 is Monday, 2026-01-06 is Tuesday, 2026-01-07 is Wednesday
        trigger = autopilot.build_trigger({"type": "at", "time": "09:00", "days": ["MON", "Wednesday"]})
        mon_830 = datetime.datetime(2026, 1, 5, 8, 30).timestamp()
        mon_905 = datetime.datetime(2026, 1, 5, 9, 5).timestamp()
        tue_905 = datetime.datetime(2026, 1, 6, 9, 5).timestamp()
        wed_905 = datetime.datetime(2026, 1, 7, 9, 5).timestamp()

        self.assertFalse(trigger.due(None, mon_830))
        self.assertTrue(trigger.due(None, mon_905))
        self.assertFalse(trigger.due(mon_905, tue_905))
        self.assertTrue(trigger.due(mon_905, wed_905))

    def test_invalid_weekday_raises(self):
        with self.assertRaises(ValueError):
            autopilot.DailyTrigger(9, 0, days=["funday"])
        with self.assertRaises(ValueError):
            autopilot.DailyTrigger(9, 0, days=[])


class StepExecutionTests(unittest.TestCase):
    def test_dry_run_reports_ok_without_executing(self):
        job = {
            "name": "test-job",
            "trigger": {"type": "interval", "seconds": 1},
            "steps": [{"type": "shell", "command": "false", "retries": 3}],
        }
        records = []
        with mock.patch("autopilot.time.sleep") as sleep_mock:
            record = autopilot.run_job(job, dry_run=True, log_fn=records.append)
        self.assertTrue(record["ok"])
        self.assertTrue(records[0]["dry_run"])
        sleep_mock.assert_not_called()

    def test_failed_step_stops_the_job(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            marker = os.path.join(tmpdir, "should-not-exist")
            job = {
                "name": "test-job",
                "trigger": {"type": "interval", "seconds": 1},
                "steps": [
                    {"type": "shell", "command": "false"},
                    {"type": "shell", "command": f"touch {marker}"},
                ],
            }
            record = autopilot.run_job(job, dry_run=False, log_fn=lambda r: None)
            self.assertFalse(record["ok"])
            self.assertEqual(len(record["steps"]), 1)
            self.assertFalse(os.path.exists(marker))

    def test_continue_on_error_runs_remaining_steps(self):
        job = {
            "name": "cont-job",
            "trigger": {"type": "interval", "seconds": 1},
            "steps": [
                {"type": "shell", "command": "echo warn >&2; exit 2", "continue_on_error": True},
                {"type": "shell", "command": "echo after"},
            ],
        }
        record = autopilot.run_job(job, dry_run=False, log_fn=lambda r: None)
        self.assertTrue(record["ok"])
        self.assertEqual(len(record["steps"]), 2)
        self.assertFalse(record["steps"][0]["ok"])
        self.assertTrue(record["steps"][0]["continue_on_error"])
        self.assertIn("warn", record["steps"][0]["stderr"])
        self.assertTrue(record["steps"][1]["ok"])

    def test_retries_with_exponential_backoff_and_eventual_success(self):
        attempts = {"n": 0}

        def flaky_runner(step, dry_run, env=None):
            attempts["n"] += 1
            if attempts["n"] < 3:
                return {"type": "shell", "command": step["command"], "ok": False, "returncode": 1, "stdout": "", "stderr": ""}
            return {"type": "shell", "command": step["command"], "ok": True, "returncode": 0, "stdout": "ok", "stderr": ""}

        job = {
            "name": "retry-job",
            "trigger": {"type": "interval", "seconds": 1},
            "steps": [{"type": "shell", "command": "flaky", "retries": 3, "retry_delay_s": 0.25}],
        }
        with mock.patch.dict(autopilot.STEP_RUNNERS, {"shell": flaky_runner}):
            with mock.patch("autopilot.time.sleep") as sleep_mock:
                record = autopilot.run_job(job, dry_run=False, log_fn=lambda r: None)

        self.assertTrue(record["ok"])
        self.assertEqual(record["steps"][0]["attempts"], 3)
        self.assertEqual([c.args[0] for c in sleep_mock.call_args_list], [0.25, 0.5])

    def test_retries_exhausted_fails(self):
        job = {
            "name": "retry-fail",
            "trigger": {"type": "interval", "seconds": 1},
            "steps": [{"type": "shell", "command": "exit 7", "retries": 2, "retry_delay_s": 0.1}],
        }
        with mock.patch("autopilot.time.sleep") as sleep_mock:
            record = autopilot.run_job(job, dry_run=False, log_fn=lambda r: None)

        self.assertFalse(record["ok"])
        self.assertEqual(record["steps"][0]["attempts"], 3)
        self.assertEqual(record["steps"][0]["returncode"], 7)
        self.assertEqual([c.args[0] for c in sleep_mock.call_args_list], [0.1, 0.2])

    def test_shell_step_timeout(self):
        job = {
            "name": "timeout-shell",
            "trigger": {"type": "interval", "seconds": 1},
            "steps": [{"type": "shell", "command": "sleep 2", "timeout": 0.05}],
        }
        record = autopilot.run_job(job, dry_run=False, log_fn=lambda r: None)
        self.assertFalse(record["ok"])
        self.assertTrue(record["steps"][0]["timed_out"])
        self.assertIsNone(record["steps"][0]["returncode"])

    def test_job_and_step_env_precedence(self):
        job = {
            "name": "env-job",
            "trigger": {"type": "interval", "seconds": 1},
            "env": {"FOO": "from_job", "SHARED": "job_val"},
            "steps": [
                {
                    "type": "shell",
                    "command": "printf '%s|%s' \"$FOO\" \"$SHARED\"",
                    "env": {"SHARED": "step_val"},
                }
            ],
        }
        record = autopilot.run_job(job, dry_run=False, log_fn=lambda r: None)
        self.assertTrue(record["ok"])
        self.assertEqual(record["steps"][0]["stdout"], "from_job|step_val")

    def test_http_step_success_and_errors(self):
        with _local_http_server() as base_url:
            ok_step = {"type": "http", "method": "POST", "url": f"{base_url}/hook", "body": {"a": 1}}
            res_ok = autopilot.run_http_step(ok_step, dry_run=False)
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["status"], 201)

            err_step = {"type": "http", "method": "GET", "url": f"{base_url}/fail"}
            res_err = autopilot.run_http_step(err_step, dry_run=False)
            self.assertFalse(res_err["ok"])
            self.assertEqual(res_err["status"], 500)

        with mock.patch("autopilot.urllib.request.urlopen", side_effect=urllib.error.URLError("connection refused")):
            net_err = autopilot.run_http_step({"type": "http", "url": "https://example.com"}, dry_run=False)
            self.assertFalse(net_err["ok"])
            self.assertIn("connection refused", net_err["error"])

        with mock.patch("autopilot.urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            to_err = autopilot.run_http_step({"type": "http", "url": "https://example.com", "timeout": 1}, dry_run=False)
            self.assertFalse(to_err["ok"])
            self.assertTrue(to_err["timed_out"])


class CliAndValidationTests(unittest.TestCase):
    def _write_cfg(self, tmpdir, payload):
        path = os.path.join(tmpdir, "jobs.json")
        with open(path, "w", encoding="utf-8") as f:
            if isinstance(payload, str):
                f.write(payload)
            else:
                json.dump(payload, f)
        return path

    def test_validate_example_config_succeeds(self):
        example_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jobs.example.json")
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = autopilot.main([example_path, "--validate", "--no-color"])
        self.assertEqual(code, 0)
        self.assertIn("valid (2 jobs)", stdout.getvalue())

    def test_validate_rejects_bad_configs(self):
        bad_cfg = {
            "jobs": [
                {
                    "name": "dup",
                    "trigger": {"type": "at", "time": "25:99", "days": ["nope"]},
                    "env": {"NUM": 123},
                    "steps": [
                        {"type": "shell", "command": "", "retries": -1, "timeout": 0},
                        {"type": "http", "url": "ftp://bad"},
                    ],
                },
                {
                    "name": "dup",
                    "trigger": {"type": "interval", "seconds": -5},
                    "steps": [],
                },
            ]
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._write_cfg(tmpdir, bad_cfg)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = autopilot.main([path, "--validate", "--no-color"])
            self.assertEqual(code, 1)
            msg = stderr.getvalue()
            self.assertIn("invalid", msg)
            self.assertIn("duplicate job name", msg)

    def test_validate_rejects_bad_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._write_cfg(tmpdir, "{bad json")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = autopilot.main([path, "--validate", "--no-color"])
            self.assertEqual(code, 1)
            self.assertIn("invalid JSON", stderr.getvalue())

    def test_once_jsonl_and_pretty_and_no_color(self):
        cfg = {
            "jobs": [
                {
                    "name": "hello",
                    "trigger": {"type": "interval", "seconds": 60},
                    "steps": [{"type": "shell", "command": "echo hi"}],
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._write_cfg(tmpdir, cfg)

            out_json = io.StringIO()
            with contextlib.redirect_stdout(out_json):
                self.assertEqual(autopilot.main([path, "--once"]), 0)
            parsed = json.loads(out_json.getvalue().strip())
            self.assertEqual(parsed["job"], "hello")
            self.assertTrue(parsed["ok"])

            out_pretty = io.StringIO()
            with mock.patch.dict(os.environ, {"TERM": "xterm-256color"}, clear=False):
                os.environ.pop("NO_COLOR", None)
                with contextlib.redirect_stdout(out_pretty):
                    self.assertEqual(autopilot.main([path, "--once", "--pretty"]), 0)
            self.assertIn("\x1b[", out_pretty.getvalue())
            self.assertIn("hello", out_pretty.getvalue())

            out_no_color = io.StringIO()
            with mock.patch.dict(os.environ, {"TERM": "xterm-256color"}, clear=False):
                os.environ.pop("NO_COLOR", None)
                with contextlib.redirect_stdout(out_no_color):
                    self.assertEqual(autopilot.main([path, "--once", "--pretty", "--no-color"]), 0)
            self.assertNotIn("\x1b[", out_no_color.getvalue())
            self.assertIn("hello", out_no_color.getvalue())

            out_env_no_color = io.StringIO()
            with mock.patch.dict(os.environ, {"TERM": "xterm-256color", "NO_COLOR": "1"}):
                with contextlib.redirect_stdout(out_env_no_color):
                    self.assertEqual(autopilot.main([path, "--once", "--pretty"]), 0)
            self.assertNotIn("\x1b[", out_env_no_color.getvalue())

    def test_once_unknown_job_and_failing_job_exit_codes(self):
        cfg = {
            "jobs": [
                {
                    "name": "fail-job",
                    "trigger": {"type": "interval", "seconds": 60},
                    "steps": [{"type": "shell", "command": "exit 1"}],
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._write_cfg(tmpdir, cfg)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(autopilot.main([path, "--once"]), 1)
                self.assertEqual(autopilot.main([path, "--once", "--dry-run"]), 0)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(autopilot.main([path, "--once", "--job", "missing"]), 1)

    def test_help_and_version(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            with self.assertRaises(SystemExit) as ctx:
                autopilot.main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn(autopilot.__version__, stdout.getvalue())

        stdout_help = io.StringIO()
        with contextlib.redirect_stdout(stdout_help):
            with self.assertRaises(SystemExit) as ctx_help:
                autopilot.main(["--help"])
        self.assertEqual(ctx_help.exception.code, 0)
        self.assertIn("--validate", stdout_help.getvalue())
        self.assertIn("--pretty", stdout_help.getvalue())


if __name__ == "__main__":
    unittest.main()
