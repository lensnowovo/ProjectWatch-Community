import copy
import json

import pytest
from test_studio_application_parity import headers, setup_app


def payload(version=1):
    claim = {'text': 'Synthetic maker supplies connectors.', 'refs': ['N1']}
    return {'expected_version': version, 'idempotency_key': 'batch-1', 'producer': 'Codex',
            'sources': [{'id': 'N1', 'kind': 'public', 'title': 'New factory',
                         'url': 'https://company.example/news/1', 'text': 'Factory opened in July.',
                         'read_scope': 'summary', 'published_at': '2026-07-08'}],
            'news': [{'key': 'factory-open', 'title': 'Factory opened', 'summary': 'A new factory opened.',
                      'impact': 'Agent interpretation: monitor ramp-up.', 'category': 'company',
                      'event_at': '2026-07-03', 'refs': ['N1']}],
            'company': {'one_liner': claim, 'summary': claim, 'sections': [{'title': '业务与产品', 'points': [claim]}]},
            'brief': {'headline': 'Monitor factory ramp-up', 'summary': claim},
            'deep': {'headline': 'Monitor execution, not just capacity plans',
                     'position': {'supporting': [claim]}, 'industry': {'drivers': [claim]}}}


def route(pid):
    return f'/api/studio/agent/projects/{pid}/results'


def test_partial_agent_draft_keeps_valid_outputs_and_reports_persisted_delivery(tmp_path):
    from project_watch.studio.agent_results import round_delivery

    app, web, pid, grant = setup_app(tmp_path)
    body = payload()
    company = web.get(f'/api/studio/projects/{pid}').json()['project']['name']
    body['sources'][0]['text'] = f'{company} and Synthetic buyer signed a factory supply contract.'
    claim = {'text': 'The contract indicates a new outlet.', 'refs': ['N1']}
    invalid = {'text': 'Unlinked claim', 'refs': ['absent']}
    body['brief']['summary']['text'] = '已执行36次联网搜索，79条查询。'
    body['news'].append({**body['news'][0], 'key': 'bad-row', 'refs': ['absent']})
    body['pages'] = {'external': {'sentences': [claim], 'details': [claim]}, 'chain': {'sentences': [invalid]}}
    body['deep']['position']['summary'] = 'A new outlet is confirmed.'
    body['deep']['technology'] = {'industry': [invalid]}
    body['relations'] = [{'target': 'Synthetic buyer', 'role': 'customer', 'basis': claim},
                         {'target': 'Somebody else', 'role': 'partner', 'basis': claim}]
    endpoint = route(pid) + '/draft'
    response = web.post(endpoint, headers=headers(grant), json=body)
    assert response.status_code == 200, response.text
    receipt = response.json()
    assert receipt['news_count'] == receipt['relations_count'] == 1
    assert receipt['pages'] == ['external'] and receipt['judgment_sections'] == ['position']
    assert receipt['scope_version']
    assert {r['field'] for r in receipt['rejected']} == {
        'brief.summary', 'deep.technology.refs', 'news.1.refs', 'pages.chain.refs', 'relations.1.basis',
    }
    assert web.post(endpoint, headers=headers(grant), json=body).json() == receipt
    changed = copy.deepcopy(body)
    changed['news'][1]['refs'] = ['still-absent']
    assert web.post(endpoint, headers=headers(grant), json=changed).status_code == 409
    delivery = round_delivery(app.state.studio_store, pid, [receipt, {'batch_id': receipt['batch_id']}])
    assert delivery == {'state': 'partial', 'news': 1, 'pages': ['external'], 'judgments': ['position'],
                        'relations': 1, 'brief': False, 'research_notes': [body['brief']['summary']['text']]}
    detail = web.get(f'/api/studio/projects/{pid}').json()
    assert detail['page_summaries']['external']['text'] == claim['text']
    assert detail['page_summaries']['external']['details'][0]['refs'][0]['url'] == body['sources'][0]['url']
    assert not (detail['brief'] or {}).get('summary')
    context = web.get(route(pid) + '/context', headers=headers(grant)).json()
    assert context['news'][0]['key'] == 'factory-open' and 'signed a factory' not in json.dumps(context)

    later = {k: body[k] for k in ('producer', 'sources')}
    later.update(expected_version=receipt['version'], idempotency_key='batch-2',
                 deep={'headline': 'Technology', 'technology': {'summary': claim['text'], 'industry': [claim]}})
    next_receipt = web.post(endpoint, headers=headers(grant), json=later).json()
    assert next_receipt['judgment_sections'] == ['technology']
    insight = web.get(f'/api/studio/projects/{pid}/insight').json()['record']['analysis']
    assert insight['position']['summary'] == body['deep']['position']['summary']
    assert insight['technology']['summary'] == claim['text']
    assert web.get(route(pid) + '/context', headers=headers(grant)).json()['news'] == context['news']


def test_legacy_process_brief_gets_saved_company_signal_without_rewriting_history(tmp_path):
    _, web, pid, grant = setup_app(tmp_path)
    body = payload()
    body['brief']['summary']['text'] = '已执行36次联网搜索调用、79条查询。'
    response = web.post(route(pid), headers=headers(grant), json=body)
    assert response.status_code == 201
    detail = web.get(f'/api/studio/projects/{pid}').json()
    assert detail['brief']['summary'] == 'Factory opened. Agent interpretation: monitor ramp-up.'
    assert detail['brief']['summary_refs'][0]['url'] == body['sources'][0]['url']
    assert detail['page_summaries']['brief']['details'][0]['text'] == 'A new factory opened.'
    assert web.get(route(pid) + '/current', headers=headers(grant)).json()['record']['brief']['summary'] == body['brief']['summary']


def test_round_trip_atomic_replay_and_existing_pages(tmp_path):
    app, web, pid, grant = setup_app(tmp_path)
    app.state.studio_store.set_note(pid, 'Keep human note')
    app.state.studio_store.put_brief(pid, {'headline': 'System snapshot', 'updated_at': '2025-01-01'})
    version = web.get(f'/api/studio/projects/{pid}').json()['project']['config_version']
    body = payload(version)
    response = web.post(route(pid), headers=headers(grant), json=body)
    assert response.status_code == 201, response.text
    result = response.json()
    assert result['job_status'] == 'not_requested' and result['news_count'] == 1
    assert web.post(route(pid), headers=headers(grant), json=body).json() == result
    detail = web.get(f'/api/studio/projects/{pid}').json()
    assert detail['brief']['headline'] == body['brief']['headline']
    assert detail['profile']['origin']['producer'] == 'Codex'
    assert detail['profile']['sections'][0]['points'][0]['refs'][0]['url'].startswith('https:')
    assert detail['project']['note'] == 'Keep human note' and not detail['jobs']
    assert app.state.studio_store.get_brief(pid)['headline'] == 'System snapshot'
    feed = web.get(f'/api/studio/feed?project_id={pid}').json()
    assert len(feed) == 1 and feed[0]['extra']['agent_result']['producer'] == 'Codex'
    assert feed[0]['published_at'] == '2026-07-08'
    events = web.get(f'/api/studio/events?project_id={pid}').json()
    assert events[0]['event_at'] == '2026-07-03'
    assert events[0]['sources'][0]['extra']['source_published_at'] == '2026-07-08'
    deep = web.get(f'/api/studio/projects/{pid}/insight').json()['record']
    assert deep['analysis']['headline'] == body['deep']['headline']
    assert deep['origin']['producer'] == 'Codex' and deep['analysis']['position']['verdict'] == 'unclear'
    changed = copy.deepcopy(body)
    changed['brief']['headline'] = 'different'
    assert web.post(route(pid), headers=headers(grant), json=changed).status_code == 409
    history = web.get(route(pid), headers=headers(grant)).json()
    assert len(history['items']) == 1
    assert web.get(route(pid)+'/current',headers=headers(grant)).json()['record']['brief']['headline']==body['brief']['headline']


@pytest.mark.parametrize('case', ['reader', 'revoked', 'other_project', 'stale'])
def test_permissions_and_cas(tmp_path, case):
    app, web, pid, grant = setup_app(tmp_path)
    body = payload()
    if case == 'reader':
        grant = web.post(f'/api/studio/projects/{pid}/agent-grants', json={'permission':'read','label':'reader'}).json()
    elif case == 'revoked':
        web.delete(f'/api/studio/projects/{pid}/agent-grants/{grant["id"]}')
    elif case == 'other_project':
        other = app.state.intake_worker.repository.create_project('Other')
        app.state.studio_store.upsert_project(other.id, {'legal_name':'Other'}, consent=False)
        pid = other.id
    else:
        body['expected_version'] = 99
    response = web.post(route(pid), headers=headers(grant), json=body)
    assert response.status_code == (409 if case == 'stale' else 403)
    assert not app.state.studio_store.list_events(project_id=pid)


@pytest.mark.parametrize('change', ['bad_url','private_url','commercial','unknown_ref','internal_news','missing_internal'])
def test_reject_before_any_partial_write(tmp_path, change):
    app, web, pid, grant = setup_app(tmp_path)
    body = payload()
    if change == 'bad_url':
        body['sources'][0]['url'] = 'javascript:alert(1)'
    elif change == 'private_url':
        body['sources'][0]['url'] = 'http://127.0.0.1/private'
    elif change == 'commercial':
        body['sources'][0]['kind'] = 'commercial'
    elif change == 'unknown_ref':
        body['company']['summary']['refs'] = ['absent']
    else:
        body['sources'].append({'id':'D1','kind':'internal','title':'BP','source_id':'not-in-project','locator':'slide 1'})
        if change == 'internal_news':
            body['news'][0]['refs'] = ['D1']
        else:
            body['company']['summary']['refs'] = ['D1']
    assert web.post(route(pid), headers=headers(grant), json=body).status_code in (403,422)
    assert not app.state.studio_store.list_events(project_id=pid)
    assert app.state.studio_store.get_profile(pid) is None


def test_later_revision_keeps_read_state_and_history(tmp_path):
    app, web, pid, grant = setup_app(tmp_path)
    body = payload()
    first = web.post(route(pid), headers=headers(grant), json=body).json()
    event = app.state.studio_store.list_events(project_id=pid)[0]
    app.state.studio_store.set_event_status(event['id'], 'read')
    body['expected_version'] = first['version']
    body['idempotency_key'] = 'batch-2'
    body['news'][0]['impact'] = 'Updated interpretation.'
    assert web.post(route(pid), headers=headers(grant), json=body).status_code == 201
    events = app.state.studio_store.list_events(project_id=pid)
    assert len(events) == 1 and events[0]['status'] == 'read'
    assert len(web.get(route(pid), headers=headers(grant)).json()['items']) == 2
    # Persistent reopen, without invoking providers.
    from project_watch.studio.store import StudioStore
    reopened = StudioStore(app.state.studio_store.db_path)
    assert json.loads(reopened.get_state(f'agent_results:{pid}'))['producer'] == 'Codex'


def test_internal_scope_exact_locator_and_no_public_export(tmp_path):
    from project_watch.domain import FragmentInput

    app, web, pid, public = setup_app(tmp_path)
    service = app.state.studio_application
    private = service.issue_grant(pid, 'write', 'private', allow_internal=True)
    repo = app.state.intake_worker.repository
    source = repo.add_source(pid, kind='document', reference='synthetic.txt', content_sha256='a'*64)
    repo.enqueue_intake(pid, source.id)
    job = repo.claim_next_intake()
    repo.complete_intake(job.id, [FragmentInput(ordinal=1,locator='line 1',text='Private synthetic business')])
    body = payload()
    body['sources'].append({'id':'D1','kind':'internal','title':'Private', 'source_id':source.id,'locator':'line 1'})
    body['company']['summary']['refs'] = ['D1']
    assert web.post(route(pid), headers=headers(public), json=body).status_code == 403
    response = web.post(route(pid), headers=headers(private), json=body)
    assert response.status_code == 201, response.text
    assert not web.get(route(pid),headers=headers(public)).json()['items']
    assert web.get(route(pid)+'/current',headers=headers(public)).json()['record'] is None
    assert web.get(route(pid)+'/current',headers=headers(private)).json()['record']['company']
    assert len(web.get(route(pid),headers=headers(private)).json()['items']) == 1
    package = service.material_package(pid, include_internal=False)
    assert 'Private synthetic business' not in json.dumps(package)
    profile = web.get(f'/api/studio/projects/{pid}').json()['profile']
    assert profile['origin']['producer']=='Codex'
    assert not app.state.studio_store.jobs(pid)


def test_removed_project_and_stale_revision_do_not_publish(tmp_path):
    app, web, pid, grant = setup_app(tmp_path)
    app.state.studio_store.remove_project(pid)
    assert web.post(route(pid), headers=headers(grant), json=payload()).status_code == 404
    assert not app.state.studio_store.list_events(project_id=pid)


def test_unreferenced_high_confidence_is_not_published(tmp_path):
    _, web, pid, grant = setup_app(tmp_path)
    body = payload()
    body['deep']['technology']={'maturity':'frontier','consensus':'consensus','confidence':'high'}
    assert web.post(route(pid),headers=headers(grant),json=body).status_code==201
    technology=web.get(f'/api/studio/projects/{pid}/insight').json()['record']['analysis']['technology']
    assert technology['maturity']=='unclear' and technology['confidence']=='low'


def test_unknown_event_date_uses_old_publication_not_import_time_for_recency(tmp_path):
    app, web, pid, grant=setup_app(tmp_path)
    body=payload()
    body['news'][0]['event_at']=None
    body['sources'][0]['published_at']='2020-01-01'
    assert web.post(route(pid),headers=headers(grant),json=body).status_code==201
    assert not app.state.studio_store.list_events(project_id=pid,since_days=60)
    event=app.state.studio_store.list_events(project_id=pid)[0]
    assert event['event_at'] is None
    assert event['sources'][0]['published_at']=='2020-01-01'

@pytest.mark.parametrize('variant', ['same_event', 'different_model', 'different_date', 'planned', 'different_url'])
def test_agent_incremental_event_identity_is_independent_of_generated_key(tmp_path, variant):
    app, web, pid, grant = setup_app(tmp_path)
    original = payload()
    source = original['sources'][0]
    source.update(url='https://company.example/news/2026/42', title='Official product launch')
    event = original['news'][0]
    event.update(key='old-key', title='合成厂商发售两款便携仪器',
                 summary='合成厂商同日推出AB20和CD30两款便携仪器。')
    first = web.post(route(pid), headers=headers(grant), json=original)
    assert first.status_code == 201, first.text
    store = app.state.studio_store
    saved = store.list_events(project_id=pid)[0]
    store.set_event_status(saved['id'], 'read')
    update = copy.deepcopy(original)
    update.update(expected_version=first.json()['version'], idempotency_key='batch-2')
    changed = update['news'][0]
    changed.update(key='new-key', title='合成厂商推出AB20与CD30', summary='AB20和CD30两款仪器今天开售。')
    if variant == 'different_model':
        changed.update(title='合成厂商推出AB21与CD30', summary='AB21和CD30两款仪器今天开售。')
    if variant == 'different_date':
        changed['event_at'] = '2026-07-04'
    if variant == 'planned':
        changed['title'] = '合成厂商计划推出AB20与CD30'
    if variant == 'different_url':
        update['sources'][0]['url'] = 'https://company.example/news/2026/43'
    response = web.post(route(pid), headers=headers(grant), json=update)
    assert response.status_code == 201, response.text
    assert web.post(route(pid), headers=headers(grant), json=update).json() == response.json()
    latest = web.get(route(pid) + '/current', headers=headers(grant)).json()['record']
    assert latest['news'][0]['event_at'] == changed['event_at']
    assert len(store.list_events(project_id=pid)) == (1 if variant == 'same_event' else 2)
    if variant == 'same_event':
        assert latest['event_ids']['new-key'] == saved['id']
        saved_again = store.list_events(project_id=pid)[0]
        assert (saved_again['title'], saved_again['status']) == (saved['title'], 'read')
        assert len(web.get(f'/api/studio/feed?project_id={pid}').json()) == 1

def test_agent_changed_key_stays_linked_with_another_article_and_preserves_dismissal(tmp_path):
    app, web, pid, grant = setup_app(tmp_path)
    original = payload()
    first = web.post(route(pid), headers=headers(grant), json=original)
    assert first.status_code == 201, first.text
    store = app.state.studio_store
    initial = store.list_events(project_id=pid)[0]
    update = copy.deepcopy(original)
    update.update(expected_version=first.json()['version'], idempotency_key='changed-key')
    update['news'][0].update(key='same-event-new-key')
    second = web.post(route(pid), headers=headers(grant), json=update)
    assert second.status_code == 201, second.text
    assert len(store.list_events(project_id=pid)) == 1
    update.update(expected_version=second.json()['version'], idempotency_key='second-article')
    update['sources'][0]['url'] = 'https://another.example/news/a'
    third = web.post(route(pid), headers=headers(grant), json=update)
    assert third.status_code == 201, third.text
    assert len(store.list_events(project_id=pid)) == 1
    assert len(web.get(f'/api/studio/events?project_id={pid}').json()[0]['sources']) == 2
    store.set_event_status(initial['id'], 'dismissed')
    update.update(expected_version=third.json()['version'], idempotency_key='already-dismissed')
    update['sources'][0]['url'] = original['sources'][0]['url']
    update['news'][0]['key'] = 'another-key'
    fourth = web.post(route(pid), headers=headers(grant), json=update)
    assert fourth.status_code == 201, fourth.text
    assert not store.list_events(project_id=pid)
    assert web.get(route(pid)+'/current', headers=headers(grant)).json()['record']['event_ids']['another-key'] == initial['id']


@pytest.mark.parametrize('a,b', [
    ('合成公司宣布与甲方签订智能制造设备长期采购合同', '合成公司宣布与乙方签订智能制造设备长期采购合同'),
    ('合成公司宣布在苏州启动工业传感器生产基地建设', '合成公司宣布在杭州启动工业传感器生产基地建设'),
    ('合成公司在日本发布AB20与CD30', '合成公司在韩国推出AB20与CD30'),
])
def test_shared_article_does_not_join_distinct_counterparties_or_markets(a, b):
    from types import SimpleNamespace

    from project_watch.studio.agent_results import _same_event

    assert not _same_event(SimpleNamespace(title=a, summary=a), {'title': b, 'summary': b},
                           ['合成公司'], 'https://company.example/news/33')


@pytest.mark.parametrize('headline,first,second', [
    ('合成厂发布财务报告', '2025年第一季度营收4亿元。', '2025年第三季度营收4亿元。'),
    ('合成厂披露采购合同', '与合成甲方签署工业设备采购合同。', '与合成乙方签署工业设备采购合同。'),
])
def test_generic_shared_headline_does_not_override_specific_summary(headline, first, second):
    from types import SimpleNamespace

    from project_watch.studio.agent_results import _same_event

    assert not _same_event(SimpleNamespace(title=headline, summary=first),
                           {'title': headline, 'summary': second}, ['合成厂'], 'https://example.test/digest')


def test_matching_key_revises_its_source_but_another_key_cannot(tmp_path):
    app, web, pid, grant = setup_app(tmp_path)
    request = payload()
    first = web.post(route(pid), headers=headers(grant), json=request).json()
    request['news'][0]['key'] = 'alias'
    request.update(expected_version=first['version'], idempotency_key='alias-start')
    second = web.post(route(pid), headers=headers(grant), json=request).json()
    request['sources'][0]['text'] = 'The factory started pilot production in July.'
    request.update(expected_version=second['version'], idempotency_key='alias-correction')
    corrected = web.post(route(pid), headers=headers(grant), json=request)
    assert corrected.status_code == 201, corrected.text
    store = app.state.studio_store
    with store._connect() as db:
        assert db.execute("SELECT body FROM studio_items WHERE project_id=?", (pid,)).fetchone()[0] == request['sources'][0]['text']
    request['news'][0]['key'] = 'new-alias'
    request['sources'][0]['text'] = 'A different extraction for the same article.'
    request.update(expected_version=corrected.json()['version'], idempotency_key='new-alias')
    assert web.post(route(pid), headers=headers(grant), json=request).status_code == 201
    with store._connect() as db:
        assert db.execute("SELECT body FROM studio_items WHERE project_id=?", (pid,)).fetchone()[0] == 'The factory started pilot production in July.'
