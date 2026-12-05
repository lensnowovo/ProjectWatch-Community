"""Per-project monitoring schedule and recorded usage across the watchlist.

Read-only: no network, no model calls. Token counts are what providers and Codex
reported; missing counts stay out of the sums, so totals are lower bounds.
"""
from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime, timedelta

from project_watch.studio import agent_runs
from project_watch.studio import signals as sig


def _iso(value):
    return value.isoformat() if value else None


def _schedule(store, runner, monitor, project, base_hours, rounds):
    """Mode, interval, last finished round and next planned round for one project."""
    pid = project['id']
    if (project.get('execution_mode') or 'api') == 'agent':
        settings = runner.settings(pid)
        with closing(store._connect()) as db:
            runs = db.execute('SELECT status,created_at,finished_at FROM studio_agent_runs WHERE project_id=? '
                              'ORDER BY created_at DESC, rowid DESC LIMIT 20', (pid,)).fetchall()
        active = next((r for r in runs if r['status'] in agent_runs.ACTIVE), None)
        last = next((r for r in runs if r['status'] not in agent_runs.ACTIVE), None)
        next_at = None
        if settings['enabled'] and not active:
            starts = [agent_runs._utc(t) for t in (runs[0]['created_at'] if runs else None, settings['enabled_at']) if t]
            next_at = _iso(max(starts) + timedelta(days=settings['cadence_days'])) if starts else None
        return {'mode': 'agent', 'auto': settings['enabled'],
                'interval_hours': settings['cadence_days'] * 24 if settings['enabled'] else None,
                'running': bool(active), 'last_at': last['finished_at'] if last else None,
                'last_status': last['status'] if last else None, 'next_at': next_at}
    # The scheduler only picks up active projects with consent (store.due_external_projects).
    auto = project.get('status') == 'active' and bool(project.get('consent_at'))
    hours = sig.cadence(store, monitor, pid, base_hours)['hours'] if auto else None
    last = max(project.get('last_external_at') or '', store.get_state(f'external_attempt:{pid}') or '') or None
    next_at = _iso(agent_runs._utc(last) + timedelta(hours=hours)) if auto and last else None
    return {'mode': 'api', 'auto': auto, 'interval_hours': hours, 'running': pid in rounds,
            'last_at': project.get('last_external_at'), 'last_status': None, 'next_at': next_at}


def overview(store, runner, monitor, base_hours, days=30):
    days = max(1, min(int(days), 365))
    since = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    projects = store.list_projects()
    with closing(store._connect()) as db:
        codex = {r['project_id']: dict(r) for r in db.execute(
            'SELECT project_id,count(*) runs,COALESCE(sum(input_tokens),0) input_tokens,'
            'COALESCE(sum(output_tokens),0) output_tokens,sum(input_tokens IS NULL) unknown_runs '
            # Finished rounds only: a running round has no counts yet, and one that failed before
            # Codex started (no connection, project removed) spent nothing.
            "FROM studio_agent_runs WHERE created_at>=? AND status IN ('done','failed','unknown') "
            "AND NOT (status='failed' AND input_tokens IS NULL) GROUP BY project_id", (since,))}
        model = {r['project_id']: dict(r) for r in db.execute(
            'SELECT j.project_id,count(*) calls,COALESCE(sum(c.input_tokens),0) input_tokens,'
            'COALESCE(sum(c.output_tokens),0) output_tokens,'
            'sum(c.input_tokens IS NULL OR c.output_tokens IS NULL) unknown_calls '
            "FROM studio_job_calls c JOIN studio_jobs j ON j.id=c.job_id WHERE c.kind='model' AND c.usage_version=1 "
            "AND c.status!='not_sent' AND c.created_at>=? GROUP BY j.project_id", (since,))}
        unassigned = dict(db.execute(
            'SELECT count(*) calls,COALESCE(sum(input_tokens),0) input_tokens,COALESCE(sum(output_tokens),0) output_tokens,'
            'COALESCE(sum(input_tokens IS NULL OR output_tokens IS NULL),0) unknown_calls '
            "FROM studio_direct_model_calls WHERE status!='not_sent' AND created_at>=?", (since,)).fetchone())
        kinds = ','.join('?' * len(store.ROUND_KINDS))
        rounds = {r[0] for r in db.execute(f"SELECT DISTINCT project_id FROM studio_jobs WHERE kind IN ({kinds}) "
                                           "AND status IN ('queued','running')", store.ROUND_KINDS)}
        events = dict(db.execute("SELECT project_id,count(*) FROM studio_events WHERE created_at>=? "
                                 "AND status!='dismissed' GROUP BY project_id", (since,)).fetchall())
    empty_codex = {'runs': 0, 'input_tokens': 0, 'output_tokens': 0, 'unknown_runs': 0}
    empty_model = {'calls': 0, 'input_tokens': 0, 'output_tokens': 0, 'unknown_calls': 0}
    rows = []
    for project in projects:
        pid = project['id']
        c = {k: v for k, v in codex.get(pid, empty_codex).items() if k != 'project_id'}
        m = {k: v for k, v in model.get(pid, empty_model).items() if k != 'project_id'}
        rows.append({'id': pid, 'name': project['name'], 'industry': project.get('industry') or '',
                     **_schedule(store, runner, monitor, project, base_hours, rounds),
                     'new_events': events.get(pid, 0), 'codex': c, 'model': m})
    weekly = sum(7 * 24 / r['interval_hours'] for r in rows if r['auto'] and r['interval_hours'])

    def total(key, field):
        # Every project, including ones removed from the watchlist: their rounds were still spent.
        return sum(r[field] for r in (codex if key == 'codex' else model).values())

    return {'days': days, 'projects': rows,
            'total': {'weekly_rounds': round(weekly, 1),
                      'codex_runs': total('codex', 'runs'), 'codex_input_tokens': total('codex', 'input_tokens'),
                      'codex_output_tokens': total('codex', 'output_tokens'),
                      'codex_unknown_runs': total('codex', 'unknown_runs'),
                      'model_calls': total('model', 'calls') + unassigned['calls'],
                      'model_input_tokens': total('model', 'input_tokens') + unassigned['input_tokens'],
                      'model_output_tokens': total('model', 'output_tokens') + unassigned['output_tokens'],
                      'model_unknown_calls': total('model', 'unknown_calls') + unassigned['unknown_calls'],
                      'unassigned_model_calls': unassigned['calls'],
                      'new_events': sum(r['new_events'] for r in rows)}}
