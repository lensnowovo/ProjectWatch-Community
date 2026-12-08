"""Gaps a Codex round is asked to fill: the official site, thin profile kinds, pages never written. Synthetic."""

import json
from contextlib import closing

from test_agent_runs import codex, enable, setup  # noqa: F401  (codex is a fixture)

from project_watch.studio import agent_gaps
from project_watch.studio.agent_analysis import INPUT
from project_watch.studio.questions import QuestionLedger


def profile(store, pid, kinds):
    with closing(store._connect()) as db, db:
        db.execute('INSERT OR REPLACE INTO studio_public_profile VALUES (?,?,?)',
                   (pid, json.dumps({'facts': [{'kind': kind} for kind in kinds]}), '2026-12-08'))


def plan(store, pid, pages, sections=()):
    job = store.enqueue(pid, 'analyze', input_version='agent-analysis:run-' + '-'.join(pages))
    with closing(store._connect()) as db, db:
        db.execute('INSERT INTO studio_job_checkpoints VALUES (?,?,?)',
                   (job['id'], INPUT, json.dumps({'pages': list(pages), 'sections': list(sections)})))


def test_gaps_name_the_missing_site_profile_kinds_and_unwritten_pages(tmp_path):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store = app.state.studio_store
    profile(store, pid, ['business', 'business', 'product', 'founded', 'location', 'milestone'])
    plan(store, pid, ['chain', 'overview'], ['industry'])
    with closing(store._connect()) as db:
        db.execute('PRAGMA foreign_keys=OFF')
        with db:
            db.execute('INSERT INTO studio_insight_heads VALUES (?,?,?)', (pid, 'page-summary:overview', 'x'))
    project = store.get_project(pid)
    ask, still_open = agent_gaps.find(store, project)
    assert ask == still_open == ['site', 'profile:person', 'profile:financing', 'direction:chain', 'direction:industry']
    text = agent_gaps.instructions(ask, project)
    assert '“Synthetic Cells 官网”' in text and text.count('官网”') == 1  # one query when the names coincide
    assert '创始人与管理层' in text and '融资轮次与股东' in text and '主要客户' not in text
    assert 'direction=chain' in text and 'direction=industry' in text
    # The first round asks for every background direction itself; only the site is added.
    assert agent_gaps.find(store, project, foundation=True)[0] == ['site']
    assert agent_gaps.instructions([], project) == ''


def test_a_found_or_dismissed_site_is_not_a_gap(tmp_path):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store = app.state.studio_store
    profile(store, pid, list(agent_gaps.PROFILE) * 2)
    for status in ('found', 'dismissed'):
        store.set_state('site_discovery:' + pid, json.dumps({'status': status}))
        assert agent_gaps.find(store, store.get_project(pid)) == ([], [])


def test_a_gap_is_asked_for_three_rounds_and_then_left_alone(tmp_path):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store = app.state.studio_store
    profile(store, pid, list(agent_gaps.PROFILE) * 2)
    project = store.get_project(pid)
    for _ in range(agent_gaps.ROUNDS):
        ask, still_open = agent_gaps.find(store, project)
        assert ask == ['site']
        agent_gaps.mark_asked(store, pid, ask, still_open)
    # Exhausted but still open: the count is kept, so it is not asked again from zero.
    for _ in range(2):
        ask, still_open = agent_gaps.find(store, project)
        assert (ask, still_open) == ([], ['site'])
        agent_gaps.mark_asked(store, pid, ask, still_open)
    assert json.loads(store.get_state(agent_gaps.STATE + pid)) == {'site': agent_gaps.ROUNDS}
    # Resolved gaps drop out of the record.
    store.set_state('site_discovery:' + pid, json.dumps({'status': 'found'}))
    agent_gaps.mark_asked(store, pid, *agent_gaps.find(store, project))
    assert json.loads(store.get_state(agent_gaps.STATE + pid)) == {}


def test_a_round_prompt_carries_the_gaps_and_counts_them(tmp_path, codex):  # noqa: F811
    app, web, connection, pid, runner = setup(tmp_path)
    store = app.state.studio_store
    profile(store, pid, ['business', 'business', 'product', 'founded', 'location', 'financing'])
    enable(web, pid, connection, run_now=True)
    runner.step()
    prompt = json.loads(codex.read_text(encoding='utf-8'))['argv'][-1]
    assert '本轮补缺' in prompt and '官网' in prompt and '“Synthetic Cells 创始人”' in prompt
    assert prompt.index('本轮补缺') < prompt.index('3. 用 submit_monitoring_batch')
    assert json.loads(store.get_state(agent_gaps.STATE + pid)) == {'profile:person': 1, 'site': 1}


def test_quoted_queries_and_search_operators_match_by_their_words():
    watch = {'label': '临床进度', 'queries': ['"德睿智药" "MDR-001" “高血压”', '"InteraFold2" site:arxiv.org OR -招聘',
                                           'CellGemma and independent validation']}
    terms = QuestionLedger._material_terms(watch, {'legal_name': '杭州德睿智药科技有限公司'})
    assert {'MDR-001', '高血压', 'InteraFold2', 'CellGemma', 'independent', 'validation'} <= set(terms)
    assert not {t for t in terms if any(c in t for c in '"“”:') or t in ('OR', 'and', 'site', 'arxiv.org')}
    assert '德睿智药' not in terms and not any('招聘' in t for t in terms)
    assert QuestionLedger._term_match('MDR-001', '德睿智药 MDR-001 获批开展临床')


def test_a_foundation_round_keeps_the_other_gap_counts(tmp_path):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store = app.state.studio_store
    project = store.get_project(pid)
    ask, still_open = agent_gaps.find(store, project)
    agent_gaps.mark_asked(store, pid, ask, still_open)
    ask, still_open = agent_gaps.find(store, project, foundation=True)
    agent_gaps.mark_asked(store, pid, ask, still_open, foundation=True)
    counts = json.loads(store.get_state(agent_gaps.STATE + pid))
    assert counts['site'] == 2 and counts['profile:person'] == 1


def test_owner_added_site_pages_are_not_a_missing_site(tmp_path):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store = app.state.studio_store
    profile(store, pid, list(agent_gaps.PROFILE) * 2)
    app.state.studio_pipeline.monitor.add_page(pid, 'https://synthetic-cells.example/', '首页', 'home', 'owner')
    assert agent_gaps.find(store, store.get_project(pid)) == ([], [])


def test_a_failed_round_does_not_use_up_gaps(tmp_path, codex, monkeypatch):  # noqa: F811
    app, web, connection, pid, runner = setup(tmp_path)
    store = app.state.studio_store
    monkeypatch.setenv('FAKE_CODEX_MODE', 'fail')
    enable(web, pid, connection, run_now=True)
    runner.step()
    assert web.get(f'/api/studio/projects/{pid}/agent-auto').json()['last']['status'] == 'failed'
    assert store.get_state(agent_gaps.STATE + pid) is None


def test_trade_name_inside_a_term_and_bracketed_codes_stay_whole():
    project = {'legal_name': '杭州德睿智药科技有限公司'}
    terms = QuestionLedger._material_terms(
        {'label': '平台进展', 'queries': ['德睿智药平台 GLP-1(RA)', 'CAR-T 细胞 -招聘，融资进展']}, project)
    assert '德睿智药平台' in terms and 'GLP-1(RA)' in terms and '融资进展' in terms
    assert not any(t in ('平台', 'RA', '招聘') for t in terms)
