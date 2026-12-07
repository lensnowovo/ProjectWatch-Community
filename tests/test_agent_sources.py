"""Announcements and the official website read beside a Codex round. Synthetic, no network."""

import json
from types import SimpleNamespace

from test_agent_runs import enable, setup

from project_watch.feeds import FeedError
from project_watch.studio import agent_sources
from project_watch.studio.http import Http, Response

NAME = 'Synthetic Cells'


def announcement(n, *, names=True):
    return {'announcementId': str(n), 'announcementTitle': f'Partner filing {n}', 'secName': 'Listed Partner',
            'announcementTime': 1792454400000 + n, 'adjunctUrl': f'finalpage/2026-10-20/{n}.PDF',
            'announcementContent': NAME if names else 'other'}


class Execution:
    """Replays each logical request once, like the job journal."""

    def __init__(self, store, pid):
        self.store, self.job, self.checkpoints, self.sent = store, {'project_id': pid, 'id': 'job'}, {}, []

    def read_checkpoint(self, key):
        return self.checkpoints.get(key)

    def checkpoint(self, key, value):
        self.checkpoints[key] = value

    def call(self, _kind, _key, request, provider=''):
        return request()

    def usage(self):
        return {}


def cninfo(rows, pdfs, sent):
    def send(_method, url, *_args):
        sent.append(url)
        if 'fulltextSearch' in url:
            return Response(200, {}, json.dumps({'announcements': rows, 'totalAnnouncement': len(rows)}).encode())
        return Response(200, {}, pdfs.get(url.rsplit('/', 1)[-1], b'missing'))
    return Http(send)


def test_announcements_naming_the_company_are_saved_once_and_reused(tmp_path, monkeypatch):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store = app.state.studio_store
    monkeypatch.setattr('project_watch.studio.pipeline.filing_passages',
                        lambda pdf, names: f'[第1页] …{NAME} signed a supply agreement…' if NAME.encode() in pdf else '')
    # Full-text search also returns filings about other companies: those are never downloaded.
    rows = [announcement(n) for n in range(1, 4)] + [announcement(9, names=False)]
    pdfs = {'1.PDF': b'%PDF ' + NAME.encode(), '2.PDF': b'%PDF unrelated', '3.PDF': b'not a pdf',
            '9.PDF': b'%PDF ' + NAME.encode()}
    sent = []
    execution = Execution(store, pid)
    project = store.get_project(pid)
    saved, outcome = agent_sources.filings(None, execution, cninfo(rows, pdfs, sent), project, [NAME])
    assert len(saved) == 1 and outcome == {'announcements': 3, 'read': 3, 'errors': []}
    assert not any(url.endswith('/9.PDF') for url in sent)
    with store._connect() as db:
        record = json.loads(db.execute('SELECT record FROM studio_evidence_versions WHERE id=?',
                                       (saved[0],)).fetchone()[0])
    assert NAME in record['parts'][0]['text'] and record['source_metadata']['title'].startswith('Listed Partner')
    sent.clear()
    again, outcome = agent_sources.filings(None, execution, cninfo(rows, pdfs, sent), project, [NAME])
    assert again == saved and outcome['read'] == 0  # saved filings are reused, others are not read again
    assert not any(url.endswith('.PDF') for url in sent)


def test_new_announcement_reads_are_bounded_per_round(tmp_path, monkeypatch):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store = app.state.studio_store
    monkeypatch.setattr('project_watch.studio.pipeline.filing_passages', lambda pdf, names: f'{NAME} passage')
    rows = [announcement(n) for n in range(1, 12)]
    pdfs = {f'{n}.PDF': b'%PDF x' for n in range(1, 12)}
    saved, outcome = agent_sources.filings(None, Execution(store, pid), cninfo(rows, pdfs, []),
                                           store.get_project(pid), [NAME])
    assert outcome['read'] == agent_sources.FILING_READS == len(saved)


class Page:
    def __init__(self, body, url):
        self.body, self.headers, self.url = body.encode(), {'content-type': 'text/html; charset=utf-8'}, url


class Site:
    def __init__(self, pages):
        self.pages, self.requests = pages, []

    def get_response(self, url):
        self.requests.append(url)
        if url not in self.pages:
            raise FeedError('http_failure', status=404)
        return Page(self.pages[url], url)


HOME = (f'<html><body><nav><a href="/about/team">管理团队</a></nav><h1>{NAME} official site</h1>'
        '<p>Synthetic Cells builds cell analysis instruments.</p><p>Founded in 2020 in Hangzhou.</p></body></html>')
TEAM = '<ul><li>Founder and CEO: A. Example</li><li>CTO: B. Example</li><li>CFO: C. Example</li></ul>'


def test_the_official_site_is_found_from_saved_sources_and_its_pages_become_excerpts(tmp_path):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store, pipeline = app.state.studio_store, app.state.studio_pipeline
    with store._connect() as db:
        db.execute("INSERT INTO studio_items(id,project_id,key,category,title,url,source,snippet,collected_at) "
                   "VALUES ('i1',?,'k1','company',?,'https://cells.example/news/1','官网',?,'2026-12-01')",
                   (pid, f'{NAME} 官网 新闻', f'{NAME} 官方网站'))
    site = Site({'https://cells.example/': HOME, 'https://cells.example/about/team': TEAM})
    pipeline.article_reader = SimpleNamespace(transport=site)
    execution = Execution(store, pid)
    saved, outcome = agent_sources.website(pipeline, execution, store.get_project(pid), [NAME])
    assert outcome['site'] == 'https://cells.example/' and outcome['pages'] == 2 and len(saved) == 2
    texts = []
    with store._connect() as db:
        for eid in saved:
            texts.append(json.loads(db.execute('SELECT record FROM studio_evidence_versions WHERE id=?',
                                                (eid,)).fetchone()[0])['parts'][0]['text'])
    assert any('Founder and CEO' in text for text in texts)
    # The next round reads the same pages without searching for the site again.
    again, outcome = agent_sources.website(pipeline, Execution(store, pid), store.get_project(pid), [NAME])
    assert outcome['pages'] == 2 and sorted(again) == sorted(saved)  # unchanged pages keep their versions


def test_a_partner_page_that_names_the_company_does_not_become_its_website(tmp_path):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store, pipeline = app.state.studio_store, app.state.studio_pipeline
    with store._connect() as db:
        db.execute("INSERT INTO studio_items(id,project_id,key,category,title,url,source,snippet,collected_at) "
                   "VALUES ('i1',?,'k1','company',?,'https://partner.example/news/1','合作方',?,'2026-12-01')",
                   (pid, f'Partner signs with {NAME}', f'{NAME} and Partner'))
    site = Site({'https://partner.example/': f'<html><body><h1>Partner</h1><p>News: {NAME}</p><p>a</p><p>b</p></body></html>'})
    pipeline.article_reader = SimpleNamespace(transport=site)
    saved, outcome = agent_sources.website(pipeline, Execution(store, pid), store.get_project(pid), [NAME])
    assert saved == [] and outcome == {'status': 'no_candidate'} and site.requests == []


def test_a_minor_page_change_keeps_the_saved_version(tmp_path):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store, pipeline = app.state.studio_store, app.state.studio_pipeline
    lines = ''.join(f'<p>{NAME} capability line {n}.</p>' for n in range(20))
    pages = {'https://cells.example/': f'<html><body><h1>{NAME} official site</h1>{lines}<p>Copyright 2025</p></body></html>'}
    store.upsert_project(pid, {**store.get_project(pid), 'website': 'https://cells.example/'}, consent=True)
    pipeline.article_reader = SimpleNamespace(transport=Site(pages))
    first, _ = agent_sources.website(pipeline, Execution(store, pid), store.get_project(pid), [NAME])
    pages['https://cells.example/'] = pages['https://cells.example/'].replace('Copyright 2025', 'Copyright 2026')
    second, _ = agent_sources.website(pipeline, Execution(store, pid), store.get_project(pid), [NAME])
    assert first == second
    pages['https://cells.example/'] = f'<html><body><h1>{NAME} official site</h1><p>New business line.</p><p>x</p><p>y</p></body></html>'
    third, _ = agent_sources.website(pipeline, Execution(store, pid), store.get_project(pid), [NAME])
    assert third != first


def test_a_failing_source_is_recorded_and_the_other_still_runs(tmp_path, monkeypatch):
    from project_watch.studio.http import HttpError

    app, _web, _connection, pid, _runner = setup(tmp_path)
    store, pipeline = app.state.studio_store, app.state.studio_pipeline

    def refused(*_args):
        raise HttpError('project_not_consented')
    monkeypatch.setattr(agent_sources, 'filings', refused)
    monkeypatch.setattr(agent_sources, 'website', lambda *a: (['s1'], {'pages': 1}))
    monkeypatch.setattr(pipeline, 'tools', lambda *_a, **_k: (None, None, None, None))
    result = agent_sources.collect(pipeline, Execution(store, pid), None)
    assert result == {'evidence': ['s1'], 'filings': {'status': 'failed', 'error': 'project_not_consented'},
                      'site': {'pages': 1}}

    def lease_lost(*_args):
        raise RuntimeError('job lease expired or replaced')
    monkeypatch.setattr(agent_sources, 'filings', lease_lost)
    import pytest
    with pytest.raises(RuntimeError):
        agent_sources.collect(pipeline, Execution(store, pid), None)


def test_no_site_is_adopted_when_no_candidate_names_the_company(tmp_path):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store, pipeline = app.state.studio_store, app.state.studio_pipeline
    pipeline.article_reader = SimpleNamespace(transport=Site({}))
    saved, outcome = agent_sources.website(pipeline, Execution(store, pid), store.get_project(pid), [NAME])
    assert saved == [] and outcome == {'status': 'no_candidate'}


def test_collect_saves_its_outcome_so_a_resumed_job_reads_nothing_again(tmp_path, monkeypatch):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store, pipeline = app.state.studio_store, app.state.studio_pipeline
    calls = []
    monkeypatch.setattr(agent_sources, 'filings', lambda *a: calls.append('filings') or (['f1'], {'read': 1}))
    monkeypatch.setattr(agent_sources, 'website', lambda *a: calls.append('site') or (['s1'], {'pages': 1}))
    monkeypatch.setattr(pipeline, 'tools', lambda *_a, **_k: (None, None, None, None))
    execution = Execution(store, pid)
    first = agent_sources.collect(pipeline, execution, None)
    assert first['evidence'] == ['f1', 's1'] and calls == ['filings', 'site']
    assert agent_sources.collect(pipeline, execution, None) == first and calls == ['filings', 'site']


def test_an_excerpt_titled_as_the_brands_official_site_proposes_its_homepage(tmp_path):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store = app.state.studio_store
    with store._connect() as db:
        db.execute("INSERT INTO studio_items(id,project_id,key,category,title,url,source,snippet,collected_at) "
                   "VALUES ('i1',?,'k1','company','SynCel官网公司介绍','https://syncel.example/about','官网',"
                   "'An English introduction','2026-12-01')", (pid,))
        db.execute("INSERT INTO studio_items(id,project_id,key,category,title,url,source,snippet,collected_at) "
                   "VALUES ('i2',?,'k2','company','官网 coverage','https://news.qq.com/a/1','媒体','x','2026-12-01')",
                   (pid,))
    assert agent_sources.candidates(store, pid, [NAME]) == ['https://syncel.example/']


def test_a_homepage_saved_as_company_background_proposes_itself(tmp_path):
    from project_watch.studio import agent_analysis

    app, _web, _connection, pid, _runner = setup(tmp_path)
    store = app.state.studio_store
    with store._connect() as db, db:
        agent_analysis.register_background(store, db, pid, 'company', {
            'url': 'https://syncel.example/', 'title': 'SynCel | Cell analysis', 'published_at': None,
            'text': 'SynCel builds instruments.'}, '')
        agent_analysis.register_background(store, db, pid, 'company', {
            'url': 'https://press.example/story', 'title': 'SynCel raises funds', 'published_at': None,
            'text': 'SynCel raised a round.'}, '')
    assert agent_sources.candidates(store, pid, [NAME]) == ['https://syncel.example/']


def test_saved_announcements_appear_once_in_the_news_list_with_their_passage(tmp_path, monkeypatch):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store = app.state.studio_store
    monkeypatch.setattr('project_watch.studio.pipeline.filing_passages',
                        lambda pdf, names: f'[第1页] …{NAME} signed a supply agreement…')
    rows = [announcement(1), announcement(2), {**announcement(3), 'announcementTitle': f'关于与{NAME}签署合作协议的公告'}]
    pdfs = {f'{n}.PDF': b'%PDF x' for n in (1, 2, 3)}
    with store._connect() as db:  # Codex already reported the second announcement by its title
        db.execute("INSERT INTO studio_items(id,project_id,key,category,title,url,source,snippet,collected_at) "
                   "VALUES ('c1',?,'agent:c1','company','Listed Partner：Partner filing 2','https://x.example/2','媒体','',"
                   "'2026-12-01')", (pid,))
        # Another issuer's report with a generic title does not hide this one.
        db.execute("INSERT INTO studio_items(id,project_id,key,category,title,url,source,snippet,collected_at) "
                   "VALUES ('c2',?,'agent:c2','company','Other Issuer：Partner filing 1','https://x.example/1','媒体','',"
                   "'2026-12-01')", (pid,))
    execution = Execution(store, pid)
    for _ in range(2):
        agent_sources.filings(None, execution, cninfo(rows, pdfs, []), store.get_project(pid), [NAME])
    with store._connect() as db:
        items = db.execute("SELECT i.title,i.importance,e.importance,v.read_status FROM studio_items i "
                           "JOIN studio_events e ON e.id=i.event_id JOIN studio_item_evidence v ON v.item_id=i.id "
                           "WHERE i.project_id=? AND i.source='巨潮资讯' ORDER BY i.title", (pid,)).fetchall()
    assert [(r[0], r[1]) for r in items] == [
        ('Listed Partner：Partner filing 1', 'routine'),
        (f'Listed Partner：关于与{NAME}签署合作协议的公告', 'notable')]
    assert all(r[2] == r[1] and r[3] == 'agent_excerpt' for r in items)
    with store._connect() as db:
        summary = db.execute("SELECT e.summary FROM studio_events e JOIN studio_items i ON i.event_id=e.id "
                             "WHERE i.source='巨潮资讯' LIMIT 1").fetchone()[0]
    assert summary.startswith(NAME) and '[第' not in summary  # around the mention, without the page marker
    long = 'x' * 500 + NAME + 'y' * 500
    card = agent_sources._around(long, [NAME])
    assert NAME in card and len(card) < 260 and card.startswith('…') and card.endswith('…')


def test_a_later_codex_report_of_a_listed_announcement_joins_its_event(tmp_path, monkeypatch):
    from datetime import date

    from project_watch.studio import agent_results

    app, _web, _connection, pid, _runner = setup(tmp_path)
    store = app.state.studio_store
    monkeypatch.setattr('project_watch.studio.pipeline.filing_passages', lambda pdf, names: f'{NAME} passage')
    agent_sources.filings(None, Execution(store, pid), cninfo([announcement(1)], {'1.PDF': b'%PDF x'}, []),
                          store.get_project(pid), [NAME])
    url = 'https://static.cninfo.com.cn/finalpage/2026-10-20/1.PDF'
    news = SimpleNamespace(event_at=date(2026, 10, 20), refs=['S1'], category='company', title='t', summary='s')
    with store._connect() as db:
        listed = db.execute("SELECT event_id FROM studio_items WHERE key LIKE 'filing:%'").fetchone()[0]
        assert agent_results._matching_event(db, pid, 'Codex', news, {'S1': {'url': url}}, []) == listed


def test_a_saved_round_marks_the_scope_items_as_run(tmp_path):
    app, web, connection, pid, runner = setup(tmp_path)
    assert enable(web, pid, connection).status_code == 200
    plan = app.state.studio_pipeline.monitoring_plan
    watch = plan.add(pid, {'text': 'Partner supply relationship', 'queries': ['Synthetic Cells supply']},
                     actor='agent', origin='draft', visibility='public', reason='synthetic')
    run_id = runner.enqueue(pid, 'manual')
    assert runner._claim()['id'] == run_id
    hidden = plan.add(pid, {'text': 'Internal question', 'queries': ['Synthetic Cells board']},
                      actor='agent', origin='draft', visibility='internal', reason='synthetic')
    empty = plan.add(pid, {'text': 'No queries yet'}, actor='agent', origin='draft', visibility='public',
                     reason='synthetic')
    runner._finish(run_id, 'done', receipts=[{'saved': True, 'watch_id': 'scope-only'}])
    assert not next(w for w in plan.monitor.watchpoints(pid) if w['id'] == watch['id'])['last_run_at']
    run_id = runner.enqueue(pid, 'manual')
    assert runner._claim()['id'] == run_id
    runner._finish(run_id, 'done', receipts=[{'saved': True, 'batch_id': 'b1'}])
    rows = {w['id']: w for w in plan.monitor.watchpoints(pid)}
    assert rows[watch['id']]['last_run_at'] and rows[watch['id']]['last_attempt_at']
    assert not rows[hidden['id']]['last_run_at'] and not rows[empty['id']]['last_run_at']
