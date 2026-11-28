<div align="center">

<img src="logo.png" width="110" alt="autopilot logo" />

<h1>autopilot</h1>

<p>Zero-dependency Python task runner for JSON-defined shell and HTTP jobs with triggers, retries, timeouts, and structured JSONL or colored logs.</p>

<p>
  <a href="https://github.com/Hinikaa/autopilot/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/Hinikaa/autopilot/ci.yml?branch=main&style=flat-square&logo=githubactions&logoColor=white&label=CI" alt="CI" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-7aa2f7?style=flat-square" alt="License: MIT" /></a>
  <img src="https://img.shields.io/badge/python-3.10+-7aa2f7?style=flat-square&logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/platform-Linux%20%7C%20macOS-7aa2f7?style=flat-square" alt="Linux | macOS" />
</p>

![autopilot demo](demo.gif)

</div>

## What is autopilot?

Most homegrown automation scripts end up as a crontab line pointing at an unlogged Python file you cannot safely test without running it for real. `autopilot` replaces that with a single stdlib-only runner: declare jobs in a JSON config with interval or daily weekday triggers, ordered shell and HTTP steps, per-step retries with exponential backoff, timeouts, and environment variables.

Every run emits one JSON object per line to stdout for `jq` and log shippers, or `--pretty` colored output when you are watching interactively.

## Install

Run directly with Python 3.10+ (zero external dependencies):

```bash
git clone https://github.com/Hinikaa/autopilot.git
cd autopilot
python3 autopilot.py jobs.example.json --validate
```

Or install as a CLI command via `pip`:

```bash
pip install .
autopilot jobs.example.json --once --pretty
```

## Quick tour

Validate a config without running anything:

```console
$ python3 autopilot.py jobs.example.json --validate --no-color
✓ jobs.example.json: valid (2 jobs)
  • disk-check       interval 3600s · 1 step
  • morning-report   at 09:00 [mon, wed, fri] · 2 steps
```

Run all jobs once with human-readable output:

```console
$ python3 autopilot.py jobs.example.json --once --pretty --no-color
[12:14:36] ✓ disk-check (0.002s)
  ✓ shell df -h / | tail -1  [exit 0]
    /dev/mapper/root  222G  201G   19G  92% /
[12:14:36] ✓ morning-report (0.170s)
  ✓ shell echo report ready env=$REPORT_ENV  [exit 0]
    report ready env=prod
  ✓ http  GET https://example.com  [status 200]
```

Default output (without `--pretty`) writes structured JSONL for `jq` and pipelines:

```console
$ python3 autopilot.py jobs.example.json --once
{"job": "disk-check", "started": 1795864477.1576107, "duration_s": 0.002, "ok": true, "dry_run": false, "steps": [{"type": "shell", "command": "df -h / | tail -1", "ok": true, "returncode": 0, "stdout": "/dev/mapper/root  222G  201G   19G  92% /\n", "stderr": "", "attempts": 1}]}
{"job": "morning-report", "started": 1795864477.1601892, "duration_s": 0.192, "ok": true, "dry_run": false, "steps": [{"type": "shell", "command": "echo report ready env=$REPORT_ENV", "ok": true, "returncode": 0, "stdout": "report ready env=prod\n", "stderr": "", "attempts": 1}, {"type": "http", "url": "https://example.com", "method": "GET", "ok": true, "status": 200, "attempts": 1}]}
```

## Options & reference

### CLI flags

| Flag | Description |
| --- | --- |
| `--once` | Run every selected job immediately once, then exit (`1` if any job fails) |
| `--job NAME` | Only run or watch the named job |
| `--dry-run` | Simulate execution and report all steps as `ok` without side effects |
| `--validate` | Validate config schema, triggers, and step fields, then exit |
| `--pretty` | Emit colored human-readable logs instead of JSONL |
| `--no-color` | Disable ANSI colors (also honors `NO_COLOR`) |
| `--poll SECONDS` | Sleep interval between trigger checks in loop mode (default: `1.0`) |
| `-V`, `--version` | Print version and exit |
| `-h`, `--help` | Show usage and examples |

### Config schema

```json
{
  "jobs": [
    {
      "name": "morning-report",
      "trigger": { "type": "at", "time": "09:00", "days": ["mon", "wed", "fri"] },
      "env": { "REPORT_ENV": "prod" },
      "continue_on_error": false,
      "steps": [
        {
          "type": "shell",
          "command": "echo report ready env=$REPORT_ENV",
          "timeout": 10,
          "retries": 2,
          "retry_delay_s": 0.5,
          "env": { "EXTRA": "1" },
          "continue_on_error": false
        },
        {
          "type": "http",
          "method": "POST",
          "url": "https://example.com/hooks/report",
          "headers": { "X-Source": "autopilot" },
          "body": { "status": "ok" },
          "timeout": 15,
          "retries": 1
        }
      ]
    }
  ]
}
```

- **Triggers**: `interval` (`seconds > 0`) and `at` (`"HH:MM"` with optional `days`: `["mon", "tue", "wed", "thu", "fri", "sat", "sun"]`).
- **Step execution**: steps run sequentially. A failed step aborts remaining steps in that job unless `continue_on_error: true` is set on the step or job.
- **Retries**: `retries` re-runs failed steps with exponential backoff (`retry_delay_s * 2 ** attempt`, default `retry_delay_s` is `0.5`).
- **Environment**: `env` dicts merge as `os.environ -> job.env -> step.env` for shell commands.

## What autopilot doesn't do

- **Full cron expressions**: `at` + `days` covers daily and weekday schedules without shipping a cron parser.
- **Distributed locking or persistence**: `last_run` lives in memory during loop mode; there is no database or cluster coordinator.
- **YAML configs**: JSON keeps the runtime 100% Python standard library with no `PyYAML` dependency.
- **Parallel job/step DAGs**: jobs are checked in order on each poll tick and steps within a job run sequentially.

## How it compares

| Tool | Runtime deps | Config format | Built-in retries & timeouts | Dry-run & validator | Output |
| --- | --- | --- | --- | --- | --- |
| **autopilot** | None (Python stdlib) | JSON | Per-step | `--dry-run`, `--validate` | JSONL or `--pretty` |
| **cron** | System daemon | Crontab | No | No | Mail / raw stdio |
| **systemd timers** | systemd | INI units | Unit restart only | `systemd-analyze` | journald |
| **Celery / Prefect** | Broker / DB / packages | Python | Yes | Framework-specific | Custom |

## Under the hood

- **Single module (`autopilot.py`)**: built exclusively with `argparse`, `datetime`, `json`, `os`, `socket`, `subprocess`, `sys`, `time`, and `urllib`.
- **Triggers**: `IntervalTrigger` checks elapsed seconds since `last_run`; `DailyTrigger` compares `datetime.fromtimestamp(now)` against today's `HH:MM` and optional weekday set (`0..6`).
- **Step runners**: `STEP_RUNNERS` maps `"shell"` (`subprocess.run` with `timeout` and merged `env`) and `"http"` (`urllib.request.urlopen` catching `HTTPError`, `URLError`, and timeouts) behind a uniform retry wrapper.
- **Logging**: `make_logger` writes compact JSON lines by default or ANSI-styled summaries via `format_pretty_record`, respecting `--no-color`, `NO_COLOR`, and `TERM=dumb`.

## License

MIT — see [LICENSE](LICENSE).
