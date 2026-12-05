"""Watchlist schedule and recorded usage per project. Synthetic, offline."""
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from test_studio_usage_receipts import configured, model_call, reply


def ago(**delta):
    return (datetime.now(UTC) - timedelta(**delta)).isoformat()


def agent_project(app, name='Synthetic Agent'):
    web = TestClient(app, base_url='http://127.0.0.1:19432')
    pid = web.post('/api/studio/projects', json={'entity': {'legal_name': name}, 'consent': True,
                                                 'execution_mode': 'agent'}).json()['id']
    store = app.state.studio_store
    store.set_state('agent_auto:' + pid, json.dumps({'enabled': True, 'connection_id': 'c', 'cadence_days': 7,
                                                     'enabled_at': ago(days=20)}))
    with closing(store._connect()) as db, db:
        for run_id, status, created, tokens in [('r-old', 'done', ago(days=45), (900, 9)),
                                                ('r-done', 'done', ago(days=3), (2_000_000, 8000)),
                                                ('r-unknown', 'unknown', ago(days=2), (None, None))]:
            db.execute('INSERT INTO studio_agent_runs (id,project_id,connection_id,trigger,status,created_at,'
                       'finished_at,input_tokens,output_tokens) VALUES (?,?,?,?,?,?,?,?,?)',
                       (run_id, pid, 'c', 'manual', status, created, created, *tokens))
    return pid


def test_each_project_shows_its_schedule_and_own_usage(tmp_path):
    app, pipeline, _calls = configured(tmp_path, reply({'prompt_tokens': 10, 'completion_tokens': 4}))
    api_pid, _job = model_call(pipeline, reply({'prompt_tokens': 10, 'completion_tokens': 4}))
    agent_pid = agent_project(app)
    view = TestClient(app).get('/api/studio/portfolio/usage').json()
    rows = {r['id']: r for r in view['projects']}

    api = rows[api_pid]
    assert api['mode'] == 'api' and api['auto'] and api['interval_hours'] == 24
    assert api['model'] == {'calls': 1, 'input_tokens': 10, 'output_tokens': 4, 'unknown_calls': 0}
    assert api['codex']['runs'] == 0

    agent = rows[agent_pid]
    assert agent['mode'] == 'agent' and agent['interval_hours'] == 7 * 24 and not agent['running']
    # The 45-day-old run is outside the window; a run with unknown usage counts as a run, not as zero tokens.
    assert agent['codex'] == {'runs': 2, 'input_tokens': 2_000_000, 'output_tokens': 8000, 'unknown_runs': 1}
    assert agent['last_status'] == 'unknown'
    latest = datetime.fromisoformat(agent['last_at'])
    assert datetime.fromisoformat(agent['next_at']) - latest == timedelta(days=7)
    assert agent['model']['calls'] == 0

    total = view['total']
    assert total['weekly_rounds'] == 8.0  # daily API project + weekly Codex project
    assert total['codex_input_tokens'] == 2_000_000 and total['model_input_tokens'] == 10
    assert 'PRIVATE' not in json.dumps(view)


def test_switched_off_agent_project_has_no_next_round_and_no_weekly_share(tmp_path):
    app, _pipeline, _calls = configured(tmp_path, reply())
    pid = agent_project(app)
    app.state.studio_store.set_state('agent_auto:' + pid, json.dumps({'enabled': False, 'cadence_days': 7}))
    row = TestClient(app).get('/api/studio/portfolio/usage').json()['projects'][0]
    assert not row['auto'] and row['next_at'] is None and row['interval_hours'] is None
    assert TestClient(app).get('/api/studio/portfolio/usage').json()['total']['weekly_rounds'] == 0


def test_removed_projects_and_unassigned_calls(tmp_path):
    app, _pipeline, _calls = configured(tmp_path, reply())
    pid = agent_project(app)
    store = app.state.studio_store
    with closing(store._connect()) as db, db:
        db.execute("INSERT INTO studio_direct_model_calls (id,provider,status,created_at,input_tokens,output_tokens) "
                   "VALUES ('d1','p','completed',?,5,2)", (ago(hours=1),))
        db.execute("UPDATE studio_projects SET status='removed' WHERE project_id=?", (pid,))
    view = TestClient(app).get('/api/studio/portfolio/usage').json()
    assert view['projects'] == []
    assert view['total']['model_input_tokens'] == 5 and view['total']['unassigned_model_calls'] == 1
    # A removed project's rounds were still spent.
    assert view['total']['codex_runs'] == 2 and view['total']['codex_input_tokens'] == 2_000_000


def test_paused_or_unconsented_pipeline_project_is_not_scheduled(tmp_path):
    app, pipeline, _calls = configured(tmp_path, reply())
    store = app.state.studio_store
    paused = pipeline.repository.create_project('Synthetic Paused').id
    store.upsert_project(paused, {}, consent=True)
    unconsented = pipeline.repository.create_project('Synthetic Draft').id
    store.upsert_project(unconsented, {}, consent=False)
    with closing(store._connect()) as db, db:
        db.execute("UPDATE studio_projects SET status='paused', last_external_at=? WHERE project_id=?",
                   (ago(days=3), paused))
    view = TestClient(app).get('/api/studio/portfolio/usage').json()
    for row in view['projects']:
        assert not row['auto'] and row['next_at'] is None and row['interval_hours'] is None
    assert view['total']['weekly_rounds'] == 0


def test_only_a_monitoring_round_counts_as_running(tmp_path):
    app, pipeline, _calls = configured(tmp_path, reply())
    store = app.state.studio_store
    pid = pipeline.repository.create_project('Synthetic Busy').id
    store.upsert_project(pid, {}, consent=True)
    store.enqueue(pid, 'internal')
    row = TestClient(app).get('/api/studio/portfolio/usage').json()['projects'][0]
    assert not row['running']
    store.enqueue(pid, 'collect')
    row = TestClient(app).get('/api/studio/portfolio/usage').json()['projects'][0]
    assert row['running']


def test_codex_rounds_that_spent_nothing_are_not_counted(tmp_path):
    app, _pipeline, _calls = configured(tmp_path, reply())
    pid = agent_project(app)
    store = app.state.studio_store
    with closing(store._connect()) as db, db:
        for run_id, status in [('r-early', 'failed'), ('r-now', 'running')]:
            db.execute('INSERT INTO studio_agent_runs (id,project_id,connection_id,trigger,status,created_at) '
                       'VALUES (?,?,?,?,?,?)', (run_id, pid, 'c', 'manual', status, ago(hours=1)))
        db.execute("INSERT INTO studio_direct_model_calls (id,provider,status,created_at) VALUES ('d2','p','unknown',?)",
                   (ago(hours=1),))
    view = TestClient(app).get('/api/studio/portfolio/usage').json()
    assert view['projects'][0]['codex']['runs'] == 2  # the two from agent_project inside the window
    assert view['projects'][0]['running']
    assert view['total']['model_unknown_calls'] == 1
