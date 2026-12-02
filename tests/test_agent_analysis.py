"""Offline regression for Codex excerpts handed off to the shared model workflow."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event

import pytest
from test_agent_runs import enable, setup
from test_studio_agent_results import payload

from project_watch.studio import (
    agent_analysis,
    agent_results,
    analyze_job,
    material_snapshot,
    page_drafting,
    page_summaries,
    peer_editorial,
    section_analysis,
    shared_public_facts,
)
from project_watch.studio.execution import JobExecution
from project_watch.studio.settings import ModelConfig, StudioSettings


def _write(web, pid, grant, draft):
    result = web.post(f'/api/studio/agent/projects/{pid}/results/draft',
                      headers={'Authorization': 'Bearer ' + grant['token'],
                               'X-ProjectWatch-Instance': grant['instance_id']}, json=draft)
    assert result.status_code == 200, result.text
    return result.json()


@pytest.mark.parametrize('protocol', [None, 1, 2, 3, 4, 5, 'intro_unknown', 'narrow', 'narrow_unknown', 'repeat'])
def test_completed_codex_write_feeds_only_changed_peer_excerpts_to_both_consumers(tmp_path, monkeypatch, protocol):
    legacy = protocol is None
    intro_unknown = protocol == 'intro_unknown'
    narrow_unknown = protocol == 'narrow_unknown'
    narrow = protocol == 'narrow' or narrow_unknown
    app, web, connection, pid, runner = setup(tmp_path)
    store, pipeline = app.state.studio_store, app.state.studio_pipeline
    model = (ModelConfig(protocol='anthropic', base_url='https://analysis.example/v1',
                         model='synthetic-sonnet', api_key='synthetic-offline-key') if protocol == 5 else
             ModelConfig(base_url='https://open.bigmodel.cn/api/paas/v4',
                         model='glm-5.3-flash', api_key='synthetic-offline-key'))
    settings = StudioSettings(model=model)
    pipeline.settings_store.save(settings)
    grant = web.post(f'/api/studio/projects/{pid}/agent-grants', json={'permission': 'write', 'label': 'Offline handoff test'}).json()
    api = f'/api/studio/projects/{pid}'
    version = web.get(api).json()['project']['config_version']
    prior = payload(version)
    prior['sources'][0].update(text='Unrelated company excerpt should stay outside the peer update.',
                               read_scope='partial')
    prior.pop('company')
    prior.pop('brief')
    prior.pop('deep')
    previous = _write(web, pid, grant, prior)

    target = web.get('/api/studio/settings').json()['hybrid_model_target']
    enabled = enable(web, pid, connection, run_now=True, analyze_with_model=True, expected_analysis_binding=target['binding'])
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()['analyze_with_model']
    run = runner._claim()
    assert run
    body = payload(previous['version'])
    excerpt = 'Synthetic Cells opened a prototype line according to its 2026-07-08 announcement.'
    body['sources'][0].update(text=excerpt, url='https://peer.example/news/1', read_scope='partial')
    body['news'][0].update(category='competitor', key='peer-line', title='Peer prototype line opened')
    for field in ('company', 'brief', 'deep'):
        body.pop(field)
    body.update(idempotency_key='peer-batch')
    receipt = _write(web, pid, grant, body)
    runner._finish(run['id'], 'done', receipts=[receipt, previous], review_binding=agent_analysis.approved_binding(settings.model))

    claim = store.claim('round')
    assert claim['input_version'] == agent_analysis.PREFIX + run['id']
    execution = JobExecution(store, claim)
    plan = execution.read_checkpoint(agent_analysis.INPUT)
    assert plan['pages'] == ['competition'] and plan['sections'] == ['position']
    # A previously queued peer task retains the original workflow after an upgrade.
    assert plan.get('peer_editorial') == 5
    if legacy:
        del plan['peer_editorial']
    elif protocol in (1, 2, 3, 4):
        plan['peer_editorial'] = protocol
    execution.checkpoint(agent_analysis.INPUT, plan)
    assert len(plan['evidence']) == 1
    assert material_snapshot.peer_versions(store, pid) == set(plan['evidence'])
    if protocol == 5:
        from project_watch.studio.dispatch import NotSent

        with execution.call_scope({'model'}, admission=lambda: agent_analysis.require_current_model(
                pipeline.settings_store, plan['binding'])):
            pipeline.settings_store.update({'model': {'model': 'synthetic-replacement'}})
            with pytest.raises(NotSent, match='model_binding_changed'):
                execution.call('model', 'new-request-after-switch', lambda: pytest.fail('sent to the old model'))
        with closing(store._connect()) as db:
            assert db.execute('SELECT COUNT(*) FROM studio_job_calls WHERE job_id=?', (claim['id'],)).fetchone()[0] == 0
        pipeline.settings_store.save(settings)
    calls = []

    def model_answer(execution, _llm, requests, accept, **_options):
        if not requests:
            return {}
        assert len(requests) == 1
        key, _, encoded, scope, _ = requests[0]
        value = json.loads(encoded)
        if key.startswith(page_drafting.SYNTHESIS + ':'):
            assert execution.read_checkpoint(page_summaries.EXECUTION_PROTOCOL)['dated_claims']
            assert value['candidates'][0]['text'] == excerpt and 'materials' not in value
            return {key: accept({'status': 'ready', 'sentences': [{'text': excerpt, 'refs': ['S1']}],
                                 'details': []}, scope)}
        assert key.startswith('shared-public-extract:')
        [source] = value['materials'].values()
        assert source['text'] == excerpt and source['date'] == '2026-07-08'
        assert source['url'] == body['sources'][0]['url']
        assert list(value['page_contracts']) == ['competition'] and list(value['fields']) == ['position']
        with closing(store._connect()) as db, db:
            # The real extractor journals a model call before the page consumer starts.
            db.execute("INSERT INTO studio_job_calls (job_id,call_key,kind,provider,status,created_at) "
                       "VALUES (?,?,'model','synthetic','completed','2026-11-27')", (claim['id'], key))
        calls.append(key)
        [[ref]] = value['page_groups']
        return {key: accept({'judgments': [{'section': 'position', 'field': 'for', 'text': excerpt, 'quotes': {ref: excerpt}}],
                            'pages': [{'section': 'competition', 'field': 'facts', 'text': excerpt, 'quotes': {ref: excerpt}}]}, scope)}

    def reviewed(_execution, _context, page, candidates, sources, _reviewer, _binding, guard, _verdicts=None, **_kwargs):
        assert page == 'competition' and len(sources) == 1
        guard()
        for candidate in candidates:
            yield candidate, {'status': 'approved'}, False

    def check_sections(_pipeline, execution, _llm, context, affected, *, strict_targets):
        from project_watch.studio.section_analysis import numbered

        assert strict_targets and affected == {'position'}
        sources = analyze_job.frozen_selection(execution, pid, context)
        pack = shared_public_facts.read(execution, numbered(sources), ['position'], 'judgments')
        assert pack['judgment_points'][0]['text'] == excerpt
        return {'published': ['position']}

    monkeypatch.setattr('project_watch.studio.section_drafting._send', model_answer)
    monkeypatch.setattr(page_summaries, 'prefetch_verdicts', lambda *_args: None)
    monkeypatch.setattr(page_summaries, 'candidate_reviews', reviewed)
    from project_watch.studio.http import Http

    def no_transport(*_args, **_kwargs):
        raise AssertionError('This offline regression must use only saved and synthetic evidence')

    pipeline.http_factory = lambda _settings: Http(no_transport)
    if legacy:
        monkeypatch.setattr(analyze_job, 'sections', check_sections)
    else:
        verification, drafts = [], []

        effect = 'Synthetic Cells gained a route to prototype validation.'
        position = {'text': 'Synthetic Cells opened a prototype line.', 'refs': ['S1']}

        def editorial_response(_llm, system, encoded, **_options):
            payload = json.loads(encoded)
            row = {'text': excerpt, 'refs': ['S1']}
            if system.startswith(peer_editorial.NARROW):
                assert narrow
                drafts.append('narrow')
                expected = {'impact': [row]} if narrow_unknown else {'impact': [row], 'position': [row]}
                assert payload['requested'] == list(expected)
                assert payload['passages'] == expected
                return {'impact': {'text': effect, 'refs': ['S1']}, 'position': position}
            assert payload['facts'] == [{'text': excerpt, 'refs': ['S1']}]
            if system.startswith(peer_editorial.INTRO):
                drafts.append('intro')
                if intro_unknown:
                    from project_watch.studio.llm import ModelError

                    raise ModelError('simulated unknown result', code='request_outcome_unknown')
                impact = 'Synthetic Cells gained broad access to industry validation.' if narrow else effect
                return {'impact': {'text': impact, 'refs': ['S1']}, 'development': row}
            assert system.startswith(peer_editorial.SYSTEM)
            drafts.append('draft')
            impact = effect if protocol == 1 else 'Synthetic Cells showed a 400Gbps prototype.'
            return {'competition': {'impact': {'text': impact, 'refs': ['S1']}, 'development': row, 'details': [row]},
                    'position': {'summary': row, 'milestones': [row], 'comparisons': [row]}}

        def review_with_counter(_pipeline, _execution, _llm, guard):
            def support(_prompt, payload):
                verification.append('support')
                if protocol == 4:
                    assert 'bound_evidence' not in payload
                if protocol == 5:
                    assert payload['bound_evidence'] == {key: ['S1'] for key in payload['fields']}
                assert any(k.startswith('position.') for k in payload['fields']) is not (
                    narrow_unknown and len(verification) > 1)
                assert payload['company']['name'] == 'Synthetic Cells'
                assert any(k.startswith('competition.') for k in payload['fields']) is not intro_unknown
                guard()
                blocked = {'competition.sentences.0.summary'}
                if not narrow_unknown:
                    blocked.add('position.summary')
                if narrow and len(verification) > 1:
                    assert set(payload['fields']) == blocked
                    if narrow_unknown:
                        from project_watch.studio.llm import ModelError

                        raise ModelError('simulated unknown review', code='request_outcome_unknown')
                return {'checks': [{'field': field, 'status': (
                                    'insufficient' if narrow and len(verification) == 1 and field in blocked
                                    else 'supported'), 'inference': 'direct',
                                    'reason': 'synthetic source support', 'impact_first': True,
                                    'development_adds_fact': protocol != 'repeat' or field != 'competition.sentences.0.summary',
                                    'evidence': [{'ref': 'S1', 'quote': excerpt}]}
                                   for field in reversed(payload['fields'])]}

            def counter(payload):
                verification.append('counter')
                assert 'position.against.0.text' not in payload['fields']
                assert set(payload['evidence']) == {'S1'}
                return {'issues': [], 'receipts': []}
            support.prepare = counter
            return support

        monkeypatch.setattr('project_watch.studio.llm.LLM.json', editorial_response)
        monkeypatch.setattr(analyze_job, '_reviewer', review_with_counter)
    first = analyze_job.run(pipeline, execution)
    if intro_unknown or narrow_unknown:
        assert first['status'] == 'partial' and first['pages'] == [] and first['published'] == ['position']
        assert not page_summaries.read(store, pid)
        assert verification == ['support', *(['support'] if narrow_unknown else []), 'counter']
        expected_drafts = ['draft', 'intro', *(['narrow'] if narrow_unknown else [])]
        assert drafts == expected_drafts
        assert analyze_job.run(pipeline, execution) == first
        assert drafts == expected_drafts
        return
    assert first['status'] == 'complete'
    assert list(page_summaries.read(store, pid)) == ['competition']
    expected_summary = excerpt if legacy else effect if protocol == 'repeat' else effect + excerpt
    assert page_summaries.read(store, pid)['competition']['text'] == expected_summary
    if not legacy:
        assert drafts == (['draft'] if protocol == 1 else ['draft', 'intro', *(['narrow'] if narrow else [])])
        assert verification == ['support', *(['support'] if narrow else []), 'counter']
        position = section_analysis.project(store, pid, None)['analysis']['position']
        assert position['verdict'] == 'unclear' and position['state'] == 'judged'
        assert peer_editorial.SCOPED_POSITION in position['reason_codes'] and not position['against']
        assert position['summary_refs'][0]['url'] == body['sources'][0]['url']
        from project_watch.studio.section_progress import states
        with closing(store._connect()) as db:
            assert states(db, claim)[0] == {'position': 'published'}
        assert web.get(api + '/insight').json()['section_states'] == {'position': 'published'}
    from project_watch.studio.section_analysis import numbered

    context = material_snapshot.read(store, pid, first['snapshot_id'])
    sources = numbered(analyze_job.frozen_selection(execution, pid, context))
    if not legacy:
        execution.checkpoint(page_summaries.EXECUTION_PROTOCOL, {'dated_claims': True})
    assert not page_summaries.publish(execution, context, 'competition',
        {'status': 'ready', 'sentences': [{'text': '至今没有进一步消息。', 'refs': ['S1']}], 'details': []},
        sources, {'status': 'approved'})
    assert page_summaries.read(store, pid)['competition']['text'] == expected_summary
    assert analyze_job.run(pipeline, execution) == first and len(calls) == 1
    with closing(store._connect()) as db:
        assert agent_analysis.dispatch_allowed(db, claim)
    body.update(expected_version=receipt['version'], idempotency_key='peer-summary-only')
    body['sources'][0]['read_scope'] = 'summary'
    _write(web, pid, grant, body)
    with closing(store._connect()) as db:
        assert agent_analysis.allowed(db, claim)
        assert not agent_analysis.dispatch_allowed(db, claim)
    web.put(api + '/agent-auto', json={'enabled': True, 'analyze_with_model': False})
    with closing(store._connect()) as db:
        assert not agent_analysis.allowed(db, claim)


def test_hybrid_authorization_binds_the_configured_provider(tmp_path):
    app, web, connection, pid, runner = setup(tmp_path)
    pipeline = app.state.studio_pipeline
    first = StudioSettings(model=ModelConfig(base_url='https://first-model.example/v1', model='synthetic-chat',
                                              api_key='fixture-key'))
    pipeline.settings_store.save(first)
    target = web.get('/api/studio/settings').json()['hybrid_model_target']
    assert target['name'] == 'synthetic-chat' and target['host'] == 'first-model.example'
    assert not web.get('/api/studio/settings').json()['hybrid_model_ready']
    assert enable(web, pid, connection, analyze_with_glm=True).status_code == 409
    assert enable(web, pid, connection, analyze_with_model=True).status_code == 409
    assert enable(web, pid, connection, analyze_with_model=True,
                  expected_analysis_binding=target['binding']).json()['analyze_with_model']

    first.model.base_url = 'https://other-model.example/v1'
    pipeline.settings_store.save(first)
    response = enable(web, pid, connection, analyze_with_model=True, expected_analysis_binding=target['binding'])
    assert response.status_code == 409
    view = web.get(f'/api/studio/projects/{pid}/agent-auto').json()
    assert view['analysis_needs_authorization']
    assert not view['analyze_with_glm']
    assert view['analysis_target']['host'] == 'other-model.example'
    assert runner.settings(pid)['analysis_binding'] == target['binding']
    assert not runner.runs(pid)
    response = enable(web, pid, connection, analyze_with_model=True,
                      expected_analysis_binding=view['analysis_target']['binding']).json()
    assert not response['analysis_needs_authorization'] and response['analyze_with_model']


def test_saving_the_schedule_cannot_restore_revoked_model_authorization(tmp_path, monkeypatch):
    from project_watch.studio.agent_runs import AutoSettings

    app, web, connection, pid, runner = setup(tmp_path)
    app.state.studio_pipeline.settings_store.save(
        StudioSettings(model=ModelConfig(base_url='https://model.example/v1', model='synthetic', api_key='fixture'))
    )
    target = web.get('/api/studio/settings').json()['hybrid_model_target']
    assert enable(web, pid, connection, analyze_with_model=True, expected_analysis_binding=target['binding']).status_code == 200
    reached_write = Event()
    release_write = Event()
    save = runner._save_settings

    def hold_schedule(project_id, value):
        if value['cadence_days'] == 8:
            reached_write.set()
            assert release_write.wait(5)
        save(project_id, value)

    monkeypatch.setattr(runner, '_save_settings', hold_schedule)
    with ThreadPoolExecutor(max_workers=2) as pool:
        scheduling = pool.submit(runner.configure, pid, AutoSettings(enabled=True, cadence_days=8))
        try:
            assert reached_write.wait(5)
            lock_available = runner._lock.acquire(blocking=False)
            if lock_available:
                runner._lock.release()
            assert not lock_available
            revoking = pool.submit(runner.configure, pid, AutoSettings(enabled=True, analyze_with_model=False))
        finally:
            release_write.set()
        scheduling.result(timeout=5)
        revoking.result(timeout=5)
    assert not runner.settings(pid)['analysis_binding'] and not runner.runs(pid)


def test_undated_present_is_rejected_but_old_specific_dates_are_kept():
    from project_watch.studio.judgment_review import has_unanchored_time

    assert has_unanchored_time({'summary': '自2024年起至今仍履行合同。'})
    assert has_unanchored_time([{'text': '截至目前公司未发布进展。'}])
    assert not has_unanchored_time({'summary': '2024年8月的公告披露公司签署了合同。', 'refs': ['有“至今”的材料标题']})



def test_new_native_section_does_not_hide_unaffected_agent_judgment(tmp_path):
    from test_studio_application_parity import setup_app

    app, web, pid, grant = setup_app(tmp_path)
    body = payload()
    body['deep']['industry']['summary'] = 'Existing industry reading'
    _write(web, pid, grant, body)
    current = {
        'generated_at': '2099-01-01', 'section_versions': {'position': {'generated_at': '2099-01-01'}},
        'analysis': {'position': {'summary': 'New competitor reading'}, 'industry': {'state': 'absent'}},
    }
    result = agent_results.insight_projection(app.state.studio_store, pid, current)
    assert result['analysis']['position']['summary'] == 'New competitor reading'
    assert result['analysis']['industry']['summary'] == 'Existing industry reading'
    assert result['section_versions']['industry']['status'] == 'current'
