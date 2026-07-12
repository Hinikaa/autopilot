# autopilot

Small automation/task-runner: JSON-defined jobs, interval or daily
triggers, shell and HTTP steps, structured JSON-lines logging, dry-run.

## Overview

The usual shape of a homegrown automation script is a cron entry calling a
one-off Python file with no logging and no way to test it without actually
running it. This is a single-file runner instead: define jobs in a JSON
config, each with a trigger and an ordered list of steps (shell commands or
HTTP requests), and get structured JSON-lines output for every run --
readable by `jq`, greppable, and safe to actually monitor.

JSON rather than YAML on purpose: this stays standard-library only instead
of pulling in PyYAML for what a plain nested dict already expresses.

## Usage

```
python3 autopilot.py jobs.json --once           # run every job now, once, then exit
python3 autopilot.py jobs.json                  # loop forever, firing jobs on their triggers
python3 autopilot.py jobs.json --job disk-check # only run/watch one job
python3 autopilot.py jobs.json --dry-run        # print what would run, execute nothing
```

### Config shape

```json
{
  "jobs": [
    {
      "name": "disk-check",
      "trigger": { "type": "interval", "seconds": 3600 },
      "steps": [
        { "type": "shell", "command": "df -h / | tail -1" }
      ]
    },
    {
      "name": "morning-report",
      "trigger": { "type": "at", "time": "09:00" },
      "steps": [
        { "type": "shell", "command": "echo report generated" },
        { "type": "http", "method": "POST", "url": "https://example.com/hooks/report", "body": { "status": "ok" } }
      ]
    }
  ]
}
```

Trigger types: `interval` (every N seconds) and `at` (once per day at
`HH:MM`). No cron-expression parser -- most "run this daily" jobs don't
need one, and reimplementing cron syntax for a config file is a lot of
surface area for little gain here.

A failed step stops the rest of that job's steps from running -- a step
run against bad state isn't better than not running it.

## Example

```
$ python3 autopilot.py jobs.example.json --once
{"job": "disk-check", "started": 1783888190.5, "duration_s": 0.003, "ok": true, "dry_run": false, "steps": [...]}
```

## Notes

- Logs go to stdout as one JSON object per line. Redirect to a file and
  tail/jq it, or pipe into whatever log shipper you already run.
- `--dry-run` reports every step as `ok` without executing anything, so you
  can validate a config's shape before it touches real state.

## License

MIT, see `LICENSE`.
