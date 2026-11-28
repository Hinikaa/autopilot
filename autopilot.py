#!/usr/bin/env python3
"""Small automation/task-runner: JSON-defined jobs, interval or daily
triggers, shell and HTTP steps, structured JSON-lines logging, dry-run.

JSON rather than YAML on purpose -- this stays stdlib-only instead of
pulling in PyYAML for what a nested dict already expresses fine.
"""

import argparse
import datetime
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

__version__ = "0.2.0"

DEFAULT_RETRY_DELAY_S = 0.5
DEFAULT_HTTP_TIMEOUT_S = 15

WEEKDAYS = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def parse_days(days):
    """Parse an optional list of weekday names into a frozenset of weekday ints (0=Mon..6=Sun)."""
    if days is None:
        return None
    if not isinstance(days, list) or not days:
        raise ValueError("'days' must be a non-empty list of weekday names")
    parsed = set()
    for day in days:
        if not isinstance(day, str) or day.strip().lower() not in WEEKDAYS:
            raise ValueError(f"invalid weekday: {day!r} (expected mon..sun)")
        parsed.add(WEEKDAYS[day.strip().lower()])
    return frozenset(parsed)


class IntervalTrigger:
    """Fires every `seconds` seconds, starting immediately on first check."""

    def __init__(self, seconds):
        if not _is_number(seconds) or seconds <= 0:
            raise ValueError(f"interval 'seconds' must be > 0, got {seconds!r}")
        self.seconds = seconds

    def due(self, last_run, now):
        return last_run is None or (now - last_run) >= self.seconds


class DailyTrigger:
    """Fires once per day at HH:MM, optionally restricted to specific weekdays.

    Not a full cron expression parser -- that's a lot of surface area for what
    most 'run this once a day' jobs actually need.
    """

    def __init__(self, hour, minute, days=None):
        if not (_is_int(hour) and 0 <= hour <= 23):
            raise ValueError(f"hour must be 0..23, got {hour!r}")
        if not (_is_int(minute) and 0 <= minute <= 59):
            raise ValueError(f"minute must be 0..59, got {minute!r}")
        self.hour = hour
        self.minute = minute
        self.days = parse_days(days)

    def due(self, last_run, now):
        now_dt = datetime.datetime.fromtimestamp(now)
        if self.days is not None and now_dt.weekday() not in self.days:
            return False
        scheduled_today = now_dt.replace(hour=self.hour, minute=self.minute, second=0, microsecond=0)
        if now_dt < scheduled_today:
            return False
        if last_run is None:
            return True
        last_dt = datetime.datetime.fromtimestamp(last_run)
        return last_dt < scheduled_today


def build_trigger(spec):
    """Construct an IntervalTrigger or DailyTrigger from a trigger config dict."""
    if not isinstance(spec, dict):
        raise ValueError("trigger must be an object")
    kind = spec.get("type")
    if kind == "interval":
        if "seconds" not in spec:
            raise ValueError("interval trigger requires 'seconds'")
        return IntervalTrigger(spec["seconds"])
    if kind == "at":
        raw_time = spec.get("time")
        if not isinstance(raw_time, str) or ":" not in raw_time:
            raise ValueError(f"at trigger 'time' must be 'HH:MM', got {raw_time!r}")
        parts = raw_time.split(":")
        if len(parts) != 2:
            raise ValueError(f"at trigger 'time' must be 'HH:MM', got {raw_time!r}")
        try:
            hour, minute = int(parts[0]), int(parts[1])
        except ValueError as exc:
            raise ValueError(f"at trigger 'time' must be 'HH:MM', got {raw_time!r}") from exc
        return DailyTrigger(hour, minute, days=spec.get("days"))
    raise ValueError(f"unknown trigger type: {kind!r}")


def _decode_output(data):
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def run_shell_step(step, dry_run, env=None):
    """Execute a shell step with optional timeout and environment variables."""
    command = step["command"]
    if dry_run:
        return {"type": "shell", "command": command, "ok": True, "dry_run": True}
    timeout = step.get("timeout")
    run_env = {**os.environ, **{k: str(v) for k, v in env.items()}} if env else None
    try:
        result = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=run_env,
        )
        return {
            "type": "shell",
            "command": command,
            "ok": result.returncode == 0,
            "returncode": result.returncode,
            "stdout": result.stdout[-2000:],
            "stderr": result.stderr[-2000:],
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "type": "shell",
            "command": command,
            "ok": False,
            "returncode": None,
            "timed_out": True,
            "error": f"timed out after {timeout}s",
            "stdout": _decode_output(exc.stdout)[-2000:],
            "stderr": _decode_output(exc.stderr)[-2000:],
        }
    except OSError as exc:
        return {
            "type": "shell",
            "command": command,
            "ok": False,
            "returncode": None,
            "error": str(exc),
            "stdout": "",
            "stderr": "",
        }


def run_http_step(step, dry_run, env=None):
    """Execute an HTTP request step with optional timeout and error capture."""
    del env  # unused by HTTP steps, accepted for uniform runner signature
    url = step["url"]
    method = step.get("method", "GET")
    if dry_run:
        return {"type": "http", "url": url, "method": method, "ok": True, "dry_run": True}
    body = step.get("body")
    data = json.dumps(body).encode() if body is not None else None
    headers = dict(step.get("headers", {}))
    if body is not None:
        headers.setdefault("Content-Type", "application/json")
    timeout = step.get("timeout", DEFAULT_HTTP_TIMEOUT_S)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return {"type": "http", "url": url, "method": method, "ok": True, "status": resp.status}
    except urllib.error.HTTPError as exc:
        code = exc.code
        err_str = str(exc)
        exc.close()
        return {
            "type": "http",
            "url": url,
            "method": method,
            "ok": False,
            "status": code,
            "error": err_str,
        }
    except urllib.error.URLError as exc:
        timed_out = isinstance(exc.reason, (TimeoutError, socket.timeout))
        result = {"type": "http", "url": url, "method": method, "ok": False, "error": str(exc.reason)}
        if timed_out:
            result["timed_out"] = True
        return result
    except (TimeoutError, socket.timeout):
        return {
            "type": "http",
            "url": url,
            "method": method,
            "ok": False,
            "timed_out": True,
            "error": f"timed out after {timeout}s",
        }
    except OSError as exc:
        return {"type": "http", "url": url, "method": method, "ok": False, "error": str(exc)}


STEP_RUNNERS = {"shell": run_shell_step, "http": run_http_step}


def _execute_step_with_retries(runner, step, dry_run, env):
    retries = 0 if dry_run else int(step.get("retries", 0))
    retry_delay_s = float(step.get("retry_delay_s", DEFAULT_RETRY_DELAY_S))
    attempts = 0
    result = None
    for attempt in range(retries + 1):
        attempts = attempt + 1
        if env:
            result = runner(step, dry_run, env=env)
        else:
            result = runner(step, dry_run)
        if result["ok"] or attempt == retries:
            break
        delay = retry_delay_s * (2 ** attempt)
        if delay > 0:
            time.sleep(delay)
    if not dry_run:
        result["attempts"] = attempts
    return result


def run_job(job, dry_run, log_fn):
    """Run all steps in a job sequentially, honoring env, retries, and continue_on_error."""
    started = time.time()
    step_results = []
    ok = True
    job_env = job.get("env") or {}
    job_continue_on_error = bool(job.get("continue_on_error", False))

    for step in job["steps"]:
        runner = STEP_RUNNERS.get(step["type"])
        if runner is None:
            raise ValueError(f"unknown step type: {step['type']!r}")
        step_env = step.get("env") or {}
        merged_env = {**job_env, **step_env} if (job_env or step_env) else None
        result = _execute_step_with_retries(runner, step, dry_run, merged_env)
        continue_on_error = bool(step.get("continue_on_error", job_continue_on_error))
        if not result["ok"]:
            if continue_on_error:
                result["continue_on_error"] = True
            else:
                ok = False
                step_results.append(result)
                break  # a failed step stops the job rather than running the rest against bad state
        step_results.append(result)

    record = {
        "job": job["name"],
        "started": started,
        "duration_s": round(time.time() - started, 3),
        "ok": ok,
        "dry_run": dry_run,
        "steps": step_results,
    }
    log_fn(record)
    return record


def _should_use_color(no_color=False):
    if no_color:
        return False
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    return True


def _paint(text, code, enabled):
    if not enabled or not code:
        return text
    return f"\x1b[{code}m{text}\x1b[0m"


def format_pretty_record(record, color=True):
    """Format a job execution record as human-readable colored text."""
    ts = datetime.datetime.fromtimestamp(record["started"]).strftime("%H:%M:%S")
    if record["dry_run"]:
        badge = _paint("~", "36;1", color)
    elif record["ok"]:
        badge = _paint("✓", "32;1", color)
    else:
        badge = _paint("✗", "31;1", color)

    dur_str = f"({record['duration_s']:.3f}s)"
    lines = [
        f"{_paint(f'[{ts}]', '90', color)} {badge} "
        f"{_paint(record['job'], '1', color)} "
        f"{_paint(dur_str, '90', color)}"
    ]

    for step in record["steps"]:
        if step.get("dry_run"):
            s_badge = _paint("~", "36", color)
        elif step["ok"]:
            s_badge = _paint("✓", "32", color)
        elif step.get("continue_on_error"):
            s_badge = _paint("!", "33;1", color)
        else:
            s_badge = _paint("✗", "31", color)

        kind = _paint(f"{step['type']:<5}", "34", color)
        if step["type"] == "shell":
            target = step["command"]
        else:
            target = f"{step.get('method', 'GET')} {step['url']}"

        tags = []
        if step.get("dry_run"):
            tags.append(_paint("[dry-run]", "36", color))
        elif step["type"] == "shell":
            if step.get("timed_out"):
                tags.append(_paint(f"[{step.get('error', 'timed out')}]", "31", color))
            elif step["ok"]:
                tags.append(_paint(f"[exit {step.get('returncode', 0)}]", "90", color))
            else:
                tags.append(_paint(f"[exit {step.get('returncode')}]", "31", color))
        else:
            if step.get("status") is not None:
                code_str = f"[status {step['status']}]"
                tags.append(_paint(code_str, "90" if step["ok"] else "31", color))
            elif step.get("error"):
                tags.append(_paint(f"[{step['error']}]", "31", color))

        attempts = step.get("attempts", 1)
        if attempts > 1:
            tags.append(_paint(f"[{attempts} attempts]", "33", color))
        if step.get("continue_on_error"):
            tags.append(_paint("[continued]", "33", color))

        tag_str = " ".join(tags)
        lines.append(f"  {s_badge} {kind} {target}  {tag_str}".rstrip())

        if step["type"] == "shell" and not step.get("dry_run"):
            output = (step.get("stdout") or "").strip() or (step.get("stderr") or "").strip()
            if output:
                preview_lines = output.splitlines()[:2]
                out_color = "90" if step["ok"] else "31"
                for preview in preview_lines:
                    trimmed = preview[:96] + ("..." if len(preview) > 96 else "")
                    lines.append(f"    {_paint(trimmed, out_color, color)}")

    return "\n".join(lines)


def make_logger(stream, pretty=False, color=True):
    """Create a record logger emitting JSONL (default) or pretty colored lines."""
    def log_fn(record):
        if pretty:
            stream.write(format_pretty_record(record, color=color) + "\n")
        else:
            stream.write(json.dumps(record) + "\n")
        stream.flush()

    return log_fn


def _validate_env(env, prefix, errors):
    if not isinstance(env, dict):
        errors.append(f"{prefix}.env must be an object")
        return
    for key, val in env.items():
        if not isinstance(key, str) or not key:
            errors.append(f"{prefix}.env keys must be non-empty strings")
        if not isinstance(val, str):
            errors.append(f"{prefix}.env[{key!r}] must be a string")


def _validate_step(step, prefix, errors):
    if not isinstance(step, dict):
        errors.append(f"{prefix} must be an object")
        return

    kind = step.get("type")
    if kind not in STEP_RUNNERS:
        errors.append(f"{prefix}.type unknown: {kind!r} (expected one of {sorted(STEP_RUNNERS)})")
    elif kind == "shell":
        cmd = step.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            errors.append(f"{prefix}.command must be a non-empty string")
    elif kind == "http":
        url = step.get("url")
        if not isinstance(url, str) or not url.strip():
            errors.append(f"{prefix}.url must be a non-empty string")
        else:
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                errors.append(f"{prefix}.url must be a valid http(s) URL: {url!r}")
        if "method" in step and (not isinstance(step["method"], str) or not step["method"].strip()):
            errors.append(f"{prefix}.method must be a non-empty string")
        if "headers" in step:
            headers = step["headers"]
            if not isinstance(headers, dict) or any(
                not isinstance(k, str) or not isinstance(v, str) for k, v in headers.items()
            ):
                errors.append(f"{prefix}.headers must be an object of string key/value pairs")

    if "retries" in step:
        retries = step["retries"]
        if not _is_int(retries) or retries < 0:
            errors.append(f"{prefix}.retries must be an integer >= 0")
    if "retry_delay_s" in step:
        delay = step["retry_delay_s"]
        if not _is_number(delay) or delay < 0:
            errors.append(f"{prefix}.retry_delay_s must be a number >= 0")
    if "timeout" in step:
        timeout = step["timeout"]
        if not _is_number(timeout) or timeout <= 0:
            errors.append(f"{prefix}.timeout must be a number > 0")
    if "continue_on_error" in step and not isinstance(step["continue_on_error"], bool):
        errors.append(f"{prefix}.continue_on_error must be a boolean")
    if "env" in step:
        _validate_env(step["env"], prefix, errors)


def validate_config(cfg):
    """Validate a parsed autopilot config dict and return a list of error strings."""
    errors = []
    if not isinstance(cfg, dict):
        return ["config root must be a JSON object"]
    if "jobs" not in cfg or not isinstance(cfg["jobs"], list):
        return ["config must have a 'jobs' list"]

    seen_names = set()
    for idx, job in enumerate(cfg["jobs"]):
        prefix = f"jobs[{idx}]"
        if not isinstance(job, dict):
            errors.append(f"{prefix} must be an object")
            continue
        name = job.get("name")
        if not isinstance(name, str) or not name.strip():
            errors.append(f"{prefix}.name must be a non-empty string")
        elif name in seen_names:
            errors.append(f"duplicate job name: {name!r}")
        else:
            seen_names.add(name)
            prefix = f"job '{name}'"

        if "trigger" not in job:
            errors.append(f"{prefix} is missing 'trigger'")
        else:
            try:
                build_trigger(job["trigger"])
            except ValueError as exc:
                errors.append(f"{prefix}.trigger: {exc}")

        if "env" in job:
            _validate_env(job["env"], prefix, errors)
        if "continue_on_error" in job and not isinstance(job["continue_on_error"], bool):
            errors.append(f"{prefix}.continue_on_error must be a boolean")

        steps = job.get("steps")
        if not isinstance(steps, list) or not steps:
            errors.append(f"{prefix}.steps must be a non-empty list")
        else:
            for s_idx, step in enumerate(steps):
                _validate_step(step, f"{prefix}.steps[{s_idx}]", errors)

    return errors


def load_config(path):
    """Load and validate a JSON config file, raising ValueError on schema errors."""
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    errors = validate_config(cfg)
    if errors:
        raise ValueError("; ".join(errors))
    return cfg


def _format_trigger_summary(trigger):
    if trigger["type"] == "interval":
        return f"interval {trigger['seconds']}s"
    days = trigger.get("days")
    day_str = f" [{', '.join(d.lower() for d in days)}]" if days else ""
    return f"at {trigger['time']}{day_str}"


def _print_validation_ok(path, jobs, color):
    count = len(jobs)
    noun = "job" if count == 1 else "jobs"
    check = _paint("✓", "32;1", color)
    header = f"{check} {_paint(path, '1', color)}: valid ({count} {noun})"
    print(header)
    for job in jobs:
        step_n = len(job["steps"])
        step_noun = "step" if step_n == 1 else "steps"
        bullet = _paint("•", "34", color)
        trig = _format_trigger_summary(job["trigger"])
        print(f"  {bullet} {job['name']:<16} {_paint(trig, '36', color)} {_paint(f'· {step_n} {step_noun}', '90', color)}")


def build_parser():
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="autopilot",
        description="Run scheduled shell and HTTP jobs from a JSON config.",
        epilog=(
            "examples:\n"
            "  autopilot jobs.example.json --validate\n"
            "  autopilot jobs.example.json --once --pretty\n"
            "  autopilot jobs.example.json --dry-run --once\n"
            "  autopilot jobs.example.json --job disk-check"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("config", help="path to jobs config JSON")
    parser.add_argument("--once", action="store_true", help="run every job immediately, once, then exit")
    parser.add_argument("--job", help="only run/watch the job with this name")
    parser.add_argument("--dry-run", action="store_true", help="print what would run without executing")
    parser.add_argument("--validate", action="store_true", help="validate config schema and exit without running")
    parser.add_argument("--pretty", action="store_true", help="human-readable colored logs instead of JSONL")
    parser.add_argument("--no-color", action="store_true", help="disable ANSI colors (also honors NO_COLOR)")
    parser.add_argument("--poll", type=float, default=1.0, help="seconds between trigger checks in loop mode")
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv=None):
    """CLI entrypoint for autopilot."""
    parser = build_parser()
    args = parser.parse_args(argv)
    color = _should_use_color(args.no_color)

    if args.validate:
        try:
            with open(args.config, encoding="utf-8") as f:
                cfg = json.load(f)
        except OSError as exc:
            print(f"{_paint('✗', '31;1', color)} cannot read '{args.config}': {exc}", file=sys.stderr)
            return 1
        except json.JSONDecodeError as exc:
            print(f"{_paint('✗', '31;1', color)} invalid JSON in '{args.config}': {exc}", file=sys.stderr)
            return 1

        errors = validate_config(cfg)
        if errors:
            print(f"{_paint('✗', '31;1', color)} {args.config}: invalid ({len(errors)} error(s))", file=sys.stderr)
            for err in errors:
                print(f"  - {err}", file=sys.stderr)
            return 1

        jobs = [j for j in cfg["jobs"] if args.job is None or j["name"] == args.job]
        if args.job and not jobs:
            print(f"{_paint('✗', '31;1', color)} error: no job named '{args.job}'", file=sys.stderr)
            return 1

        _print_validation_ok(args.config, jobs, color)
        return 0

    try:
        cfg = load_config(args.config)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    jobs = [j for j in cfg["jobs"] if args.job is None or j["name"] == args.job]
    if args.job and not jobs:
        print(f"error: no job named '{args.job}'", file=sys.stderr)
        return 1

    log_fn = make_logger(sys.stdout, pretty=args.pretty, color=color)

    if args.once:
        exit_code = 0
        for job in jobs:
            record = run_job(job, args.dry_run, log_fn)
            if not record["ok"]:
                exit_code = 1
        return exit_code

    triggers = {job["name"]: build_trigger(job["trigger"]) for job in jobs}
    last_run = {job["name"]: None for job in jobs}
    print(f"watching {len(jobs)} job(s), polling every {args.poll}s (ctrl-c to stop)", file=sys.stderr)
    try:
        while True:
            now = time.time()
            for job in jobs:
                if triggers[job["name"]].due(last_run[job["name"]], now):
                    run_job(job, args.dry_run, log_fn)
                    last_run[job["name"]] = now
            time.sleep(args.poll)
    except KeyboardInterrupt:
        print("\nstopped", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
