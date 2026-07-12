#!/usr/bin/env python3
"""Small automation/task-runner: JSON-defined jobs, interval or daily
triggers, shell and HTTP steps, structured JSON-lines logging, dry-run.

JSON rather than YAML on purpose -- this stays stdlib-only instead of
pulling in PyYAML for what a nested dict already expresses fine.
"""

import argparse
import datetime
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request


class IntervalTrigger:
    def __init__(self, seconds):
        self.seconds = seconds

    def due(self, last_run, now):
        return last_run is None or (now - last_run) >= self.seconds


class DailyTrigger:
    """Fires once per day at HH:MM. Not a full cron expression parser --
    that's a lot of surface area for what most 'run this once a day' jobs
    actually need. Add a CronTrigger class here if you outgrow this."""

    def __init__(self, hour, minute):
        self.hour = hour
        self.minute = minute

    def due(self, last_run, now):
        now_dt = datetime.datetime.fromtimestamp(now)
        scheduled_today = now_dt.replace(hour=self.hour, minute=self.minute, second=0, microsecond=0)
        if now_dt < scheduled_today:
            return False
        if last_run is None:
            return True
        last_dt = datetime.datetime.fromtimestamp(last_run)
        return last_dt < scheduled_today


def build_trigger(spec):
    kind = spec.get("type")
    if kind == "interval":
        return IntervalTrigger(spec["seconds"])
    if kind == "at":
        hour, minute = (int(x) for x in spec["time"].split(":"))
        return DailyTrigger(hour, minute)
    raise ValueError(f"unknown trigger type: {kind!r}")


def run_shell_step(step, dry_run):
    command = step["command"]
    if dry_run:
        return {"type": "shell", "command": command, "ok": True, "dry_run": True}
    result = subprocess.run(command, shell=True, capture_output=True, text=True)
    return {
        "type": "shell",
        "command": command,
        "ok": result.returncode == 0,
        "returncode": result.returncode,
        "stdout": result.stdout[-2000:],
        "stderr": result.stderr[-2000:],
    }


def run_http_step(step, dry_run):
    url = step["url"]
    method = step.get("method", "GET")
    if dry_run:
        return {"type": "http", "url": url, "method": method, "ok": True, "dry_run": True}
    body = step.get("body")
    data = json.dumps(body).encode() if body is not None else None
    headers = step.get("headers", {})
    if body is not None:
        headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return {"type": "http", "url": url, "method": method, "ok": True, "status": resp.status}
    except urllib.error.HTTPError as e:
        return {"type": "http", "url": url, "method": method, "ok": False, "status": e.code}


STEP_RUNNERS = {"shell": run_shell_step, "http": run_http_step}


def run_job(job, dry_run, log_fn):
    started = time.time()
    step_results = []
    ok = True
    for step in job["steps"]:
        runner = STEP_RUNNERS.get(step["type"])
        if runner is None:
            raise ValueError(f"unknown step type: {step['type']!r}")
        result = runner(step, dry_run)
        step_results.append(result)
        if not result["ok"]:
            ok = False
            break  # a failed step stops the job rather than running the rest against bad state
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


def make_logger(stream):
    def log_fn(record):
        stream.write(json.dumps(record) + "\n")
        stream.flush()
    return log_fn


def load_config(path):
    with open(path) as f:
        cfg = json.load(f)
    if "jobs" not in cfg or not isinstance(cfg["jobs"], list):
        raise ValueError("config must have a 'jobs' list")
    for job in cfg["jobs"]:
        build_trigger(job["trigger"])  # validate up front, fail before the loop starts
    return cfg


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run scheduled shell/HTTP jobs from a JSON config.")
    parser.add_argument("config", help="path to jobs config JSON")
    parser.add_argument("--once", action="store_true", help="run every job immediately, once, then exit")
    parser.add_argument("--job", help="only run/watch the job with this name")
    parser.add_argument("--dry-run", action="store_true", help="print what would run without executing")
    parser.add_argument("--poll", type=float, default=1.0, help="seconds between trigger checks in loop mode")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    jobs = [j for j in cfg["jobs"] if args.job is None or j["name"] == args.job]
    if args.job and not jobs:
        print(f"error: no job named '{args.job}'", file=sys.stderr)
        return 1

    log_fn = make_logger(sys.stdout)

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
