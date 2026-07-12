"""Offline checks for trigger logic. Run with: python3 test_autopilot.py"""

import datetime
import time

from autopilot import DailyTrigger, IntervalTrigger, load_config, run_job


def test_interval_trigger_fires_first_time_and_after_elapsed():
    trigger = IntervalTrigger(seconds=10)
    assert trigger.due(None, 100) is True, "expected first check with no last_run to be due"
    assert trigger.due(100, 105) is False, "expected 5s < 10s interval to not be due"
    assert trigger.due(100, 111) is True, "expected 11s >= 10s interval to be due"


def test_daily_trigger_fires_once_after_scheduled_time():
    trigger = DailyTrigger(hour=9, minute=0)
    today_830 = datetime.datetime(2026, 1, 1, 8, 30).timestamp()
    today_905 = datetime.datetime(2026, 1, 1, 9, 5).timestamp()
    today_910 = datetime.datetime(2026, 1, 1, 9, 10).timestamp()
    tomorrow_905 = datetime.datetime(2026, 1, 2, 9, 5).timestamp()

    assert trigger.due(None, today_830) is False, "expected before-scheduled-time to not be due"
    assert trigger.due(None, today_905) is True, "expected after-scheduled-time with no last_run to be due"
    assert trigger.due(today_905, today_910) is False, "expected same-day re-check to not re-fire"
    assert trigger.due(today_905, tomorrow_905) is True, "expected the next day to fire again"


def test_dry_run_reports_ok_without_executing():
    job = {
        "name": "test-job",
        "trigger": {"type": "interval", "seconds": 1},
        "steps": [{"type": "shell", "command": "false"}],  # would fail for real, must not run in dry-run
    }
    records = []
    record = run_job(job, dry_run=True, log_fn=records.append)
    assert record["ok"] is True, "expected dry-run to report ok without running 'false'"
    assert records[0]["dry_run"] is True


def test_failed_step_stops_the_job():
    job = {
        "name": "test-job",
        "trigger": {"type": "interval", "seconds": 1},
        "steps": [
            {"type": "shell", "command": "false"},
            {"type": "shell", "command": "touch /tmp/should-not-run-autopilot-test"},
        ],
    }
    record = run_job(job, dry_run=False, log_fn=lambda r: None)
    assert record["ok"] is False
    assert len(record["steps"]) == 1, "expected the second step to be skipped after the first failed"


if __name__ == "__main__":
    test_interval_trigger_fires_first_time_and_after_elapsed()
    test_daily_trigger_fires_once_after_scheduled_time()
    test_dry_run_reports_ok_without_executing()
    test_failed_step_stops_the_job()
    print("ok")
