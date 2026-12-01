"""Quality metrics from Spark's reported task outcomes, problems and app launches."""

from collections import defaultdict

ROW_CAP = 5000


def query(event_filter: str, account_filter: str) -> str:
    # Compute all supported ranges in one saved endpoint. Distinct people must be counted across
    # each full window, since summing daily counts would count the same person repeatedly.
    return f"""
        select period, category, metric_key, metric_platform,
          countIf(event != 'task_failed' or category = 'failure'),
          if(category in ('crash', 'opened'), uniqExact(person_id), countIf(event = 'task_failed'))
        from (
          select e.event as event, e.person_id as person_id, e.timestamp as timestamp,
            arrayJoin([7, 30, 90]) as period,
            arrayJoin(multiIf(e.event = 'task_completed', ['version', 'platform', 'provider'],
                              e.event = 'task_failed', ['version', 'platform', 'provider', 'failure'],
                              e.event = 'app_opened', ['opened'],
                              toString(e.properties.kind) = 'crash', ['problem', 'crash'],
                              ['problem'])) as category,
            multiIf(category in ('version', 'crash', 'opened'), e.app_version,
                    category = 'platform', e.app_platform,
                    category = 'provider', coalesce(nullIf(b.provider, ''), 'unknown'),
                    category = 'failure', coalesce(nullIf(toString(e.properties.reason), ''), 'unknown'),
                    coalesce(nullIf(toString(e.properties.kind), ''), 'unknown')) as metric_key,
            if(category in ('crash', 'opened'), e.app_platform, '') as metric_platform
          from (
            select event, person_id, timestamp, properties,
              coalesce(nullIf(toString(properties.app_version), ''), 'unknown') as app_version,
              coalesce(nullIf(toString(properties.platform), ''), 'unknown') as app_platform
            from events
            where event in ('task_completed', 'task_failed', 'problem_raised', 'app_opened')
              and toString(properties.product) = 'spark' and {event_filter}
              and timestamp >= now() - interval 90 day and timestamp < now()
              and (event in ('app_opened', 'problem_raised') or ({account_filter}))
              and (event != 'task_completed' or coalesce(toString(properties.source), '') != 'automation')
          ) as e
          left join (
            select person_id, argMax(toString(properties.provider), timestamp) as provider
            from events where event = 'brain_chosen' and toString(properties.product) = 'spark'
              and {event_filter} and timestamp >= now() - interval 180 day and timestamp < now()
            group by person_id
          ) as b on b.person_id = e.person_id
        ) as metrics
        where timestamp >= now() - toIntervalDay(period)
        group by period, category, metric_key, metric_platform
        limit {ROW_CAP}
    """


def derive(rows: list, days: int) -> dict:
    groups = defaultdict(list)
    for period, category, key, platform, first, second in rows:
        if int(period) == days:
            groups[category].append((str(key), str(platform), int(first), int(second)))

    return {
        "days": days,
        **{
            output: [
                {"key": key, "success": {"k": done, "n": done + failed}}
                for key, _, done, failed in sorted(groups[category], key=lambda row: (-(row[2] + row[3]), row[0]))
            ]
            for output, category in (
                ("by_version", "version"),
                ("by_platform", "platform"),
                ("by_provider", "provider"),
            )
        },
        **{
            output: [
                {"key": key, "count": count}
                for key, _, count, _ in sorted(groups[category], key=lambda row: (-row[2], row[0]))
            ]
            for output, category in (("failed_reasons", "failure"), ("problem_kinds", "problem"))
        },
        "crashes": [
            {"version": key, "platform": platform, "people": people, "reports": count}
            for key, platform, count, people in sorted(groups["crash"], key=lambda row: (-row[2], row[0], row[1]))
        ],
        "versions": [
            {"version": key, "platform": platform, "people": people}
            for key, platform, _, people in sorted(groups["opened"], key=lambda row: (-row[3], row[0], row[1]))
            if people > 0
        ],
    }
