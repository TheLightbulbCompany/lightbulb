"""Growth snapshots for Spark's landing traffic and first-launch cohort."""

from datetime import datetime, timedelta

from core.services.ops.growth import _parse_ts

ROW_CAP = {"growth_web": 50_000, "growth_installs": 5_000}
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


def queries(where: str, environment: str, release: str) -> dict[str, str]:
    # A person without a profile still has a browser distinct ID. The SDK merges
    # that browser onto its identified person when it can.
    web = f"""
        select if(coalesce(toString(person_id), '') in ('', '00000000-0000-0000-0000-000000000000'),
                  concat('browser:', distinct_id), toString(person_id)),
               timestamp, if(event = '$pageview', 'visit', 'download')
        from events where {where}
          and properties.$host in ('thelightbulb.company', 'www.thelightbulb.company')
          and properties.$pathname in ('/', '/os', '/os/')
          and event in ('$pageview', 'spark_download_clicked')
          and distinct_id != ''
          and timestamp >= now() - interval 91 day and timestamp <= now()
        limit {ROW_CAP["growth_web"]}"""

    # Account-created is the server's first app sign-in signal. The onboarding
    # step also covers an existing account signing in during a reinstall.
    stages = (
        "(event = 'account_created' or (event = 'onboarding_step' and properties.step = 'sign_in'"
        " and properties.action = 'completed'))",
        "event = 'onboarding_completed'",
        "((event = 'voice_session_ended' and toInt(properties.seconds) > 0"
        " and coalesce(toString(properties.ended_reason), '') != 'signed_out')"
        " or (event = 'task_started' and properties.source = 'typed'))",
        "event = 'trial_started'",
        "event = 'subscription_started'",
    )
    milestones = ",\n".join(f"minOrNullIf(e.timestamp, ({stage}) and e.timestamp >= l.launch)" for stage in stages)
    installs = f"""
        select l.launch, {milestones}, p.referrer, p.channel, p.utm, p.heard
        from (
          select person_id, min(timestamp) as launch from events
          where event = 'app_first_launch' and {where} and {release} and timestamp <= now()
          group by person_id having launch >= now() - interval 91 day
        ) as l
        left join (
          select person_id, timestamp, event, properties from events
          where {environment} and properties.product = 'spark'
            and timestamp >= now() - interval 91 day and timestamp <= now()
            and event in ('account_created', 'onboarding_step', 'onboarding_completed',
                          'voice_session_ended', 'task_started', 'trial_started', 'subscription_started')
            and (event in ('onboarding_completed', 'task_started') or startsWith(distinct_id, 'user_'))
        ) as e on l.person_id = e.person_id
        left join (
          select id,
            toString(properties.spark_referrer) as referrer,
            toString(properties.spark_channel) as channel,
            coalesce(toString(properties.spark_first_utm_source), toString(properties.$initial_utm_source)) as utm,
            toString(properties.spark_heard_from) as heard
          from persons
        ) as p on p.id = l.person_id
        group by l.person_id, l.launch, p.referrer, p.channel, p.utm, p.heard
        order by l.launch desc limit {ROW_CAP["growth_installs"]}"""
    return {"growth_web": web, "growth_installs": installs}


def channel(referrer: str | None, campaign: str | None, utm: str | None, heard: str | None) -> str:
    if referrer:
        return "referral"
    answer = heard if heard not in ("skipped", "not answered") else None
    return campaign or utm or answer or "unknown"


def derive(web: list | None, installs: list | None, cutoff: datetime, days: int) -> dict:
    """Each headline counts observed reach; stage shares use the same person at both stages."""
    start = cutoff - timedelta(days=days)
    counts = [None if web is None else 0] * 2 + [None if installs is None else 0] * 6
    paired = [None] * len(_LABELS)
    channels = None if installs is None else {}

    if web is not None:
        visits, clicks = {}, {}
        for person, stamp, action in web:
            at = _parse_ts(stamp)
            if at is None or not start <= at <= cutoff:
                continue
            if action == "visit":
                visits[person] = min(at, visits.get(person, at))
            elif action == "download":
                clicks[person] = max(at, clicks.get(person, at))
        counts[:2] = [len(visits), len(clicks)]
        paired[1] = sum(person in clicks and clicks[person] >= at for person, at in visits.items())

    if installs is not None:
        paired[3:] = [0] * 5
        for raw_launch, *stages, referrer, campaign, utm, heard in installs:
            launch = _parse_ts(raw_launch)
            if launch is None or not start <= launch <= cutoff:
                continue
            source = channel(referrer, campaign, utm, heard)
            channels[source] = channels.get(source, 0) + 1
            counts[2] += 1
            previous_reached = True
            for i, stamp in enumerate(stages, start=3):
                at = _parse_ts(stamp) if stamp else None
                reached = at is not None and launch <= at <= cutoff
                if reached:
                    counts[i] += 1
                    paired[i] += previous_reached
                previous_reached = reached

    return {
        "through": cutoff.isoformat(),
        "steps": [
            {
                "label": label,
                "n": counts[i],
                "of_prev": {"k": paired[i], "n": counts[i - 1]} if paired[i] is not None else None,
            }
            for i, label in enumerate(_LABELS)
        ],
        "channels": [
            {"channel": name, "installs": count}
            for name, count in sorted(channels.items(), key=lambda item: (-item[1], item[0]))
        ]
        if channels is not None
        else None,
    }
