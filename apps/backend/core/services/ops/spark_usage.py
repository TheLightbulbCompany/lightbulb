"""Overview and Usage metrics from UTC hourly conversation buckets and account facts."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from core.services.ops.spark_accounts import Account

_WEEK = timedelta(weeks=1)
_WEEKS_SHOWN = 12


@dataclass(frozen=True)
class _Bucket:
    at: datetime
    voice: int
    seconds: int
    typed: int

    @property
    def count(self) -> int:
        return self.voice + self.typed


def activity_end(now: datetime) -> datetime:
    # An hourly row cannot be split at a fractional hour. Use only completed UTC hours.
    return now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def _week(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _weeks(end: datetime) -> list[date]:
    current = _week(end.date())
    return [current - i * _WEEK for i in reversed(range(_WEEKS_SHOWN))]


@dataclass
class _Activity:
    email: str | None = None
    email_at: datetime | None = None
    buckets: list[_Bucket] = field(default_factory=list)


# Keep anonymous PostHog person IDs distinct from Clerk user IDs.
def _people_activity(rows: list[list], end: datetime) -> dict[tuple[str, str], _Activity]:
    buckets = []
    uids = {}
    for row in rows:
        try:
            person, uid, email, day, hour, voice, seconds, typed = row
            at = datetime.combine(date.fromisoformat(day), time(hour, tzinfo=UTC))
        except (TypeError, ValueError):
            continue
        if not isinstance(person, str) or not person:
            continue
        if any(type(value) is not int or value < 0 for value in (voice, seconds, typed)):
            continue
        bucket = _Bucket(at, voice, seconds, typed)
        if not bucket.count or at > end:
            continue
        # Identity from the open hour can link older activity without contributing counts.
        if isinstance(uid, str) and uid:
            uids[person] = uid
        if at < end:
            buckets.append((person, email, bucket))

    people = defaultdict(_Activity)
    for person, email, bucket in buckets:
        key = ("uid", uids[person]) if person in uids else ("person", person)
        activity = people[key]
        activity.buckets.append(bucket)
        if isinstance(email, str) and email and (activity.email_at is None or bucket.at >= activity.email_at):
            activity.email = email
            activity.email_at = bucket.at
    return people


def _window(buckets: list[_Bucket], start: datetime, end: datetime) -> list[_Bucket]:
    return [row for row in buckets if start <= row.at < end]


def _cohorts(weeks: list[date], starts: dict[date, list[tuple[str, set[date]]]]) -> list[dict]:
    cohorts = []
    for week in weeks:
        members = starts.get(week)
        if not members:
            continue
        cells = []
        for offset in range(_WEEKS_SHOWN):
            target = week + offset * _WEEK
            cell = None
            if target < weeks[-1]:
                cell = {"k": sum(target in active for _, active in members), "n": len(members)}
            cells.append(cell)
        cohorts.append(
            {
                "week": week.isoformat(),
                "size": len(members),
                "people": sorted(name for name, _ in members),
                "cells": cells,
            }
        )
    return cohorts


def _retention(starts: dict[date, list[tuple[str, set[date]]]], offset: int, current_week: date) -> dict | None:
    returned = eligible = 0
    for week, members in starts.items():
        target = week + offset * _WEEK
        if target < current_week:
            eligible += len(members)
            returned += sum(target in active for _, active in members)
    return {"k": returned, "n": eligible} if eligible else None


def overview(
    rows: list[list], accounts: list[Account], now: datetime, days: int, *, activity_as_of: datetime | None = None
) -> dict:
    """Compare adjacent rolling periods ending at the last completed activity hour.

    Weekly activity and retention use the snapshot's UTC Monday boundaries,
    while account counts use the actual request time.
    """
    end = activity_end(activity_as_of or now)
    period = timedelta(days=days)
    start = end - period
    weeks = _weeks(end)
    weekly = {
        week: {"week": week.isoformat(), "new": 0, "returning": 0, "partial": week == weeks[-1]} for week in weeks
    }
    tiles = {name: {"value": 0, "prev": 0} for name in ("active", "new", "conversations", "voice_min")}
    starts = defaultdict(list)
    now_ts = now.timestamp()
    account_by_uid = {account["user_id"]: account for account in accounts if account["created"] <= now_ts}
    people = []
    attention = []
    for (kind, identity), activity in _people_activity(rows, end).items():
        buckets = activity.buckets
        first = min(row.at for row in buckets)
        first_week = _week(first.date())
        active_weeks = {_week(row.at.date()) for row in buckets}
        account = account_by_uid.get(identity) if kind == "uid" else None
        name = (account["email"] if account else None) or activity.email or identity
        starts[first_week].append((name, active_weeks))
        for week in active_weeks & weekly.keys():
            weekly[week]["new" if week == first_week else "returning"] += 1
        current = _window(buckets, start, end)
        previous = _window(buckets, start - period, start)
        current_count = sum(row.count for row in current)
        previous_count = sum(row.count for row in previous)
        tiles["active"]["value"] += bool(current)
        tiles["active"]["prev"] += bool(previous)
        tiles["new"]["value"] += first >= start
        tiles["new"]["prev"] += start - period <= first < start
        tiles["conversations"]["value"] += current_count
        tiles["conversations"]["prev"] += previous_count
        seconds = sum(row.seconds for row in current)
        tiles["voice_min"]["value"] += seconds
        tiles["voice_min"]["prev"] += sum(row.seconds for row in previous)
        trend = "flat"
        if first >= start:
            trend = "new"
        elif current_count != previous_count:
            trend = "up" if current_count > previous_count else "down"
        people.append(
            {
                "email": (account["email"] if account else None) or activity.email,
                "user_id": identity if kind == "uid" else None,
                "status": account["status"] if account else None,
                "first": first.date().isoformat(),
                "last": max(row.at for row in buckets).date().isoformat(),
                "conversations": current_count,
                "days_active": len({row.at.date() for row in current}),
                "voice_min": seconds / 60,
                "trend": trend,
            }
        )

    tiles["users"] = {
        "value": len(account_by_uid),
        "prev": sum(account["created"] <= now_ts - period.total_seconds() for account in account_by_uid.values()),
    }
    tiles["trials"] = {
        "value": sum(account["status"] == "trial" for account in account_by_uid.values()),
        "prev": None,
    }
    tiles["paying"] = {"value": sum(account["paying"] for account in account_by_uid.values()), "prev": None}
    for comparison in ("value", "prev"):
        tiles["voice_min"][comparison] /= 60
    if tiles["active"]["value"] < tiles["active"]["prev"]:
        attention.append(
            f"Active people fell from {tiles['active']['prev']} to {tiles['active']['value']} "
            f"compared with the previous {days} days."
        )
    active_uids = {person["user_id"] for person in people}
    for uid, account in sorted(account_by_uid.items()):
        if uid in active_uids:
            continue
        email = account["email"] or None
        people.append(
            {
                "email": email,
                "user_id": uid,
                "status": account["status"],
                "first": None,
                "last": None,
                "conversations": 0,
                "days_active": 0,
                "voice_min": 0,
                "trend": "flat",
            }
        )
        if account["created"] <= end.timestamp() - timedelta(days=3).total_seconds():
            attention.append(
                f"{email or uid} has had no conversations in three or more days since creating an account."
            )

    people.sort(key=lambda person: (-person["conversations"], person["email"] or "", person["user_id"] or ""))
    cohorts = _cohorts(weeks, starts)
    for cohort in cohorts:
        for offset, cell in enumerate(cohort["cells"]):
            if cell and cell["k"] == 0 and cell["n"] >= 2:
                attention.append(
                    f"None of the {cell['n']} people who started the week of {cohort['week']} "
                    f"returned in week {offset}."
                )
    return {
        "days": days,
        "tiles": tiles,
        "w1": _retention(starts, 1, weeks[-1]),
        "m1": _retention(starts, 4, weeks[-1]),
        "weekly": list(weekly.values()),
        "cohorts": cohorts,
        "people": people,
        "attention": attention,
    }


def usage(rows: list[list], now: datetime, days: int) -> dict:
    """Summarize the selected period, counting active days per person per UTC week.

    Days in weeks that intersect the range are clipped to its bounds. Comebacks
    use the latest complete UTC week as of the activity snapshot.
    """
    end = activity_end(now)
    start = end - timedelta(days=days)
    latest_full_week = _week(end.date()) - _WEEK
    preceding_week = latest_full_week - _WEEK
    weekly = {}
    week = _week(start.date())
    while datetime.combine(week, time.min, tzinfo=UTC) < end:
        weekly[week] = {"week": week.isoformat(), "conversations": 0, "voice_min": 0, "typed": 0, "people": 0}
        week += _WEEK

    days_active = {str(count): 0 for count in range(1, 8)}
    by_hour = [0] * 24
    voice = typed = comebacks = 0
    for activity in _people_activity(rows, end).values():
        active_weeks = {_week(row.at.date()) for row in activity.buckets}
        if (
            latest_full_week in active_weeks
            and preceding_week not in active_weeks
            and min(active_weeks) < preceding_week
        ):
            comebacks += 1
        days_by_week = defaultdict(set)
        for row in _window(activity.buckets, start, end):
            day = row.at.date()
            week = _week(day)
            weekly[week]["conversations"] += row.count
            weekly[week]["voice_min"] += row.seconds
            weekly[week]["typed"] += row.typed
            by_hour[row.at.hour] += row.count
            voice += row.voice
            typed += row.typed
            days_by_week[week].add(day)
        for week, active_days in days_by_week.items():
            weekly[week]["people"] += 1
            days_active[str(len(active_days))] += 1

    for total in weekly.values():
        total["voice_min"] /= 60
    samples = sum(days_active.values())
    return {
        "days": days,
        "weekly": list(weekly.values()),
        "days_active": days_active,
        "habit": sum(int(count) * frequency for count, frequency in days_active.items()) / samples if samples else None,
        "by_hour": by_hour,
        "voice_vs_typed": {"voice": voice, "typed": typed},
        "comebacks": comebacks,
    }
