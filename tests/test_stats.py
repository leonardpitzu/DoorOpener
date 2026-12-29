"""The admin panel's statistics, counted from the audit log."""
from datetime import datetime, timedelta, timezone

import stats
from conftest import log_in_admin

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone(timedelta(hours=2)))


def _entry(status="SUCCESS", user="Rex", details="Door opened", ago=timedelta(0), timestamp=None):
    return {"timestamp": timestamp or (NOW - ago).isoformat(), "user": user, "status": status, "details": details}


def test_openings_are_counted_by_day_hour_user_and_door():
    result = stats.summarize([
        _entry(),
        _entry(details="Barrier opened; use 1 of 3", user="Bella"),
        _entry(ago=timedelta(days=1, hours=3)),
        _entry(ago=timedelta(days=30)),  # a day too old
    ], NOW)
    assert (result["opened"], result["opened_today"]) == (3, 2)
    assert len(result["by_day"]) == 30
    assert result["by_day"][-2:] == [{"day": "2026-06-14", "count": 1}, {"day": "2026-06-15", "count": 2}]
    assert result["by_hour"][12] == 2 and result["by_hour"][9] == 1 and sum(result["by_hour"]) == 3
    assert result["by_user"] == [{"name": "Rex", "count": 2}, {"name": "Bella", "count": 1}]
    assert result["by_door"] == [{"name": "Door", "count": 2}, {"name": "Barrier", "count": 1}]


def test_refused_and_failed_tries_are_told_apart():
    result = stats.summarize([
        _entry("AUTH_FAILURE"), _entry("OUTSIDE_SCHEDULE"), _entry("FAILURE"),
        _entry("BLOCKED"), _entry("ADMIN_SUCCESS"),  # neither a try nor an opening
    ], NOW)
    assert (result["opened"], result["refused"], result["failed"]) == (0, 2, 1)


def test_times_are_the_doors_local_time():
    result = stats.summarize([
        _entry(timestamp="2026-06-14T22:30:00Z"),      # half past midnight on the 15th
        _entry(timestamp="2026-06-15 08:00:00,123"),   # the old format carries no zone
        _entry(timestamp="yesterday"),                 # unreadable: left out
    ], NOW)
    assert result["opened_today"] == 2 and result["by_hour"][0] == 1 and result["by_hour"][8] == 1


def test_a_long_list_of_users_is_cut():
    rows = [_entry(user=f"user{n:02}") for n in range(stats.TOP + 3)]
    by_user = stats.summarize(rows, NOW)["by_user"]
    assert len(by_user) == stats.TOP + 1 and by_user[-1] == {"name": "3 others", "count": 3}


def test_the_statistics_are_for_admins(client):
    assert client.get("/admin/stats").status_code == 401
    log_in_admin(client)
    assert client.get("/admin/stats").get_json()["days"] == stats.DAYS
