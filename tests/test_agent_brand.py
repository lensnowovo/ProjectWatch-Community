"""Brand names learned from sources, the company's own site in the profile, borrowed page facts. Synthetic."""

import json
from contextlib import closing
from types import SimpleNamespace

from test_agent_runs import setup

from project_watch.studio import agent_analysis, agent_sources, shared_public_facts
from project_watch.studio.monitoring_contracts import EvidenceInput, EvidencePart
from project_watch.studio.provenance import provenance
from project_watch.studio.public_profile import build_public_profile


def excerpt(store, pid, key, url, text, title='报道'):
    return store.evidence.save(EvidenceInput(
        project_id=pid, source_key=key, extraction_version='agent-public-background-v1',
        source_type='public_page', visibility='public', read_scope='partial',
        source_metadata={'title': title, 'url': url, 'published_at': '2026-01-01'},
        **provenance(url, text, company_website=''),
        parts=[EvidencePart(locator_kind='stored_text', locator='Agent public excerpt', text=text)]))['id']


def test_a_bracketed_latin_name_beside_the_company_name_becomes_a_brand(tmp_path):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store = app.state.studio_store
    with closing(store._connect()) as db, db:
        db.execute("UPDATE studio_projects SET legal_name='杭州合成智药科技有限公司' WHERE project_id=?", (pid,))
    excerpt(store, pid, 'agent-background:1', 'https://news.example/1',
            '与杭州合成智药科技有限公司（SynthRank Inc.，以下简称“合成智药”）达成合作；合成智药（SynthRank）')
    project = store.get_project(pid)
    # One source is not enough: a single bracket can hold anything.
    assert 'SynthRank' not in agent_sources.names_for(project, store)
    excerpt(store, pid, 'agent-background:2', 'https://news.example/2',
            'SynthRank（合成智药）宣布完成融资；合成智药（AI）平台；合成智药（Synth Ltd）')
    # Places, stages, product codes, addresses, tickers and sentence fragments are never brands.
    for n, text in enumerate(['合成智药（Shanghai）', '合成智药（Phase II）', '合成智药（Syn-001）', '合成智药（www.synth.example）',
                              '合成智药（NASDAQ: SYN）', 'Partnership between Big Pharma and Synth（合成智药）']):
        for copy in range(2):
            excerpt(store, pid, f'agent-background:x{n}{copy}', f'https://news.example/x{n}{copy}', text)
    names = agent_sources.names_for(project, store)
    assert names[-1] == 'SynthRank' and names.count('SynthRank') == 1
    assert not set(names) & {'AI', 'Synth', 'Shanghai', 'Phase II', 'Syn-001', 'www.synth.example', 'NASDAQ: SYN'}
    assert not any('Pharma' in n or 'Partnership' in n for n in names)
    assert 'SynthRank' not in agent_sources.names_for(project)  # without the store: registered names only


def test_official_hosts_come_from_the_website_or_an_adopted_site(tmp_path):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store = app.state.studio_store
    project = store.get_project(pid)
    assert agent_analysis.official_hosts(store, project) == []
    store.set_state('site_discovery:' + pid, json.dumps({'status': 'dismissed', 'url': 'https://synth.example/'}))
    assert agent_analysis.official_hosts(store, project) == []
    store.set_state('site_discovery:' + pid, json.dumps({'status': 'found', 'url': 'https://www.synth.example/'}))
    assert agent_analysis.official_hosts(store, project) == ['synth.example']
    assert agent_analysis.official_hosts(store, {**project, 'website': 'https://own.example/'}) == [
        'own.example', 'synth.example']
    # A platform page is never the company's own site, whoever entered it.
    assert agent_analysis.official_hosts(store, {**project, 'website': 'https://mp.weixin.qq.com/s/abc'}) == [
        'synth.example']


def test_the_profile_reads_the_companys_own_pages_without_its_name():
    seen = {}

    class Model:
        ready = True

        def json(self, _system, payload, **_kwargs):
            seen['listing'] = payload
            return {'facts': []}

    hits = [{'title': '公司历程', 'url': 'https://en.synth.example/about', 'body': '2021年完成A轮融资'},
            {'title': '另一家公司', 'url': 'https://other.example/x', 'body': '2021年完成A轮融资'}]
    project = {'name': '合成研究公司', 'legal_name': '合成研究公司'}
    build_public_profile(project, SimpleNamespace(has_search=False), Model(), hits, own_hosts=['synth.example'])
    assert '[P1] 公司历程' in seen['listing'] and '另一家公司' not in seen['listing']
    seen.clear()
    build_public_profile(project, SimpleNamespace(has_search=False), Model(), hits)
    assert '公司历程' not in seen.get('listing', '')


def test_an_unfilled_page_borrows_the_grounded_judgment_facts_of_its_subject():
    judgments = [{'section': 'chain', 'field': 'for', 'text': '甲与乙签署供货协议', 'refs': ['S2'], 'weight': 'high'},
                 {'section': 'position', 'field': 'for', 'text': '甲领先', 'refs': ['S1'], 'weight': 'high'}]
    pages = [{'section': 'brief', 'field': 'facts', 'text': '甲成立于2021年', 'refs': ['S1'], 'weight': 'high'}]
    out = shared_public_facts.borrowed(['brief', 'chain', 'competition'], pages, judgments)
    assert out == [{'section': 'chain', 'field': 'facts', 'text': '甲与乙签署供货协议', 'refs': ['S2'], 'weight': 'high'}]
    # A page the reply did fill keeps its own facts only.
    assert shared_public_facts.borrowed(['chain'], [{**pages[0], 'section': 'chain'}], judgments) == []
    # Page-scoped selections: refs are renumbered, and a fact citing an unselected source is left out.
    assert shared_public_facts.borrowed(['chain'], [], judgments, {'S2': 'S7'})[0]['refs'] == ['S7']
    assert shared_public_facts.borrowed(['chain'], [], judgments, {'S1': 'S7'}) == []
