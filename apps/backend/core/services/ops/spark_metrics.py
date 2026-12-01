"""Spark product metrics for the admin console: HogQL run as saved PostHog endpoints, cached.

Events come from the desktop app via POST /os/event (core/observability/spark_events.py) and from
the server (subscription_*, ...). Every query is scoped to its environment and bounded by time.
By default queries exclude team accounts using the DynamoDB account snapshot and PostHog person mappings.
Legacy usage queries need an account (``_account_filter``). Conversations, installs, and download
clicks can include anonymous people.

Identity: pre-sign-in events are under the install id, aliased to the Clerk user at sign-in, so
everything per-user keys on HogQL ``person_id``. Installs = persons with an ``app_first_launch`` that carries an app_version (a released app).
A "human task" = task_completed whose ``source`` is missing or != 'automation'. Weeks are UTC,
Monday start; the current week is flagged ``partial``.

A failed query degrades only the sections built from it: ``data["unavailable"]`` lists their top-level keys and
``compute`` returns the failed query names (PostHog unset -> data=None).
"""

from __future__ import annotations

import asyncio
import math
import re
import statistics
import time
from collections import Counter
from collections.abc import Callable, Coroutine
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Any, NamedTuple

from core.config import settings
from core.services import posthog_admin
from core.services.ops import envelope as env
from core.services.ops import spark_accounts, spark_growth, spark_money, spark_quality, spark_usage
from core.services.ops.growth import _hogql_filter, _monday, _parse_ts, _utc_date, _weeks

WEEKS = 12
INSTALL_DAYS = 84  # install scan window (12 weeks); event scans use 90d so day-29 follow-ups fit
OK_TTL_S, FAIL_TTL_S = 300, 60
# Each query is a saved PostHog endpoint (posthog_admin.endpoint), recomputed by PostHog every 15 minutes and answered
# from the stored result. One that is not computed yet (just published, or its computation failed) runs live, and
# PostHog runs 3 live queries at once per project and makes the rest wait (posthog.com/docs/api/queries, read
# 2026-11-26): sent all together, the waiting ones used up their client timeout in PostHog's line and their sections
# showed "couldn't load" although every query finished. So we send 3 at a time and a query's timeout covers only its
# own run (PostHog caps a run at 10s). BUDGET_S bounds the whole load: the API gateway in front of the backend gives up
# at 30 seconds (api-stack.ts) and then the page gets nothing, so a query still running at the budget is cut off and
# reported as a timeout, like one that could not start. That happens on the first load after a query changes, while
# its endpoints run live; the next load, a minute later, reads the stored results.
PARALLEL, QUERY_TIMEOUT_S, BUDGET_S = 3, 15.0, 25.0
INSTALL_CAP = 5000
CONVERSATION_CAP = 50_000
VOICE_COST_CAP = 50_000
TRIAL_DAYS, TRIAL_MINUTES = 7, 120  # the trial: ends at whichever comes first (PR #5442 sends `days` on trial_started)
TRIAL_WINDOW_DAYS = 60
BUCKETS = (("lt5m", 5), ("lt30m", 30), ("lt2h", 120), ("lt24h", 1440))  # minutes: launch -> first human task
STEP_ORDER = ("sign_in", "brain", "permissions", "say_hi")
D7_LABEL = "activated d7 (installs 7d+ old)"
STEPS = ("signin", "brain", "permission", "onboarding", "first task", "activated d7", "subscribed")

# Failed query -> the top-level payload keys built from it (see derive).
QUERY_KEYS: dict[str, tuple[str, ...]] = {
    "conversations": ("overview", "usage"),
    "doers_weekly": ("wad",),
    "doers_7d": ("wad",),
    "installs": ("cohorts", "funnel", "channels", "people", "time_to_first_task", "heard_from", "truncated"),
    "success_provider": ("success",),
    "problems": ("success", "brain_unavailable_installs_24h"),
    "quality": ("quality",),
    "growth_web": (),  # Growth reports availability per step.
    "growth_installs": (),
    "growth_voice": (),
    "growth_channels": (),
    "voice_monthly": ("money",),
    "voice_cost": (),  # Money exposes availability for each source separately.
    "subs": ("money",),
    "setup_steps": ("setup",),
    "tasks_unfinished": ("setup",),
    "signals": ("signals",),
    "trials": ("trials",),
    "invites": ("invites",),
}

_SAFE_ID = re.compile(r"^[A-Za-z0-9_\-]+$")
_UTC_DAY = "toDate(toTimeZone(timestamp, 'UTC'))"
_UTC_WEEK = "toStartOfWeek(toTimeZone(timestamp, 'UTC'), 1)"


def _internal_filter(excluded_ids: frozenset[str] | None = None) -> str:
    """Exclude team and test accounts by person, including any aliased pre-sign-in events."""
    filters = [
        "person_id not in (select id from persons "
        "where endsWith(lower(toString(properties.email)), '@thelightbulb.company'))"
    ]
    if excluded_ids is None:
        excluded_ids = settings.spark_internal_user_ids
    ids = sorted(i for i in excluded_ids if _SAFE_ID.fullmatch(i))
    # The direct distinct ID also covers events whose person mapping has not reached PostHog yet.
    if ids:
        id_list = ", ".join(repr(i) for i in ids)
        filters.extend(
            (
                f"distinct_id not in ({id_list})",
                f"person_id not in (select person_id from person_distinct_ids where distinct_id in ({id_list}))",
            )
        )
    if historical_hashes := spark_accounts.historical_test_id_hashes():
        # HogQL SHA256 returns lowercase hex, matching hashlib.sha256().hexdigest().
        hash_list = ", ".join(repr(digest) for digest in sorted(historical_hashes))
        filters.extend(
            (
                f"SHA256(distinct_id) not in ({hash_list})",
                "person_id not in (select person_id from person_distinct_ids "
                f"where SHA256(distinct_id) in ({hash_list}))",
            )
        )
    return " and ".join(filters)


def _account_filter() -> str:
    """Count only people with an account: their person owns a Clerk user id (``user_...``, the distinct id the
    backend captures signed-in events under, routers/os.py post_event). An install that never signed in is a
    person with only its random uuid, so it is not counted; once the person signs in, the backend aliases the
    install id onto the account and the earlier events count."""
    return "person_id in (select person_id from person_distinct_ids where startsWith(distinct_id, 'user_'))"


def _release_install() -> str:
    """A first launch of a RELEASED app: released apps always send app_version, an engine run from source does not.
    app_first_launch is one event per installation, so this is an install-level rule."""
    return "coalesce(toString(properties.app_version), '') != ''"


def _human(p: str = "") -> str:
    return f"{p}event = 'task_completed' and coalesce(toString({p}properties.source), '') != 'automation'"


def build_queries(include_team: bool = False, *, excluded_ids: frozenset[str] | None = None) -> dict[str, str]:
    environment = _hogql_filter(settings.ENVIRONMENT or "")
    w = environment
    excluded = "" if include_team else _internal_filter(excluded_ids)
    if excluded:
        w = f"{w} and {excluded}"
    referrer_where = f" where {excluded}" if excluded else ""
    # Retain invitee totals when a referrer is excluded or cannot be resolved.
    referrer = "f.ref" if include_team else "coalesce(d.distinct_id, '')"
    wa = f"{w} and {_account_filter()}"  # legacy usage queries need an account
    human = _human()
    plat = "coalesce(nullIf(toString(properties.platform), ''), 'unknown')"
    ver = "coalesce(nullIf(toString(properties.app_version), ''), 'unknown')"
    tasks = "event in ('task_completed', 'task_failed')"
    h = _human("e.")
    after = "e.timestamp >= l.launch"
    e_day = "toDate(toTimeZone(e.timestamp, 'UTC'))"
    return {
        **spark_growth.queries(w, _release_install()),
        # Doers, weekly: persons with a human task on >= 2 distinct UTC days in the UTC week.
        "doers_weekly": f"""
            select wk, count() from (
              select {_UTC_WEEK} as wk, person_id from events
              where {human} and {wa} and timestamp >= now() - interval {WEEKS} week
              group by wk, person_id having uniq({_UTC_DAY}) >= 2)
            group by wk limit 100""",
        # Doers, rolling: same definition over the last 7 days (period 'last7') and the 7 before ('prev7').
        "doers_7d": f"""
            select period, count() from (
              select person_id, if(timestamp >= now() - interval 7 day, 'last7', 'prev7') as period from events
              where {human} and {wa} and timestamp >= now() - interval 14 day
              group by person_id, period having uniq({_UTC_DAY}) >= 2)
            group by period limit 10""",
        # One row per install-person (launch in the last 84d), newest first. Funnel, cohorts, channels and
        # the people table are all derived from it in Python. Every event counts only at/after the person's
        # launch (`after`). Columns: launch, platform, first app_version, brain provider (latest), channel,
        # email, then: has_account (signed in = the person owns a Clerk id, whatever the event order), counts: brain_chosen, accessibility permission, onboarding, human tasks,
        # human tasks within 24h of launch (activated_24h), distinct UTC days with a human task within 7d of
        # launch (activated_d7 = >= 2), human tasks on days 22-28 after launch (week 4), spark subscription,
        # the last human-task UTC day, the first human task after launch (valid only when human tasks > 0),
        # onboarding_step permissions completed (either platform), and spark_heard_from.
        "installs": f"""
            select l.launch, l.platform, l.version,
              argMaxIf(toString(e.properties.provider), e.timestamp, e.event = 'brain_chosen' and {after}),
              p.channel, coalesce(p.email, ''),
              l.has_account,
              countIf(e.event = 'brain_chosen' and {after}),
              countIf(e.event = 'permission_granted' and toString(e.properties.permission) = 'accessibility' and {after}),
              countIf(e.event = 'onboarding_completed' and {after}),
              countIf({h} and {after}),
              countIf({h} and {after} and e.timestamp <= l.launch + interval 24 hour),
              uniqIf({e_day}, {h} and {after} and e.timestamp < l.launch + interval 7 day),
              countIf({h} and e.timestamp >= l.launch + interval 22 day and e.timestamp < l.launch + interval 29 day),
              countIf(e.event = 'subscription_started' and toString(e.properties.product) = 'spark' and {after}),
              toString(maxIf({e_day}, {h} and {after})),
              minIf(e.timestamp, {h} and {after}),
              countIf(e.event = 'onboarding_step' and toString(e.properties.step) = 'permissions'
                      and toString(e.properties.action) = 'completed' and {after}),
              p.heard
            from (select person_id, min(timestamp) as launch,
                    argMin({plat}, timestamp) as platform, argMin({ver}, timestamp) as version,
                    if({_account_filter()}, 1, 0) as has_account
                  from events where event = 'app_first_launch' and {w} and {_release_install()}
                  group by person_id having launch >= now() - interval {INSTALL_DAYS} day) as l
            left join (select id, toString(properties.email) as email,
                         coalesce(nullIf(toString(properties.spark_channel), ''),
                                  nullIf(toString(properties.$initial_utm_source), ''), 'unknown') as channel,
                         coalesce(nullIf(toString(properties.spark_heard_from), ''), 'not answered') as heard
                       from persons) as p on p.id = l.person_id
            left join (select person_id, event, timestamp, properties from events
                       where event in ('brain_chosen', 'permission_granted', 'onboarding_completed',
                                       'task_completed', 'subscription_started', 'onboarding_step')
                         and {w} and timestamp >= now() - interval 90 day
                         and (event not in ('task_completed', 'subscription_started') or {_account_filter()})) as e
              on l.person_id = e.person_id
            group by l.person_id, l.launch, l.platform, l.version, l.has_account, p.channel, p.email, p.heard
            order by l.launch desc limit {INSTALL_CAP}""",
        # Legacy Usage brain breakdown over 30 days, keyed by the latest brain choice.
        "success_provider": f"""
            select coalesce(nullIf(p.provider, ''), 'unknown') as k, countIf({_human("t.")}), countIf(t.event = 'task_failed')
            from (select person_id, event, properties from events where {tasks} and {wa}
                  and timestamp >= now() - interval 30 day) as t
            left join (select person_id, argMax(toString(properties.provider), timestamp) as provider from events
                       where event = 'brain_chosen' and {wa} and timestamp >= now() - interval 180 day
                       group by person_id) as p on t.person_id = p.person_id
            group by k limit 50""",
        "quality": spark_quality.query(w, _account_filter()),
        # Last 7d: task_failed by reason and problem_raised by kind, with the distinct installs
        # (properties.install_id) that raised each in the last 24h (brain.unavailable -> headline).
        "problems": f"""
            select event, coalesce(nullIf(toString(if(event = 'task_failed', properties.reason, properties.kind)), ''), 'unknown') as k,
              count(), uniqIf(toString(properties.install_id), timestamp >= now() - interval 24 hour)
            from events where event in ('task_failed', 'problem_raised') and {wa} and timestamp >= now() - interval 7 day
            group by event, k order by count() desc limit 200""",
        # The app event bridge release-gates typed starts. Server voice ends have an optional app_version and
        # are emitted once per session. A signed_out close is personless because the account is being deleted.
        # The 400d scan supports first-conversation metrics while it covers the full history of these events.
        "conversations": f"""
            select c.person_id, coalesce(d.uid, '') as uid, coalesce(p.email, '') as email,
              c.day, c.hour, c.voice_sessions, c.voice_s, c.typed
            from (select person_id, toString({_UTC_DAY}) as day,
                    toHour(toTimeZone(timestamp, 'UTC')) as hour,
                    countIf(event = 'voice_session_ended') as voice_sessions,
                    sumIf(toInt(properties.seconds), event = 'voice_session_ended') as voice_s,
                    countIf(event = 'task_started') as typed
                  from events
                  where {w} and toString(properties.product) = 'spark'
                    and timestamp >= now() - interval 400 day
                    and ((event = 'voice_session_ended' and toInt(properties.seconds) > 0
                          and coalesce(toString(properties.ended_reason), '') != 'signed_out')
                         or (event = 'task_started' and toString(properties.source) = 'typed'))
                  group by person_id, day, hour) as c
            left join (select person_id, max(distinct_id) as uid from person_distinct_ids
                       where startsWith(distinct_id, 'user_') group by person_id) as d on d.person_id = c.person_id
            left join (select id, toString(properties.email) as email from persons) as p on p.id = c.person_id
            limit {CONVERSATION_CAP}""",
        # Voice per Clerk user, UTC day, and pricing provenance. Preserve unpriced groups for estimation.
        "voice_cost": f"""
            select v.person_id, v.uid, coalesce(p.email, ''), v.day, v.seconds, v.cost_usd, v.priced
            from (
                select person_id, distinct_id as uid, toString({_UTC_DAY}) as day,
                  sum(toInt(properties.seconds)) as seconds,
                  sum(toFloatOrNull(toString(properties.cost_usd))) as cost_usd,
                  if(toFloatOrNull(toString(properties.cost_usd)) is null, 'unpriced',
                     coalesce(nullIf(toString(properties.priced), ''), 'estimate')) as priced
                from events
                where event = 'voice_session_ended' and toString(properties.product) = 'spark'
                  and startsWith(distinct_id, 'user_') and {w}
                  and timestamp >= toStartOfDay(toTimeZone(now(), 'UTC')) - interval 179 day
                group by person_id, uid, day, priced
            ) as v
            left join (select id, toString(properties.email) as email from persons) as p on p.id = v.person_id
            limit {VOICE_COST_CAP}""",
        # Voice per person and UTC month (6 months): seconds = sum(voice_session_ended.seconds), sessions.
        # Minutes = seconds / 60; cost = minutes x SPARK_VOICE_USD_PER_MIN (an estimate).
        "voice_monthly": f"""
            select toString(toStartOfMonth(toTimeZone(v.timestamp, 'UTC'))) as m, v.person_id,
              sum(toInt(v.properties.seconds)), count(), coalesce(p.email, '')
            from (select person_id, timestamp, properties from events where event = 'voice_session_ended'
                  and toString(properties.product) = 'spark' and {wa} and timestamp >= now() - interval 6 month) as v
            left join (select id, toString(properties.email) as email from persons) as p on p.id = v.person_id
            group by m, v.person_id, p.email limit 20000""",
        # Money facts per person, oldest first (12 months): the latest subscription_updated.status_to is the
        # status; no update but a subscription_started = unknown (data before the updates existed); the month
        # is the UTC month of the event. Trial -> paid and cancellations are derived from these rows.
        "subs": f"""
            select person_id, event, toString(toStartOfMonth(toTimeZone(timestamp, 'UTC'))),
              coalesce(toString(properties.status_to), ''), coalesce(toString(properties.reason), ''),
              coalesce(toString(properties.feedback), '')
            from events
            where event in ('account_created', 'subscription_started', 'subscription_updated', 'subscription_cancelled')
              and toString(properties.product) = 'spark'
              and {wa} and timestamp >= now() - interval 12 month
            order by timestamp limit 50000""",
        # Setup, last 30d: distinct persons by event, key (step / reason / permission) and action.
        "setup_steps": f"""
            select event,
              coalesce(nullIf(toString(multiIf(event = 'onboarding_step', properties.step,
                event = 'brain_signin_failed', properties.reason, properties.permission)), ''), 'unknown') as k,
              if(event = 'onboarding_step', coalesce(toString(properties.action), ''), '') as a, uniq(person_id)
            from events
            where event in ('onboarding_step', 'brain_signin_failed', 'permission_prompted', 'permission_denied')
              and {wa} and timestamp >= now() - interval 30 day
            group by event, k, a limit 200""",
        # Last 30d, tasks started (not automation) >= 30 min ago: n; those with no task_completed/task_failed
        # or task_stopped carrying the same task_id: k. One row: (k, n).
        "tasks_unfinished": f"""
            select countIf(fin = 0), count() from (
              select toString(properties.task_id) as tid,
                countIf(event = 'task_started' and coalesce(toString(properties.source), '') != 'automation') as st,
                minIf(timestamp, event = 'task_started') as first_start,
                countIf(event in ('task_completed', 'task_failed', 'task_stopped')) as fin
              from events
              where event in ('task_started', 'task_completed', 'task_failed', 'task_stopped')
                and {wa} and timestamp >= now() - interval 30 day and toString(properties.task_id) != ''
              group by tid having st > 0 and first_start < now() - interval 30 minute) limit 1""",
        # Last 30d, one row per (event, key): event, key, count, distinct persons, persons in the last 7d, persons
        # with full access (voice only). Key: task_stopped.how, automation_fired '<ok>/<brain>', feature_used.feature,
        # voice_session_ended.kind, app_opened/update_installed version, else '-'. task_started = human tasks (n of
        # the stop share); problem_raised only kind crash. The first half adds one exact TOTAL row (key '*') for
        # automation_fired and voice_session_ended: distinct people cannot be summed across keys.
        # derive() turns the rows into the `signals` payload.
        "signals": f"""
            select event, '*' as k, count(), uniq(person_id),
              uniqIf(person_id, timestamp >= now() - interval 7 day),
              uniqIf(person_id, toString(properties.full_access) = 'true')
            from events
            where event in ('automation_fired', 'voice_session_ended')
              and toString(properties.product) = 'spark' and {wa} and timestamp >= now() - interval 30 day
            group by event
            union all
            select event,
              coalesce(nullIf(toString(multiIf(
                event = 'task_stopped', properties.how,
                event = 'automation_fired', concat(toString(properties.ok), '/', toString(properties.brain)),
                event = 'feature_used', properties.feature, event = 'voice_session_ended', properties.kind,
                event = 'app_opened', properties.app_version, event = 'update_installed', properties.to_version, '')), ''), '-') as k,
              count(), uniq(person_id),
              uniqIf(person_id, timestamp >= now() - interval 7 day),
              uniqIf(person_id, toString(properties.full_access) = 'true')
            from events
            where (event in ('task_started', 'task_stopped', 'automation_fired', 'feature_used',
                             'voice_session_ended', 'app_opened', 'update_installed')
                   or (event = 'problem_raised' and toString(properties.kind) = 'crash'))
              and (event != 'task_started' or coalesce(toString(properties.source), '') != 'automation')
              and toString(properties.product) = 'spark' and {wa} and timestamp >= now() - interval 30 day
            group by event, k limit 500""",
        # Trials: one row per person whose `trial_started` (server, once, at the first conversation) is in the last
        # 60d, newest first. Columns: person, email, trial start, days given, account_created (1970 = not seen),
        # voice seconds inside [start, start + days], latest subscription_updated.status_to ('' = none),
        # trial_ended.by ('' = none; server, once, when the end is first enforced), upgrade_clicked after the
        # start, subscription_started after the start.
        "trials": f"""
            select t.person_id, coalesce(p.email, ''), t.started, t.days,
              minIf(e.timestamp, e.event = 'account_created'),
              sumIf(toInt(e.properties.seconds), e.event = 'voice_session_ended'
                    and e.timestamp >= t.started and e.timestamp < t.started + toIntervalDay(t.days)),
              argMaxIf(toString(e.properties.status_to), e.timestamp, e.event = 'subscription_updated'),
              argMaxIf(toString(e.properties.by), e.timestamp, e.event = 'trial_ended' and e.timestamp >= t.started),
              countIf(e.event = 'upgrade_clicked' and e.timestamp >= t.started),
              countIf(e.event = 'subscription_started' and e.timestamp >= t.started)
            from (select person_id, min(timestamp) as started,
                    max(coalesce(toInt(properties.days), {TRIAL_DAYS})) as days
                  from events where event = 'trial_started' and toString(properties.product) = 'spark' and {wa}
                    and timestamp >= now() - interval {TRIAL_WINDOW_DAYS} day
                  group by person_id) as t
            left join (select person_id, event, timestamp, properties from events
                       where event in ('account_created', 'voice_session_ended', 'subscription_updated',
                                       'trial_ended', 'upgrade_clicked', 'subscription_started')
                         and (event = 'upgrade_clicked' or toString(properties.product) = 'spark') and {w}
                         and timestamp >= now() - interval 12 month) as e on e.person_id = t.person_id
            left join (select id, toString(properties.email) as email from persons) as p on p.id = t.person_id
            group by t.person_id, p.email, t.started, t.days
            order by t.started desc limit {INSTALL_CAP}""",
        # Invites, last 60d, rows (kind, referrer user id, referrer email, a, b, c). Kinds: referral_link_copied
        # (a = copies; one row per referrer) and referral_applied (a = days given, to the referrer or the friend: `to` is not
        # "capped", older events have no `to` and count; one row per referrer, the event
        # is on the referrer's person); friend = a person invited (referred_by_applied in the window; the person
        # carries spark_referrer): a = signed in, b = has a human task, c = has a subscription. Per-friend rows.
        "invites": f"""
            select e.event, d.distinct_id, coalesce(p.email, ''),
              toInt64(if(e.event = 'referral_applied', countIf(e.given_to != 'capped'), count())), toInt64(0), toInt64(0)
            from (select person_id, event, coalesce(toString(properties.to), '') as given_to from events
                  where event in ('referral_link_copied', 'referral_applied')
                  and {wa} and timestamp >= now() - interval {TRIAL_WINDOW_DAYS} day) as e
            join (select person_id, distinct_id from person_distinct_ids where startsWith(distinct_id, 'user_')) as d
              on d.person_id = e.person_id
            left join (select id, toString(properties.email) as email from persons) as p on p.id = e.person_id
            group by e.event, d.distinct_id, p.email
            union all
            select 'friend', {referrer}, coalesce(rp.email, ''), toInt64(max(f.acct)),
              toInt64(countIf({h}) > 0), toInt64(countIf(e.event = 'subscription_started') > 0)
            from (select x.person_id as person_id, x.acct as acct, q.ref as ref
                  from (select person_id, if({_account_filter()}, 1, 0) as acct from events
                        where event = 'referred_by_applied' and {w}
                          and timestamp >= now() - interval {TRIAL_WINDOW_DAYS} day group by person_id) as x
                  left join (select id, toString(properties.spark_referrer) as ref from persons) as q
                    on q.id = x.person_id) as f
            left join (select person_id, event, timestamp, properties from events
                       where event in ('task_completed', 'subscription_started') and {wa}
                         and timestamp >= now() - interval 90 day) as e on e.person_id = f.person_id
            left join (select person_id, distinct_id from person_distinct_ids{referrer_where}) as d on d.distinct_id = f.ref
            left join (select id, toString(properties.email) as email from persons) as rp on rp.id = d.person_id
            group by f.person_id, {referrer}, rp.email
            limit 5000""",
    }


def _money(rows: dict[str, list], now: datetime) -> dict:
    """Subscription facts and voice usage. A part is None when its events were never seen ("no data yet")."""
    price = settings.SPARK_PRICE_USD
    rate = getattr(settings, "SPARK_VOICE_USD_PER_MIN", 0.05)
    status, started, created, ever_active, cancels, first_upd = {}, set(), {}, set(), {}, ""
    this = now.strftime("%Y-%m")
    for person, event, month, to, reason, feedback in rows["subs"]:
        month = month[:7]
        if event == "account_created":
            created.setdefault(person, month)
        elif event == "subscription_started":
            started.add(person)
        elif event == "subscription_updated":
            status[person] = to or "other"
            first_upd = first_upd or month  # rows are oldest first
            if to == "active":
                ever_active.add(person)
        elif event == "subscription_cancelled":
            c = cancels.setdefault(month, [0, Counter(), Counter()])
            c[0] += 1
            c[1][reason or "unknown"] += 1
            c[2][feedback or "none"] += 1
    subs = None
    if status:  # no subscription_updated yet = paying cannot be told: no figures, not zeros
        paying = sum(s == "active" for s in status.values())
        by_month = {}
        for person, month in created.items():
            if month < first_upd:  # accounts before status updates existed cannot show their first charge
                continue
            b = by_month.setdefault(month, [0, 0])
            b[0] += person in ever_active
            b[1] += 1
        subs = {
            "paying": paying,
            "mrr_usd": paying * price,
            "unknown": len(started - set(status)),
            # partial: the month of the first status update (earlier conversions are invisible) and this month
            "trial_to_paid": [
                {"month": m, "k": k, "n": n, "partial": m in (first_upd, this)}
                for m, (k, n) in sorted(by_month.items())
            ],
            "cancellations": [
                {
                    "month": m,
                    "count": c[0],
                    "reasons": [{"key": k, "count": n} for k, n in c[1].most_common()],
                    "feedback": [{"key": k, "count": n} for k, n in c[2].most_common()],
                }
                for m, c in sorted(cancels.items())
            ],
        }
    voice = None
    if rows["voice_monthly"]:
        months: dict[str, dict[str, float]] = {}
        emails = {}
        for m, person, secs, _, email in rows["voice_monthly"]:
            months.setdefault(m[:7], {})[person] = float(secs) / 60
            emails[person] = email
        label = lambda p: status.get(p) or ("unknown" if p in started else "none")  # noqa: E731
        voice = {
            "rate_usd_per_min": rate,
            "months": [
                {
                    "month": m,
                    "minutes": round(sum(u.values()), 1),
                    "users": len(u),
                    "p50": round(statistics.median(u.values()), 1),
                    "p90": round(sorted(u.values())[math.ceil(0.9 * len(u)) - 1], 1),
                    "cost_usd": round(sum(u.values()) * rate, 2),
                }
                for m, u in sorted(months.items())
            ],
            "top": [
                {
                    "email": emails[p] or None,
                    "status": label(p),
                    "minutes": round(mins, 1),
                    "cost_usd": round(mins * rate, 2),
                    "margin_usd": round((price if label(p) == "active" else 0) - mins * rate, 2),
                }
                for p, mins in sorted(months.get(this, {}).items(), key=lambda x: -x[1])[:20]
            ],
        }
    return {"price_usd": price, "subs": subs, "voice": voice}


def _kn(k: int, n: int) -> dict:
    return {"k": k, "n": n}


def _setup(rows: dict[str, list]) -> dict | None:
    """Onboarding losses, sign-in failures, permission denials (distinct persons, 30d), tasks never finished.
    None = no onboarding_step ever seen (the app that sends them is not out yet)."""
    seen = {(e, str(k), a): int(n) for e, k, a, n in rows["setup_steps"]}
    if not any(e == "onboarding_step" for e, _, _ in seen):
        return None
    step = lambda s, a: seen.get(("onboarding_step", s, a), 0)  # noqa: E731
    stuck = rows["tasks_unfinished"][0] if rows["tasks_unfinished"] else (0, 0)
    return {
        "steps": [
            {
                "step": s,
                "shown": step(s, "shown"),
                "completed": _kn(step(s, "completed"), step(s, "shown")),
                "skipped": _kn(step(s, "skipped"), step(s, "shown")),
            }
            for s in STEP_ORDER
        ],
        "signin_failures": [
            {"key": k, "count": n}
            for (e, k, _), n in sorted(seen.items(), key=lambda x: -x[1])
            if e == "brain_signin_failed"
        ],
        "permissions": [
            {"permission": p, "prompted": n, "denied": _kn(seen.get(("permission_denied", p, ""), 0), n)}
            for (e, p, _), n in sorted(seen.items())
            if e == "permission_prompted"
        ],
        "unfinished": _kn(int(stuck[0]), int(stuck[1])) if int(stuck[1]) else None,
    }


def _median_p90(xs: list[float]) -> dict | None:
    xs = sorted(xs)
    return (
        {"median": round(statistics.median(xs), 1), "p90": round(xs[math.ceil(0.9 * len(xs)) - 1], 1)} if xs else None
    )


def _trials(rows: list, now: datetime) -> dict | None:
    """People whose trial started in the last 60 days. Status, first match: paying (latest subscription status
    active), ended by minutes / days from the server's `trial_ended.by`, else inferred (>= TRIAL_MINUTES of voice inside
    the window, or the window is over), else running. `inferred` marks a status that has no `trial_ended`.
    The paywall funnel counts, of everyone who started: trial_ended, upgrade_clicked, subscribed (all after the start).
    None = no trial_started seen yet."""
    if not rows:
        return None
    people, mins, to_first, counts, paywall = [], [], [], Counter(), [0, 0, 0]
    for _, email, started, days, created, secs, sub_status, by, clicks, subs in rows:
        start, used = _parse_ts(started), float(secs or 0) / 60
        inferred = by not in ("minutes", "days")
        if sub_status == "active":
            status = "paying"
        elif not inferred:
            status = f"ended-{by}"
        elif used >= TRIAL_MINUTES:
            status = "ended-minutes"
        elif now >= start + timedelta(days=int(days)):
            status = "ended-days"
        else:
            status = "trial"
        counts[status] += 1
        paywall[0] += not inferred
        paywall[1] += int(clicks) > 0
        paywall[2] += int(subs) > 0 or sub_status == "active"
        mins.append(used)
        made = _parse_ts(created)
        if made and made.year > 2000 and made <= start:
            to_first.append((start - made).total_seconds() / 3600)
        if len(people) < 100:
            people.append(
                {
                    "email": email or None,
                    "started": start.date().isoformat(),
                    "minutes": round(used, 1),
                    "status": status,
                    "inferred": inferred and status.startswith("ended"),
                }
            )
    n = len(rows)
    return {
        "started": n,
        "running": counts["trial"],
        "ended_minutes": counts["ended-minutes"],
        "ended_days": counts["ended-days"],
        "subscribed": _kn(counts["paying"], n),
        "paywall": {"saw": _kn(paywall[0], n), "clicked": _kn(paywall[1], n), "subscribed": _kn(paywall[2], n)},
        "minutes": _median_p90(mins),
        "hours_to_first_conversation": round(statistics.median(to_first), 1) if to_first else None,
        "people": people,
        "truncated": n >= INSTALL_CAP,  # the query's row cap: the oldest trials are missing from every figure
    }


def _invites(rows: list) -> dict | None:
    """Invites over the last 60 days from the `invites` rows. None = nothing seen yet."""
    if not rows:
        return None
    refs: dict[str, dict] = {}
    friends = [0, 0, 0, 0]  # invited, signed in, with a task, subscribed
    copied = applied = credited_days = 0
    for kind, ref, email, a, b, c in rows:
        if kind == "friend":
            for i, x in enumerate((1, a, b, c)):
                friends[i] += int(x)
            if not ref:
                continue
        r = refs.setdefault(str(ref), {"email": None, "copies": 0, "friends": 0, "tasks": 0, "paying": 0})
        r["email"] = r["email"] or email or None
        if kind == "referral_link_copied":
            copied += 1
            r["copies"] += int(a)
        elif kind == "referral_applied":
            applied += int(a) > 0
            credited_days += int(a)
        else:
            r["friends"] += 1
            r["tasks"] += int(b)
            r["paying"] += int(c)
    invited = friends[0]
    table = sorted(
        (r for r in refs.values() if r["copies"] or r["friends"]), key=lambda r: (-r["friends"], -r["copies"])
    )
    return {
        "copied": copied,
        "credited_days": credited_days,
        "referrers_credited": applied,
        "invited": invited,
        "signed_in": _kn(friends[1], invited),
        "first_task": _kn(friends[2], invited),
        "subscribed": _kn(friends[3], invited),
        "referrers": table[:50],
    }


LABELS = {
    "hold": "push to talk",
    "handsFree": "hands-free",
    "wakeWord": "wake word",
    "typed": "typing",
    "automation_created": "created an automation",
    "-": "unknown",  # a missing value
}


class _Row(NamedTuple):
    count: int
    people_30d: int
    people_7d: int
    full_access: int


def _version_key(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split(".") if x.isdigit())  # numbers, not strings: 2.1.10 > 2.1.9


def _signals(rows: list) -> dict:
    """Stops, automations, features, crashes and versions from the `signals` rows (30d). Each part is None
    until its events were seen ("no data yet"), never a table of zeros. Counts only; shares are k and n."""
    by: dict[str, dict[str, _Row]] = {}
    for event, k, *nums in rows:
        by.setdefault(event, {})[str(k)] = _Row(*(int(x) for x in nums))
    # exact distinct people per event (key '*'); the per-key rows only feed the breakdowns
    star = {e: keys.pop("*") for e, keys in by.items() if "*" in keys}
    total = lambda e, f="count": sum(getattr(r, f) for r in by.get(e, {}).values())  # noqa: E731

    stopped = None
    if "task_stopped" in by:
        k = total("task_stopped")
        how = {h: by["task_stopped"].get(h, _Row(0, 0, 0, 0)).count for h in ("pressed", "said")}
        stopped = {
            "k": k,
            "n": total("task_started"),
            # a missing or unknown how is "other", so the three always add up to k
            "how": [
                *({"key": h, "count": c} for h, c in how.items()),
                {"key": "other", "count": k - sum(how.values())},
            ],
        }
    automations = None
    if "automation_fired" in star:
        runs = star["automation_fired"].count
        fired = by["automation_fired"]
        automations = {
            "runs": runs,
            "ok": _kn(sum(r.count for k, r in fired.items() if k.startswith("true/")), runs),
            "with_brain": _kn(sum(r.count for k, r in fired.items() if k.endswith("/true")), runs),
            "people_30d": star["automation_fired"].people_30d,
        }
    feats = [
        {"feature": LABELS.get(k, k), "people_30d": r.people_30d, "people_7d": r.people_7d}
        for e in ("voice_session_ended", "feature_used")
        for k, r in by.get(e, {}).items()
    ]
    if full := star["voice_session_ended"].full_access if "voice_session_ended" in star else 0:
        feats.append({"feature": "full access", "people_30d": full, "people_7d": None})
    if automations:
        feats.append(
            {
                "feature": "automation ran",
                "people_30d": automations["people_30d"],
                "people_7d": star["automation_fired"].people_7d,
            }
        )
    opened = sorted(
        ((LABELS.get(k, k), r.people_7d) for k, r in by.get("app_opened", {}).items()), key=lambda x: (-x[1], x[0])
    )
    updates = sorted(by.get("update_installed", {}).items(), key=lambda x: _version_key(x[0]), reverse=True)
    return {
        "stopped": stopped,
        "automations": automations,
        "features": sorted(feats, key=lambda f: (-f["people_30d"], f["feature"])) or None,
        # about: a person who updated during the week is in two versions
        "crash": _kn(total("problem_raised", "people_7d"), sum(p for _, p in opened)) if opened else None,
        "versions": [{"version": k, "people_7d": p} for k, p in opened if p > 0] or None,
        "updates": [{"to_version": LABELS.get(k, k), "installs_30d": r.count} for k, r in updates] or None,
    }


def derive(
    rows: dict[str, list],
    now: datetime,
    *,
    accounts: list[spark_accounts.Account] | None = None,
    days: int = 7,
    activity_as_of: datetime | None = None,
) -> dict:
    """Raw HogQL rows (by query name) -> the JSON payload. Pure; no I/O. Counts only; every share is k and n."""
    weeks = _weeks(now, WEEKS)
    cur = weeks[-1]
    wk_of = lambda v: str(v)[:10]  # noqa: E731  PostHog returns dates as ISO strings
    kn = lambda k, n: {"k": k, "n": n}  # noqa: E731

    per7 = {p: int(n) for p, n in rows["doers_7d"]}
    doers = {wk_of(w): int(n) for w, n in rows["doers_weekly"]}

    people, cohorts, channels, heard = [], {}, {}, {}
    ttft = [0] * (len(BUCKETS) + 2)  # buckets, later, never
    ttft_n = 0
    funnel = [0] * (len(STEPS) + 1)  # [launches, then STEPS]
    d7_base = 0  # installs 7d+ old (30d window): the denominator of the d7 step
    for r in rows["installs"]:
        launch = _parse_ts(r[0])
        platform, version, provider, channel, email = r[1], r[2], r[3] or "unknown", r[4], r[5]
        signin, brain, perm, onb, tasks, act24, d7days, w4, sub = (int(x) for x in r[6:15])
        last_task = str(r[15])[:10] if tasks else None
        first_task, perm_step, hf = r[16], int(r[17]), r[18] or "not answered"
        # Windows has nothing to grant: it reached the permissions step once it reached the brain step.
        perm = perm > 0 or perm_step > 0 or (platform == "windows" and brain > 0)
        age = now - launch
        settled, d7_old = age >= timedelta(hours=24), age >= timedelta(days=7)
        d7 = d7_old and d7days >= 2
        reached = [signin, brain, perm, onb, tasks, d7, sub]
        reached = [bool(x) for x in reached]
        if age <= timedelta(days=30):
            if settled:
                ttft_n += 1
                mins = (_parse_ts(first_task) - launch).total_seconds() / 60 if tasks else None
                ttft[
                    next(
                        (i for i, (_, m) in enumerate(BUCKETS) if mins is not None and mins < m),
                        len(BUCKETS) + (mins is None),
                    )
                ] += 1
            funnel[0] += 1
            d7_base += d7_old
            for i, ok in enumerate(reached):
                funnel[i + 1] += ok
        if age <= timedelta(days=60):
            if len(people) < 200:
                furthest = next((s for s, ok in zip(reversed(STEPS), reversed(reached)) if ok), "first launch")
                people.append(
                    {
                        "installed": _utc_date(launch).isoformat(),
                        "platform": platform,
                        "version": version,
                        "provider": provider,
                        "channel": channel,
                        "furthest": furthest,
                        "last_task": last_task,
                        "email": email or None,
                    }
                )
            h = heard.setdefault(hf, [0, 0, 0])  # [activated, settled, installs]
            h[2] += 1
            if settled:
                c = channels.setdefault(channel, [0, 0])
                c[0] += act24 > 0
                c[1] += 1
                h[0] += act24 > 0
                h[1] += 1
        wk = _monday(_utc_date(launch)).isoformat()
        if wk in weeks:
            c = cohorts.setdefault(
                (wk, platform), {"installs": 0, "settled": 0, "act": 0, "d7_k": 0, "d7_n": 0, "w4_k": 0}
            )
            c["installs"] += 1
            c["settled"] += settled
            c["act"] += settled and act24 > 0
            c["d7_n"] += d7_old
            c["d7_k"] += d7
            c["w4_k"] += settled and act24 > 0 and w4 > 0  # W4 only among activated installs

    cohort_rows = []
    for (wk, platform), c in sorted(cohorts.items()):
        # Mature once the cohort's last install has passed day 29: week start + 7 + 29 days.
        mature = datetime.fromisoformat(wk).replace(tzinfo=timezone.utc) + timedelta(days=7 + 29) <= now
        cohort_rows.append(
            {
                "week": wk,
                "partial": wk == cur,
                "platform": platform,
                "installs": c["installs"],
                "settled": c["settled"],
                "activated_24h": kn(c["act"], c["settled"]),
                "activated_d7": kn(c["d7_k"], c["d7_n"]),
                "w4": kn(c["w4_k"], c["act"]) if mature else None,  # None = too early
            }
        )

    def success(name):
        return [{"key": str(k), "success": kn(int(d), int(d) + int(f))} for k, d, f in rows[name]]

    def top(event):
        return [{"key": str(k), "count": int(n)} for e, k, n, _ in rows["problems"] if e == event][:10]

    conversations = rows.get("conversations")
    snapshot = activity_as_of or now
    return {
        "overview": spark_usage.overview(conversations, accounts, now, days, activity_as_of=snapshot)
        if conversations is not None and accounts is not None
        else None,
        "usage": spark_usage.usage(conversations, snapshot, days) if conversations is not None else None,
        "quality": spark_quality.derive(rows.get("quality", []), days),
        "generated_at": now.isoformat(),
        "wad": {
            "last7": per7.get("last7", 0),
            "prev7": per7.get("prev7", 0),
            "weekly": [{"week": w, "partial": w == cur, "doers": doers.get(w, 0)} for w in weeks],
        },
        "cohorts": cohort_rows,
        "success": {
            "by_provider": success("success_provider"),
            "failed_reasons": top("task_failed"),
            "problem_kinds": top("problem_raised"),
        },
        "brain_unavailable_installs_24h": sum(
            int(i) for e, k, _, i in rows["problems"] if e == "problem_raised" and k == "brain.unavailable"
        ),
        "funnel": [
            {"step": s, "k": k, "n": funnel[0]} if s != "activated d7" else {"step": D7_LABEL, "k": k, "n": d7_base}
            for s, k in zip(("first launch", *STEPS), funnel)
        ],
        "truncated": len(rows["installs"]) >= INSTALL_CAP,
        "channels": [
            {"channel": c, "activated_24h": kn(k, n)} for c, (k, n) in sorted(channels.items(), key=lambda x: -x[1][1])
        ],
        "people": people,
        "money": _money(rows, now),
        "time_to_first_task": [
            {"bucket": b, "k": k, "n": ttft_n} for b, k in zip([*(b for b, _ in BUCKETS), "later", "never"], ttft)
        ],
        # None = no install has answered yet (never seen), not a table of zeros.
        "heard_from": None
        if set(heard) <= {"not answered"}
        else [
            {"choice": c, "installs": i, "activated_24h": kn(a, n)}
            for c, (a, n, i) in sorted(heard.items(), key=lambda x: -x[1][2])
        ],
        "setup": _setup(rows),
        "signals": _signals(rows["signals"]),
        "trials": _trials(rows["trials"], now),
        "invites": _invites(rows["invites"]),
    }


type _Payload = tuple[dict | None, str, list[dict]]


class _AccountBatch(NamedTuple):
    expires: float
    scan_started_at: datetime
    rows: list[dict] | None
    excluded_ids: frozenset[str]
    error: str | None


class _PostHogBatch(NamedTuple):
    expires: float
    fetched_at: datetime
    results: dict[str, dict]
    excluded_ids: frozenset[str]


_cache: dict[tuple[bool, int], tuple[float, _Payload]] = {}
_posthog_cache: dict[bool, _PostHogBatch] = {}
_loading_payload: dict[tuple[bool, int], asyncio.Task[_Payload]] = {}
_loading_posthog: dict[tuple[bool, frozenset[str]], asyncio.Task[_PostHogBatch]] = {}
_account_cache: _AccountBatch | None = None
_loading_accounts: dict[str, asyncio.Task[_AccountBatch]] = {}


async def _shared[K, T](loading: dict[K, asyncio.Task[T]], key: K, refresh: Callable[[], Coroutine[Any, Any, T]]) -> T:
    task = loading.get(key)
    if task is None:
        task = loading[key] = asyncio.create_task(refresh())

        def done(finished: asyncio.Task[T]) -> None:
            del loading[key]
            if not finished.cancelled():
                finished.exception()  # retrieve failures even if every caller disconnected

        task.add_done_callback(done)
    # The refresh has its own budget. A disconnected caller must not cancel other callers' refresh.
    return await asyncio.shield(task)


async def _posthog_results(
    include_team: bool, now: datetime, deadline: float, excluded_ids: frozenset[str] = frozenset()
) -> _PostHogBatch:
    cached = _posthog_cache.get(include_team)
    if cached is not None and cached.expires > time.monotonic() and cached.excluded_ids == excluded_ids:
        return cached
    return await _shared(
        _loading_posthog,
        (include_team, excluded_ids),
        lambda: _refresh_posthog(include_team, now, deadline, excluded_ids),
    )


async def _refresh_posthog(
    include_team: bool, now: datetime, deadline: float, excluded_ids: frozenset[str]
) -> _PostHogBatch:
    queries = build_queries(include_team, excluded_ids=excluded_ids)
    suffix = "_team" if include_team else ""
    gate = asyncio.Semaphore(PARALLEL)

    async def run(n: str, q: str) -> dict:
        late = {"columns": [], "results": [], "as_of": None, "stubbed": False, "error": "timeout"}
        async with gate:
            left = deadline - time.monotonic()
            if left <= 0:  # not sent: it could not finish inside the request
                return late
            stem = f"spark_{settings.ENVIRONMENT}_{n}{suffix}"  # dev and prod share one PostHog project
            call = posthog_admin.endpoint(stem, q, timeout_s=min(QUERY_TIMEOUT_S, left))
            try:  # httpx's timeout is per phase and a publish is several requests: this is the bound on the whole call
                result = await asyncio.wait_for(call, left)
            except asyncio.TimeoutError:
                return late
            # Reaching the explicit SQL limit can hide activity and make a returning person look new.
            if not result["error"]:
                if n in spark_growth.ROW_CAP and not result["stubbed"]:
                    if len(result["results"]) >= spark_growth.ROW_CAP[n]:
                        return {**result, "error": "growth row limit reached"}
                    if _computed_at(result) is None:
                        return {**result, "error": "computation timestamp unavailable"}
                if n == "conversations" and len(result["results"]) >= CONVERSATION_CAP:
                    return {**result, "error": "conversation row limit reached"}
                if n == "voice_cost" and len(result["results"]) >= VOICE_COST_CAP:
                    return {**result, "error": "voice cost row limit reached"}
                if n == "quality" and len(result["results"]) >= spark_quality.ROW_CAP:
                    return {**result, "error": "quality row limit reached"}
            return result

    results = dict(zip(queries, await asyncio.gather(*(run(n, q) for n, q in queries.items()))))
    failed = any(r["error"] or r["stubbed"] for r in results.values())
    expires = time.monotonic() + (FAIL_TTL_S if failed else OK_TTL_S)
    cached = _posthog_cache[include_team] = _PostHogBatch(expires, now, results, excluded_ids)
    return cached


async def _account_results(deadline: float) -> _AccountBatch:
    if _account_cache is not None and _account_cache.expires > time.monotonic():
        return _account_cache
    return await _shared(_loading_accounts, "accounts", lambda: _refresh_accounts(deadline))


async def _refresh_accounts(deadline: float) -> _AccountBatch:
    global _account_cache
    # A paginated scan can read its earliest rows before it finishes.
    scan_started_at = datetime.now(timezone.utc)
    rows, excluded_ids, error = None, frozenset(), None
    left = deadline - time.monotonic()
    if left <= 0:
        error = "timeout"
    else:
        try:
            scanned = await asyncio.wait_for(spark_accounts.account_rows(consistent=True), left)
            excluded_ids = spark_accounts.excluded_distinct_ids(scanned)
            rows = scanned
        except asyncio.TimeoutError:
            error = "timeout"
        except Exception:  # noqa: BLE001
            error = "read failed"
    expires = time.monotonic() + (FAIL_TTL_S if error else OK_TTL_S)
    _account_cache = _AccountBatch(expires, scan_started_at, rows, excluded_ids, error)
    return _account_cache


def _computed_at(result: dict) -> datetime | None:
    try:
        return _parse_ts(result.get("as_of"))
    except ValueError:
        return None


async def compute(include_team: bool = False, *, days: int = 7) -> _Payload:
    """Fetch both sources under one budget and share source reads across range changes."""
    key = (include_team, days)
    cached = _cache.get(key)
    if cached is not None and cached[0] > time.monotonic():
        return cached[1]

    now = datetime.now(timezone.utc)
    deadline = time.monotonic() + BUDGET_S
    return await _shared(_loading_payload, key, lambda: _refresh_payload(include_team, days, now, deadline))


async def _metrics_sources(include_team: bool, now: datetime, deadline: float):
    if include_team:
        return await asyncio.gather(_posthog_results(True, now, deadline), _account_results(deadline))
    account_batch = await _account_results(deadline)
    posthog = (
        await _posthog_results(False, now, deadline, account_batch.excluded_ids) if not account_batch.error else None
    )
    return posthog, account_batch


async def _money_sources(now: datetime, deadline: float):
    async def read(call):
        try:
            return await asyncio.wait_for(call, max(0.0, deadline - time.monotonic()))
        except asyncio.TimeoutError:
            return None

    start = datetime.combine(spark_money.source_start(now), datetime.min.time(), timezone.utc)
    return await asyncio.gather(
        read(spark_money.stripe_facts(now)),
        read(spark_money.openai_costs(int(start.timestamp()), int(now.timestamp()))),
    )


async def _refresh_payload(include_team: bool, days: int, now: datetime, deadline: float) -> _Payload:
    (posthog, account_batch), (stripe, costs) = await asyncio.gather(
        _metrics_sources(include_team, now, deadline), _money_sources(now, deadline)
    )
    if posthog is None:
        return None, env.UNAVAILABLE, [{"domain": "dynamodb:accounts", "reason": account_batch.error}]

    results = posthog.results
    if all(r["stubbed"] for r in results.values()) and stripe is None and costs is None:
        return None, env.UNAVAILABLE, [{"domain": "posthog", "reason": "not configured"}]

    if stripe is not None and not include_team:
        hashes = spark_accounts.historical_test_id_hashes()

        def external(row):
            uid = row["user_id"]
            return uid not in account_batch.excluded_ids and (
                not hashes or sha256(uid.encode()).hexdigest() not in hashes
            )

        stripe = stripe._replace(
            subscriptions=[row for row in stripe.subscriptions if external(row)],
            invoices=[row for row in stripe.invoices if external(row)],
            refunds=[row for row in stripe.refunds if external(row)],
            first_payments=(
                tuple(row for row in stripe.first_payments if external(row))
                if stripe.first_payments is not None
                else None
            ),
        )

    failures = {n: r["error"] or "not configured" for n, r in results.items() if r["error"] or r["stubbed"]}
    errors = [{"domain": f"posthog:{n}", "reason": reason} for n, reason in failures.items()]
    unavailable = {k for n in failures for k in QUERY_KEYS[n]}
    if stripe is None and settings.STRIPE_SECRET_KEY:
        errors.append({"domain": "stripe", "reason": "read unavailable"})
    if costs is None and settings.OPENAI_LIVE_PROJECT_ID and settings.OPENAI_LIVE_VOICE_LINE_ITEMS:
        errors.append({"domain": "openai:costs", "reason": "read unavailable"})
    accounts, account_error = None, account_batch.error
    if account_batch.rows is not None:
        try:
            accounts = spark_accounts.accounts_from_rows(account_batch.rows, int(now.timestamp()), include_team)
        except Exception:  # noqa: BLE001
            account_error = "read failed"
    if account_error:
        errors.append({"domain": "dynamodb:accounts", "reason": account_error})
        unavailable.add("overview")

    rows = {n: [] if n in failures else r["results"] for n, r in results.items()}
    if "conversations" in failures:
        # Missing rows for a failed query are distinct from a successful empty result.
        del rows["conversations"]

    reported_at = _computed_at(results["conversations"])
    # A cached batch without a valid refresh time can only use its original request cutoff.
    snapshot = min(reported_at or posthog.fetched_at, posthog.fetched_at, now)
    data = derive(rows, now, accounts=accounts, days=days, activity_as_of=snapshot)
    growth_times = {name: _computed_at(results[name]) for name in spark_growth.ROW_CAP if name not in failures}
    growth_cutoff = min(now, posthog.fetched_at, *(at for at in growth_times.values() if at is not None))

    def growth_rows(name):
        at = growth_times.get(name)
        if at is not None and spark_growth.covers(at, growth_cutoff, days):
            return rows[name]
        if at is not None:
            errors.append({"domain": f"posthog:{name}", "reason": "window coverage unavailable"})
        return None

    payments = None
    if stripe is not None:
        if stripe.first_payments is None:
            errors.append({"domain": "stripe:growth_paid", "reason": "first payment history unavailable"})
        elif stripe.as_of is None or stripe.as_of < growth_cutoff:
            errors.append({"domain": "stripe:growth_paid", "reason": "window coverage unavailable"})
        else:
            payments = stripe.first_payments

    growth_accounts = account_batch.rows
    if growth_accounts is not None and account_batch.scan_started_at < growth_cutoff:
        errors.append({"domain": "dynamodb:growth_accounts", "reason": "window coverage unavailable"})
        growth_accounts = None

    data["growth"] = spark_growth.derive(
        growth_rows("growth_web"),
        growth_rows("growth_installs"),
        growth_cutoff,
        days,
        accounts=growth_accounts,
        payments=payments,
        attribution=growth_rows("growth_channels"),
        voice=growth_rows("growth_voice"),
    )
    voice_rows = rows.get("voice_cost") if "voice_cost" not in failures else None
    try:
        money = spark_money.money(stripe, costs, voice_rows, accounts, now, days, include_team=include_team)
    except (TypeError, ValueError):
        errors.append({"domain": "posthog:voice_cost", "reason": "invalid rows"})
        money = spark_money.money(stripe, costs, None, accounts, now, days, include_team=include_team)
    data["money"].update(money)
    if data["usage"] is not None:
        data["activity_through"] = spark_usage.activity_end(snapshot).isoformat()
    computed = [stamp for r in results.values() if (stamp := _computed_at(r)) is not None]
    if computed:  # the oldest of PostHog's computations, not the time of this request
        data["generated_at"] = min(computed).isoformat()
    data["unavailable"] = sorted(unavailable)
    state = env.PARTIAL if errors else env.OK
    expires = min(account_batch.expires, posthog.expires, time.monotonic() + (FAIL_TTL_S if errors else OK_TTL_S))
    payload = (data, state, errors)
    _cache[include_team, days] = (expires, payload)
    return payload
