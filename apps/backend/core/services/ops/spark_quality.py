"""Quality metrics from Spark's reported task outcomes, problems and app launches."""

from collections import defaultdict

ROW_CAP = 5000


def query(event_filter: str, account_filter: str) -> str:
    # Compute all supported ranges in one saved endpoint. Distinct people must be counted across
    # each full window, since summing daily counts would count the same person repeatedly.
    # Terminal sources win. For older events, correlate a start within the same install and person.
    # Look one day farther back for tasks that began just before the longest window.
    # Crash retries reuse the event UUID and can coexist until PostHog merges them.
    return f"""
        select period, category, metric_key, metric_platform,
          if(category = 'crash' or (category = 'problem' and metric_key = 'crash'),
             uniqExact(uuid), countIf(event != 'task_failed' or category = 'failure')),
          if(category in ('crash', 'opened'), uniqExact(person_id), countIf(event = 'task_failed'))
        from (
          select e.event as event, e.person_id as person_id, e.timestamp as timestamp, e.uuid as uuid,
            arrayJoin([7, 30, 90]) as period,
            arrayJoin(multiIf(e.event = 'task_completed', ['version', 'platform', 'provider'],
                              e.event = 'task_failed', ['version', 'platform', 'provider', 'failure'],
                              e.event in ('app_opened', 'update_installed'), ['opened'],
                              toString(e.properties.kind) = 'crash', ['problem', 'crash'],
                              ['problem'])) as category,
            multiIf(category in ('version', 'crash', 'opened'), e.app_version,
                    category = 'platform', e.app_platform,
                    category = 'provider', coalesce(nullIf(toString(e.properties.provider), ''), 'unknown'),
                    category = 'failure', coalesce(nullIf(toString(e.properties.reason), ''), 'unknown'),
                    coalesce(nullIf(toString(e.properties.kind), ''), 'unknown')) as metric_key,
            if(category in ('crash', 'opened'), e.app_platform, '') as metric_platform
          from (
            select event, person_id, timestamp, uuid, properties,
              coalesce(nullIf(if(event = 'update_installed', toString(properties.to_version),
                                  toString(properties.app_version)), ''), 'unknown') as app_version,
              nullIf(toString(properties.install_id), '') as install_id,
              nullIf(toString(properties.task_id), '') as task_id,
              coalesce(nullIf(toString(properties.platform), ''), 'unknown') as app_platform
            from events
            where event in ('task_completed', 'task_failed', 'problem_raised', 'app_opened', 'update_installed')
              and toString(properties.product) = 'spark' and {event_filter}
              and timestamp >= now() - interval 90 day and timestamp < now()
              and (event in ('app_opened', 'update_installed', 'problem_raised') or ({account_filter}))
          ) as e
          left join (
            select person_id, toString(properties.install_id) as install_id,
              toString(properties.task_id) as task_id,
              min(toString(properties.source)) as source
            from events
            where event = 'task_started' and toString(properties.product) = 'spark' and {event_filter}
              and timestamp >= now() - interval 91 day and timestamp < now()
              and notEmpty(install_id) and notEmpty(task_id)
              and toString(properties.source) in ('voice', 'typed', 'automation')
            group by person_id, install_id, task_id
            having uniqExact(toString(properties.source)) = 1
          ) as s on s.person_id = e.person_id and s.install_id = e.install_id and s.task_id = e.task_id
          where e.event not in ('task_completed', 'task_failed')
            or coalesce(nullIf(toString(e.properties.source), ''), s.source, '') != 'automation'
        ) as metrics
        where timestamp >= now() - toIntervalDay(period)
          and (category != 'crash' or period = 30)
        group by period, category, metric_key, metric_platform
        limit {ROW_CAP}
    """


def derive(rows: list, days: int) -> dict:
    groups = defaultdict(list)
    for period, category, key, platform, first, second in rows:
        if int(period) == (30 if category == "crash" else days):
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
