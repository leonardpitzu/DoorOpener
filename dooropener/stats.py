"""Statistics for the admin panel, counted from the audit log.

Pure functions over the entries the audit log hands out, so nothing extra is
stored: clearing the log clears these too. Hours and days are the door's local time.
"""

from collections import Counter
from collections.abc import Iterable
from datetime import datetime, timedelta

import access
from users_store import DISABLED, NO_MATCH

DAYS = 30
TOP = 8  # users and doors listed by name; the rest are added up

_OPENED = "SUCCESS"
_FAILED = "FAILURE"  # the PIN was right, but the door did not open
# Tries while blocked are left out: the log writes only one a minute of those.
_REFUSED = {
    NO_MATCH, DISABLED, "INVALID_FORMAT", "NOT_ALLOWED",
    access.NOT_YET_VALID, access.EXPIRED, access.USED_UP, access.OUTSIDE_SCHEDULE,
}


def summarize(entries: Iterable[dict], now: datetime) -> dict:
    """What happened in the last ``DAYS`` days, today included. *now* is aware local time."""
    today = now.date()
    days = [today - timedelta(days=n) for n in range(DAYS - 1, -1, -1)]
    by_day: Counter = Counter()
    by_hour: Counter = Counter()
    by_user: Counter = Counter()
    by_door: Counter = Counter()
    refused = failed = 0
    for entry in entries:
        moment = _local(entry["timestamp"], now)
        if moment is None or not days[0] <= moment.date() <= today:
            continue
        if entry["status"] == _OPENED:
            by_day[moment.date()] += 1
            by_hour[moment.hour] += 1
            by_user[entry["user"] or "Unknown"] += 1
            # "Front door opened", with "; use 1 of 3" behind it for a guest
            by_door[str(entry["details"]).rsplit(" opened", 1)[0]] += 1
        elif entry["status"] == _FAILED:
            failed += 1
        elif entry["status"] in _REFUSED:
            refused += 1
    return {
        "days": DAYS,
        "opened": sum(by_day.values()),
        "opened_today": by_day[today],
        "refused": refused,
        "failed": failed,
        "by_day": [{"day": day.isoformat(), "count": by_day[day]} for day in days],
        "by_hour": [by_hour[hour] for hour in range(24)],
        "by_user": _top(by_user),
        "by_door": _top(by_door),
    }


def _top(counts: Counter) -> list[dict]:
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    rows = [{"name": name, "count": count} for name, count in ranked[:TOP]]
    rest = sum(count for _name, count in ranked[TOP:])
    return rows + ([{"name": f"{len(ranked) - TOP} others", "count": rest}] if rest else [])


def _local(timestamp, now: datetime) -> datetime | None:
    """An entry's time in the zone of *now*, or ``None`` when it cannot be read."""
    try:
        moment = datetime.fromisoformat(str(timestamp).replace(",", "."))
    except ValueError:
        return None
    return moment.replace(tzinfo=now.tzinfo) if moment.tzinfo is None else moment.astimezone(now.tzinfo)
