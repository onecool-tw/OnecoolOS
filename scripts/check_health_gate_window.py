"""Separate an early successful producer audit from the final health gate."""
from datetime import datetime
import os
from zoneinfo import ZoneInfo


def enforce_gate(event, producer, conclusion, now, schedule=None):
    local = now.astimezone(ZoneInfo("Asia/Taipei"))
    # Asia verification can start before its nominal cron time. Before the
    # monitor switches to the current session, today's inputs may coexist
    # with yesterday's context. Publish the audit and leave recovery enabled.
    if (
        event == "schedule"
        and schedule in {"10 9 * * 1-5", "50 9 * * 1-5"}
        and (local.hour, local.minute) < (16, 30)
    ):
        return False

    early_successful_producer_audit = (
        event == "workflow_run"
        and conclusion == "success"
        and (
            (
                producer == "Update Fund NAV CTA"
                and local.weekday() < 6
                and (local.hour, local.minute) < (15, 30)
            )
            or (
                producer == "Update Taiwan Stock Screen"
                and local.weekday() < 5
                and (local.hour, local.minute) < (18, 32)
            )
        )
    )
    return not early_successful_producer_audit


if __name__ == "__main__":
    enforce = enforce_gate(
        os.environ.get("EVENT_NAME"),
        os.environ.get("PRODUCER_NAME"),
        os.environ.get("PRODUCER_CONCLUSION"),
        datetime.now(ZoneInfo("Asia/Taipei")),
        os.environ.get("EVENT_SCHEDULE"),
    )
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"enforce={'true' if enforce else 'false'}\n")
