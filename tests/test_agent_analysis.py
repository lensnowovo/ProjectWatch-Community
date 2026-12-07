"""Offline regression for Codex excerpts handed off to the shared model workflow."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event

import pytest
from test_agent_runs import enable, setup
from test_studio_agent_results import payload

from project_watch.studio import (
    agent_analysis,
    agent_foundation,
    agent_results,
    agent_runs,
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


@pytest.mark.parametrize('scenario', [
    'complete', 'missing', 'rejected', 'unknown', 'unknown_scope', 'unpersisted', 'incomplete', 'disabled',
    'first_schedule', 'incremental',
])
@pytest.mark.parametrize('hybrid', [False, True])
def test_first_hybrid_round_checks_persisted_excerpts_before_supplement(tmp_path, monkeypatch, scenario, hybrid):
    app, web, connection, pid, runner = setup(tmp_path, with_foundation=True)
    store = app.state.studio_store
    app.state.studio_pipeline.settings_store.save(StudioSettings(model=ModelConfig(
        base_url='https://analysis.example/v1', model='synthetic-model', api_key='synthetic-offline-key',
    )))
    binding = web.get('/api/studio/settings').json()['hybrid_model_target']['binding']
    path = tmp_path / 'home' / 'agent-connections' / f'{connection}.json'
    grant = json.loads(path.read_text(encoding='utf-8'))
    grant = {**grant['projects'][pid], 'instance_id': grant['instance_id']}
    endpoint = f'/api/studio/projects/{pid}'
    assert enable(web, pid, connection, run_now=scenario not in ('first_schedule', 'incremental'), analyze_with_model=hybrid,
                  expected_analysis_binding=binding if hybrid else None).status_code == 200
    if scenario == 'incremental':
        prior = runner.enqueue(pid, 'manual')
        assert runner._claim()['id'] == prior
        runner._finish(prior, 'done')
    if scenario in ('first_schedule', 'incremental'):
        runner.enqueue(pid, 'schedule')
    calls = []
    directions = list(agent_foundation.DIRECTIONS)

    class SyntheticCodex:
        def __init__(self, argv, env, log):
            self.prompt, self.log = argv[-1], log
            calls.append(self.prompt)
            self.stage = len(calls)
            assert self.stage <= 2
            Path(argv[argv.index('-o') + 1]).write_text(f'阶段 {self.stage}', encoding='utf-8')

        def emit(self, kind, **fields):
            self.log.write((json.dumps({'type': kind, **fields}) + '\n').encode())

        def wait(self, deadline):
            assert deadline > 0
            first = self.stage == 1
            if first:
                assert ('逐项调查以下方向' in self.prompt) == (scenario != 'incremental')
                plan = (directions if scenario in ('complete', 'first_schedule') else
                        ['company'] if scenario == 'rejected' else ['company', 'technology'])
            else:
                plan = {'rejected': directions, 'incomplete': ['competitor']}.get(scenario, directions[2:])
                for direction in directions:
                    assert (f'{direction}（' in self.prompt) == (direction in (
                        directions if scenario == 'rejected' else directions[2:]))
                assert '同一轮的定向补查' in self.prompt
            item = {'id': f'write-{self.stage}', 'type': 'mcp_tool_call', 'tool': 'submit_monitoring_batch'}
            self.emit('item.started', item=item)
            version = web.get(endpoint).json()['project']['config_version']
            body = {'expected_version': version, 'idempotency_key': f'foundation-{self.stage}', 'producer': 'Codex',
                    'sources': [{'id': f'B{n}', 'kind': 'public', 'title': f'{direction} documents',
                                 'url': f'https://company.example/{direction}', 'published_at': '2024-01-01',
                                 'text': f'Synthetic public source for {direction}.',
                                 'read_scope': 'summary' if first and scenario == 'rejected' else 'partial'}
                                for n, direction in enumerate(plan)],
                    'background': [{'direction': direction, 'refs': [f'B{n}']}
                                   for n, direction in enumerate(plan)]}
            if scenario == 'complete':
                extra = {**body['sources'][0], 'id': 'extra', 'text': 'Another distinct excerpt from the same document.'}
                body['sources'].append(extra)
                body['background'][0]['refs'].append('extra')
            receipt = _write(web, pid, grant, body)
            assert receipt['saved'] == (not first or scenario != 'rejected')
            if first and scenario == 'unpersisted':
                receipt = {**receipt, 'operation_id': 'missing-operation'}
            self.emit('item.completed', item={**item, 'status': 'completed', 'result': {'structured_content': receipt}})
            if first and scenario == 'unknown_scope':
                self.emit('item.started', item={**item, 'id': 'scope', 'tool': 'update_monitoring_scope'})
            if first and scenario == 'unknown':
                self.emit('item.started', item={**item, 'id': 'unconfirmed'})
                self.emit('item.completed', item={**item, 'id': 'unconfirmed', 'status': 'completed',
                          'result': {'structured_content': {'saved': False, 'operation_status': 'unknown'}}})
            if first and scenario == 'disabled':
                assert web.put(endpoint + '/agent-auto', json={'enabled': False}).status_code == 200
            self.emit('turn.completed', usage={'input_tokens': 100 * self.stage, 'output_tokens': 10 * self.stage})
            return 0

        def close(self):
            pass

    monkeypatch.setattr(agent_runs, 'locate_codex', lambda: (['synthetic-codex'], 'test-version'))
    monkeypatch.setattr(agent_runs, 'Child', SyntheticCodex)
    run = runner.step()
    last = runner.view(pid)['last']
    assert last['id'] == run['id']
    assert len(calls) == (2 if scenario in ('missing', 'rejected', 'incomplete') else 1)
    assert (last['input_tokens'], last['output_tokens']) == ((300, 30) if len(calls) == 2 else (100, 10))
    if scenario in ('unknown', 'unknown_scope', 'unpersisted'):
        assert last['status'] == 'unknown'
        assert store.claim('round') is None
        return
    assert last['status'] == 'done'
    assert last.get('foundation') == {
        'complete': {'remaining': [], 'supplement': 'not_needed'},
        'first_schedule': {'remaining': [], 'supplement': 'not_needed'},
        'missing': {'remaining': [], 'supplement': 'done'},
        'rejected': {'remaining': [], 'supplement': 'done'},
        'incomplete': {'remaining': directions[3:], 'supplement': 'done'},
        'disabled': {'remaining': directions[2:], 'supplement': 'skipped'},
        'incremental': None,
    }[scenario]
    with closing(store._connect()) as db:
        assert db.execute('SELECT COUNT(*) FROM studio_items WHERE project_id=?', (pid,)).fetchone()[0] == 0
        expected = {'complete': 7, 'incomplete': 3, 'disabled': 2, 'incremental': 2}.get(scenario, 6)
        assert db.execute('SELECT COUNT(*) FROM studio_evidence_heads WHERE project_id=?',
                          (pid,)).fetchone()[0] == expected
    claim = store.claim('round')
    if scenario == 'disabled' or not hybrid:
        if not hybrid:
            assert claim is None
        return
    assert claim
    assert store.claim('round') is None
    plan = JobExecution(store, claim).read_checkpoint(agent_analysis.INPUT)
    if scenario in ('complete', 'first_schedule', 'missing', 'rejected'):
        assert set(plan['pages']) == {'brief', 'overview', 'external', 'technology', 'competition', 'chain', 'industry',
                                      'policy'}
        assert set(plan['sections']) == {'position', 'technology', 'chain', 'industry'}
        assert len(plan['evidence']) == expected


def test_a_later_round_rewrites_pages_from_earlier_admitted_excerpts_too(tmp_path):
    app, web, connection, pid, runner = setup(tmp_path)
    store, pipeline = app.state.studio_store, app.state.studio_pipeline
    settings = StudioSettings(model=ModelConfig(base_url='https://open.bigmodel.cn/api/paas/v4',
                                                model='glm-5.3-flash', api_key='synthetic-offline-key'))
    pipeline.settings_store.save(settings)
    binding = agent_analysis.approved_binding(settings.model)
    grant = web.post(f'/api/studio/projects/{pid}/agent-grants', json={'permission': 'write', 'label': 'Offline'}).json()
    unadmitted = payload(web.get(f'/api/studio/projects/{pid}').json()['project']['config_version'])
    unadmitted['sources'][0].update(text='Written before hybrid analysis was switched on.', read_scope='partial',
                                    url='https://company.example/news/0')
    unadmitted['news'][0].update(key='before-hybrid')
    for field in ('company', 'brief', 'deep'):
        unadmitted.pop(field)
    version = _write(web, pid, grant, unadmitted)['version']
    target = web.get('/api/studio/settings').json()['hybrid_model_target']
    assert enable(web, pid, connection, analyze_with_model=True,
                  expected_analysis_binding=target['binding']).status_code == 200

    claims = []

    def round_(n, category, background=False):
        run_id = runner.enqueue(pid, 'manual')
        assert runner._claim()['id'] == run_id
        body = payload(version)
        body['sources'][0].update(text=f'Synthetic Cells round {n} announcement.', read_scope='partial',
                                  url=f'https://company.example/news/{n}')
        body['news'][0].update(key=f'round-{n}', category=category)
        for field in ('company', 'brief', 'deep'):
            body.pop(field)
        body.update(idempotency_key=f'round-{n}')
        if background:
            body['sources'].append({'id': 'BG', 'kind': 'public', 'title': 'Company profile',
                                    'url': 'https://company.example/about', 'published_at': '2024-01-01',
                                    'text': 'Synthetic Cells was founded in 2020.', 'read_scope': 'partial'})
            body['background'] = [{'direction': 'company', 'refs': ['BG']}]
        receipt = _write(web, pid, grant, body)
        runner._finish(run_id, 'done', receipts=[receipt], review_binding=binding)
        claim = store.claim('round')
        claims.append(claim)
        assert claim['input_version'] == agent_analysis.PREFIX + run_id
        store.finish(claim['id'], lease_token=claim.get('lease_token'))
        return receipt['version'], JobExecution(store, claim).read_checkpoint(agent_analysis.INPUT)

    version, first = round_(1, 'company')
    from project_watch.studio import dispatch
    from project_watch.studio.dispatch import NotSent
    with closing(store._connect()) as db:
        # Public reads of the stable-sources step are admitted before the snapshot; other kinds never are.
        assert agent_analysis.stable_reads_allowed(db, claims[0])
        dispatch.check(db, claims[0], 'open_data', 'k', 'p')
        with pytest.raises(NotSent):
            dispatch.check(db, claims[0], 'search', 'k', 'p')
    with closing(store._connect()) as db, db:  # round 1 published its brief page and position judgment only
        db.execute('PRAGMA foreign_keys=OFF')
        db.executemany('INSERT INTO studio_insight_heads VALUES (?,?,?)',
                       [(pid, 'page-summary:brief', 'synthetic'), (pid, 'snapshot-section:position', 'synthetic')])
    version, second = round_(2, 'chain')
    assert len(first['evidence']) == 1
    # Round 1's excerpt stays in scope; the one written before analysis was switched on was never admitted.
    assert set(first['evidence']) < set(second['evidence']) and len(second['evidence']) == 2
    assert 'brief' in second['pages'] and second['profile'] == 1 and second['questions'] == 1
    assert second['stable_sources'] == 1
    # A competitor-only round keeps the narrow peer scope instead of reading every company excerpt.
    version, peer = round_(3, 'competitor')
    # A later round retries what an earlier one planned but never published.
    assert second['pages'] == ['brief', 'chain', 'external', 'overview'] and second['sections'] == ['chain']
    assert peer['pages'] == ['competition'] and len(peer['evidence']) == 1 and 'profile' not in peer
    assert 'questions' not in peer and 'stable_sources' not in peer
    version, peer_again = round_(4, 'competitor')
    assert set(peer['evidence']) < set(peer_again['evidence']) and len(peer_again['evidence']) == 2
    # An excerpt withdrawn since its round is no longer carried forward.
    [withdrawn] = first['evidence']
    store.evidence.dependencies.withdraw(pid, withdrawn, 'Synthetic withdrawal', actor='test')
    version, later = round_(5, 'company')
    assert withdrawn not in later['evidence'] and len(later['evidence']) == 4
    # Carried history is bounded to the most recent excerpts.
    agent_analysis.EARLIER_LIMIT = 2
    try:
        version, bounded = round_(6, 'company')
    finally:
        agent_analysis.EARLIER_LIMIT = 60
    newest = (set(peer_again['evidence']) - set(peer['evidence'])) | (set(later['evidence']) - set(peer_again['evidence'])
                                                                      - set(second['evidence']))
    assert len(bounded['evidence']) == 3 and newest < set(bounded['evidence'])
    assert not set(second['evidence']) & set(bounded['evidence'])
    # Company background (profile material) is carried beyond the bound.
    version, _ = round_(7, 'company', background=True)
    with closing(store._connect()) as db:
        [kept] = [r[0] for r in db.execute("SELECT id FROM studio_evidence_versions WHERE project_id=? "
                                             "AND source_key LIKE 'agent-background:%'", (pid,))]
    agent_analysis.EARLIER_LIMIT = 0
    try:
        version, eighth = round_(8, 'company')
    finally:
        agent_analysis.EARLIER_LIMIT = 60
    assert kept in eighth['evidence'] and len(eighth['evidence']) == 2


def test_the_company_profile_is_built_from_the_jobs_admitted_excerpts(tmp_path):
    from types import SimpleNamespace

    app, _web, _connection, pid, _runner = setup(tmp_path)
    store, pipeline = app.state.studio_store, app.state.studio_pipeline
    name = store.get_project(pid)['name']
    text = f'{name}成立于2020年，总部位于杭州，主营合成细胞检测产品。'
    with closing(store._connect()) as db, db:
        eid = agent_analysis.register_background(store, db, pid, 'company', {
            'url': 'https://company.example/about', 'title': '公司介绍', 'published_at': '2025-01-01', 'text': text}, '')
        materials = [{'evidence_version_id': eid, 'evidence': material_snapshot._permitted(db, pid, eid)}]
        versions = db.execute('SELECT COUNT(*) FROM studio_evidence_versions').fetchone()[0]
    sent = []

    def answer(system, user, **kwargs):
        sent.append(user)
        return {'facts': [
            {'kind': 'founded', 'label': '成立时间', 'text': '成立于2020年', 'date': '2020',
             'refs': [{'ref': 'P1', 'quote': '成立于2020年'}]},
            {'kind': 'business', 'label': '主营业务', 'text': '主营合成细胞检测产品',
             'refs': [{'ref': 'P1', 'quote': '主营合成细胞检测产品'}]},
            {'kind': 'location', 'label': '总部', 'text': '总部位于杭州', 'refs': [{'ref': 'P1', 'quote': '总部位于杭州'}]},
            {'kind': 'person', 'label': '某人', 'text': '创始人为某人', 'refs': [{'ref': 'P1', 'quote': '创始人为某人'}]}]}

    checkpoints = {}
    execution = SimpleNamespace(job={'project_id': pid}, store=store, read_checkpoint=checkpoints.get,
                                checkpoint=checkpoints.__setitem__)
    llm = SimpleNamespace(ready=True, json=answer)
    outcome = agent_analysis.build_profile(pipeline, execution, llm, {'materials': materials})
    assert outcome == {'status': 'partial', 'facts': 3, 'published': True}  # the unquoted founder is dropped
    profile = store.get_public_profile(pid)
    assert {f['kind'] for f in profile['facts']} == {'founded', 'business', 'location'}
    assert all(r['evidence_version_id'] == eid for f in profile['facts'] for r in f['refs'])
    with closing(store._connect()) as db:
        assert db.execute('SELECT COUNT(*) FROM studio_evidence_versions').fetchone()[0] == versions  # no copies
        assert not db.execute("SELECT 1 FROM studio_jobs WHERE project_id=? AND kind='brief'", (pid,)).fetchone()
    # A resumed job reuses its saved outcome and sends nothing.
    assert agent_analysis.build_profile(pipeline, execution, llm, {'materials': materials}) == outcome
    assert len(sent) == 1
    # A rebuild that only found the founding date keeps the other kinds from the current profile.
    later = SimpleNamespace(job={'project_id': pid}, store=store, read_checkpoint={}.get, checkpoint=lambda *_: None)
    thin = SimpleNamespace(ready=True, json=lambda *_a, **_k: {'facts': [answer('', '')['facts'][0]]})
    merged = agent_analysis.build_profile(pipeline, later, thin, {'materials': materials})
    assert merged['published'] is True and merged['facts'] == 3
    profile = store.get_public_profile(pid)
    assert {f['kind'] for f in profile['facts']} == {'founded', 'business', 'location'}
    assert profile['dependency']['status'] == 'current' and eid in profile['evidence_ids']


def test_a_question_whose_inputs_changed_does_not_fail_the_analysis(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(agent_analysis, 'settle_backfilled_hits', lambda *_args: None)

    def changed(*_args):
        raise ValueError('question input changed before commit')
    routed = []
    watches = [{'id': 'q1', 'status': 'active'}, {'id': 'q2', 'status': 'retired'},
               {'id': 'r1', 'status': 'active', 'scope_kind': 'relation'}]
    questions = SimpleNamespace(assess=changed, monitor=SimpleNamespace(watchpoints=lambda _pid: watches),
                                route_existing_events=lambda pid, ids: routed.append(ids) or 3)
    pipeline = SimpleNamespace(questions=questions,
                               monitoring_plan=SimpleNamespace(explorations=SimpleNamespace(refresh=lambda *_: None)))
    execution = SimpleNamespace(job={'project_id': 'p'}, store=SimpleNamespace(get_project=lambda _pid: {}))
    assert agent_analysis.assess_questions(pipeline, execution, object(), object()) == {
        'skipped': 'question input changed before commit'}
    assert routed == [['q1']]  # Codex news is routed to open questions before they are assessed
    questions.assess = lambda *_args: 2
    assert agent_analysis.assess_questions(pipeline, execution, object(), object()) == {'routed': 3, 'written': 2}



def test_gaps_are_retried_a_bounded_number_of_times_and_never_borrow_peer_pages():
    company = {'pages': ['brief', 'external', 'overview'], 'sections': ['position', 'chain']}
    peer = {'pages': ['competition'], 'sections': ['position'], 'peer_editorial': 5}
    pages, sections = agent_analysis.with_gaps(['brief', 'chain'], ['chain'], [company, peer],
                                               {'page-summary:brief', 'snapshot-section:position'})
    assert pages == ['brief', 'chain', 'external', 'overview'] and sections == ['chain']
    # A peer round's unpublished competition page is left to the peer protocol.
    assert 'competition' not in agent_analysis.with_gaps(['brief'], [], [peer], set())[0]
    # After GAP_ATTEMPTS planned rounds without a publication, the gap is no longer added.
    tried = [{'pages': ['technology'], 'sections': ['technology']}] * agent_analysis.GAP_ATTEMPTS
    assert agent_analysis.with_gaps(['brief'], [], tried, set()) == (['brief'], [])
    # An unknown or removed page name is never targeted.
    assert agent_analysis.with_gaps(['brief'], [], [{'pages': ['retired-page'], 'sections': []}], set())[0] == ['brief']


@pytest.mark.parametrize('legal, short', [
    ('杭州德睿智药科技有限公司', '德睿智药'), ('奇异摩尔（衢州）集成电路股份有限公司', '奇异摩尔'),
    ('北京无界进化科技有限公司', '无界进化'), ('无界进化', '无界进化'), ('科技有限公司', ''), ('', ''),
    ('北京银行股份有限公司', ''), ('深圳机器人科技有限公司', ''), ('苏州工业园区生物医药发展有限公司', ''),
    ('上海医药集团股份有限公司', ''), ('华为技术有限公司', '')])
def test_profile_sources_match_the_trade_name_the_excerpts_use(legal, short):
    assert agent_analysis.trade_name(legal) == short


def test_routing_old_news_to_questions_neither_alerts_nor_reads_as_recent(tmp_path):
    app, _web, _connection, pid, _runner = setup(tmp_path)
    store = app.state.studio_store
    with closing(store._connect()) as db, db:
        db.execute('PRAGMA foreign_keys=OFF')
        db.execute("INSERT INTO studio_watchpoints(id,project_id,text,label,queries,criteria,created_at) "
                   "VALUES ('w1',?,'q','q','[]','','2026-01-01')", (pid,))
        for item, published in (('old', '2026-01-05'), ('new', '2026-12-06')):
            db.execute("INSERT INTO studio_items(id,project_id,key,category,title,url,source,snippet,published_at,"
                       "collected_at) VALUES (?,?,?,'company','t','https://e.example','s','',?,?)",
                       (item, pid, item, published, published))
            db.execute("INSERT INTO studio_watch_hits(watch_id,item_id,created_at) VALUES ('w1',?,?)",
                       (item, '2026-12-07T00:00:01+00:00'))
    agent_analysis.settle_backfilled_hits(store, pid, ['w1'], '2026-12-07T00:00:00+00:00')
    with closing(store._connect()) as db:
        rows = dict((r[0], (r[1], r[2])) for r in db.execute(
            "SELECT item_id,created_at,notified_at FROM studio_watch_hits WHERE watch_id='w1'"))
    assert rows['old'][0] == '2026-01-05' and rows['old'][1]  # dated by the news, already notified
    assert rows['new'] == ('2026-12-07T00:00:01+00:00', None)  # recent news still alerts
