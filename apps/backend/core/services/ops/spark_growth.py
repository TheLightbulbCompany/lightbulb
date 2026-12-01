"""Growth snapshots for Spark's landing traffic and released installs."""

import json
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from core.services.ops.growth import _parse_ts

LOOKBACK_DAYS = 91
ROW_CAP = {"growth_web": 50_000, "growth_installs": 5_000, "growth_voice": 50_000}
_LABELS = (
    "Website visitors",
    "Download clickers",
    "Installs",
    "Signed in",
    "Setup done",
    "First conversation",
    "Trial started",
    "Paid",
)
_TASK_BUCKETS = (("lt5m", 300), ("lt30m", 1800), ("lt2h", 7200), ("lt24h", 86400))


def queries(where: str, release: str) -> dict[str, str]:
    recent = f"timestamp >= now() - interval {LOOKBACK_DAYS} day and timestamp <= now()"
    web = f"""
        select if(coalesce(toString(person_id), '') in ('', '00000000-0000-0000-0000-000000000000'),
                  concat('browser:', distinct_id), toString(person_id)),
               timestamp, if(event = '$pageview', 'visit', 'download')
        from events where {where}
          and properties.$host in ('thelightbulb.company', 'www.thelightbulb.company')
          and properties.$pathname in ('/', '/os', '/os/')
          and event in ('$pageview', 'spark_download_clicked')
          and distinct_id != '' and {recent}
        limit {ROW_CAP["growth_web"]}"""

    install_id = "nullIf(toString(properties.install_id), '')"
    stages = (
        "e.event = 'onboarding_completed'",
        "e.event = 'task_started' and e.source = 'typed'",
        "e.event = 'task_completed' and e.source != 'automation'",
    )
    milestones = ",\n".join(f"minOrNullIf(e.timestamp, ({stage}) and e.timestamp >= l.launch)" for stage in stages)
    installs = f"""
        select l.iid, l.launch, {milestones}, p.referrer, p.channel, p.touch, p.heard
        from (
          select {install_id} as iid, min(timestamp) as launch, argMin(person_id, timestamp) as pid
          from events
          where event = 'app_first_launch' and {where} and {release}
            and properties.product = 'spark' and {install_id} is not null and timestamp <= now()
          group by iid having launch >= now() - interval {LOOKBACK_DAYS} day
        ) as l
        left join (
          select {install_id} as iid, timestamp, event, coalesce(toString(properties.source), '') as source
          from events where {where} and properties.product = 'spark' and {recent}
            and {install_id} is not null and event in ('onboarding_completed', 'task_started', 'task_completed')
        ) as e on l.iid = e.iid
        left join (
          select id, toString(properties.spark_referrer) as referrer,
            toString(properties.spark_channel) as channel,
            toString(properties.spark_first_touch) as touch,
            toString(properties.spark_heard_from) as heard
          from persons
        ) as p on p.id = l.pid
        group by l.iid, l.launch, p.referrer, p.channel, p.touch, p.heard
        order by l.launch desc limit {ROW_CAP["growth_installs"]}"""
    # Voice ends are account events. The server has no installation ID for them.
    voice = f"""
        select distinct_id, timestamp from events
        where {where} and properties.product = 'spark' and {recent}
          and startsWith(distinct_id, 'user_') and event = 'voice_session_ended'
          and toInt(properties.seconds) > 0 and coalesce(toString(properties.ended_reason), '') != 'signed_out'
        limit {ROW_CAP["growth_voice"]}"""
    return {"growth_web": web, "growth_installs": installs, "growth_voice": voice}


def covers(as_of: datetime, cutoff: datetime, days: int) -> bool:
    return as_of - timedelta(days=LOOKBACK_DAYS) <= cutoff - timedelta(days=days) <= cutoff <= as_of


def channel(referrer, campaign, raw_touch, heard, launch: datetime) -> str:
    if referrer:
        return "referral"
    utm = None
    if raw_touch:
        try:
            touch = json.loads(raw_touch)
            if isinstance(touch, dict) and (at := _parse_ts(touch.get("at"))) and at <= launch:
                utm = touch.get("utm_source")
        except (TypeError, ValueError):
            pass
    answer = heard if heard not in ("skipped", "not answered") else None
    return campaign or utm or answer or "unknown"


def _install_accounts(accounts: list[dict] | None) -> dict:
    owners = defaultdict(list)
    for account in accounts or ():
        for iid in account.get("os_install_ids") or ():
            owners[iid].append(account)
    # DynamoDB records current links, without a timestamp or a unique-owner constraint.
    return {iid: rows[0] for iid, rows in owners.items() if len(rows) == 1}


def _epoch(value) -> datetime | None:
    return datetime.fromtimestamp(int(value), timezone.utc) if value is not None else None


def derive(
    web: list | None,
    installs: list | None,
    cutoff: datetime,
    days: int,
    *,
    accounts: list | None = None,
    payments: list | None = None,
    voice: list | None = None,
) -> dict:
    """Count reached steps and same-identity overlap independently."""
    start = cutoff - timedelta(days=days)
    reached = [
        set() if available else None
        for available in (
            web is not None,
            web is not None,
            installs is not None,
            installs is not None and accounts is not None,
            installs is not None,
            installs is not None and accounts is not None and voice is not None,
            installs is not None and accounts is not None,
            installs is not None and accounts is not None and payments is not None,
        )
    ]
    channels = Counter()
    task_buckets = Counter()
    if web is not None:
        for person, stamp, action in web:
            if start <= _parse_ts(stamp) <= cutoff:
                reached[0 if action == "visit" else 1].add(person)

    owners = _install_accounts(accounts)
    first_paid = {row["user_id"]: _epoch(row["paid_at"]) for row in payments or ()}
    voice_by_user = defaultdict(list)
    for uid, stamp in voice or ():
        if (at := _parse_ts(stamp)) and at <= cutoff:
            voice_by_user[uid].append(at)
    for stamps in voice_by_user.values():
        stamps.sort()

    for iid, raw_launch, setup, typed, task, referrer, campaign, touch, heard in installs or ():
        launch = _parse_ts(raw_launch)
        if launch is None or not start <= launch <= cutoff:
            continue
        reached[2].add(iid)
        channels[channel(referrer, campaign, touch, heard, launch)] += 1
        owner = owners.get(iid)
        uid = owner["user_id"] if owner else None
        if uid:
            reached[3].add(iid)

        stamps = voice_by_user.get(uid, [])
        first_voice = bisect_left(stamps, launch)
        if reached[5] is not None and (_in_window(typed, launch, cutoff) or first_voice < len(stamps)):
            reached[5].add(iid)
        if _in_window(setup, launch, cutoff):
            reached[4].add(iid)
        if owner:
            trial_at = _epoch(owner.get("os_trial_started_at"))
            if trial_at and launch <= trial_at <= cutoff:
                reached[6].add(iid)
            paid_at = first_paid.get(uid)
            if paid_at and launch <= paid_at <= cutoff:
                reached[7].add(iid)

        if cutoff - launch >= timedelta(days=1):
            elapsed = (_parse_ts(task) - launch).total_seconds() if _in_window(task, launch, cutoff) else None
            bucket = next(
                (b for b, seconds in _TASK_BUCKETS if elapsed is not None and elapsed < seconds),
                "unobserved" if elapsed is None else "later",
            )
            task_buckets[bucket] += 1

    steps = []
    for i, (label, identities) in enumerate(zip(_LABELS, reached)):
        previous = reached[i - 1] if i not in (0, 2) else None
        overlap = (
            {"k": len(previous & identities), "n": len(previous)}
            if previous is not None and identities is not None
            else None
        )
        steps.append({"label": label, "n": None if identities is None else len(identities), "of_prev": overlap})
    return {
        "through": cutoff.isoformat(),
        "steps": steps,
        "channels": [
            {"channel": name, "installs": count}
            for name, count in sorted(channels.items(), key=lambda item: (-item[1], item[0]))
        ]
        if installs is not None
        else None,
        "time_to_first_task": [
            {"bucket": name, "k": task_buckets[name], "n": task_buckets.total()}
            for name in (*(name for name, _ in _TASK_BUCKETS), "later", "unobserved")
        ]
        if installs is not None
        else None,
    }


def _in_window(raw, begin: datetime, end: datetime) -> bool:
    at = _parse_ts(raw)
    return at is not None and begin <= at <= end
