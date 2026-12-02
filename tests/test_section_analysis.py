"""Section publication uses real immutable storage and source withdrawal fences."""
import json
from contextlib import closing

import pytest
import test_collection_ingest as fixtures
from test_collection_ingest import trial

from project_watch.studio import insight, material_snapshot, section_analysis


@pytest.fixture
def host(tmp_path):
    research, unit, ingest = fixtures.host.__wrapped__(tmp_path)
    ingest(unit, [trial()])
    saved = material_snapshot.capture(research.execution)
    context = material_snapshot.read(research.store, research.project_id, saved['id'])
    return research, context, section_analysis.numbered(context)


def part(ref='S1'):
    return dict(verdict='steady', confidence='low', summary='合成材料仍在招募阶段。',
                **{'for': [dict(text='合成材料记录招募状态。', refs=[ref])], 'against': [], 'change_if': []})


def reviewer(system, payload):
    if 'conflicts' in system:
        return dict(consistent=True, reason='synthetic consistent', conflicts=[])
    return dict(checks=[dict(field=field, status='supported', reason='synthetic source match',
                            evidence=[dict(ref='S1', quote='RECRUITING')]) for field in payload['fields']])


def apply(host, raw, review=reviewer):
    research, context, sources = host
    outcomes = section_analysis.evaluate(research.execution, raw, sources, review, lambda: None)
    result = section_analysis.publish(research.pipeline, research.execution, context, raw, sources, outcomes, lambda: None)
    return result, insight.load(research.store, research.project_id)


def active_parts():
    result = {s: part() for s in section_analysis.SECTIONS if s != 'operations'}
    result['technology']['academic'] = result['technology'].pop('for')
    result['industry']['drivers'] = result['industry'].pop('for')
    return result


def test_bad_reference_rejects_only_its_section_and_preserves_sources(host):
    result, view = apply(host, dict(operations=part(), chain=part('N404')))
    assert result['status'] == 'partial' and result['published'] == ['operations']
    assert result['sections']['chain']['status'] == 'rejected'
    assert view['analysis']['operations']['summary'] == part()['summary']
    assert view['analysis']['chain']['verdict'] == 'unclear'
    assert view['counts'] == {'S': 1}
    assert view['analysis']['cited'][0]['label'] == '公开候选材料'
    research, context, _ = host
    assert material_snapshot.read(research.store, research.project_id, context['id']) == context
    assert not research.store.list_events(project_id=research.project_id)


@pytest.mark.parametrize('comparable', [False, True])
def test_competition_position_publishes_only_a_verified_scope(host, comparable):
    from project_watch.studio.analyze_job import REVIEW_PROTOCOL
    research, _, _ = host
    research.execution.checkpoint(REVIEW_PROTOCOL, {'version': 6})
    milestone = dict(text='合成公司的设备完成登记。', refs=['S1'])
    borrowed_rank = dict(text='另一产品在其他市场的份额居首。', refs=['S1'])
    comparison = dict(text='同一试验阶段的两款设备已完成登记。' if comparable
                           else '对手收入高于本公司的原型验证进展。', refs=['S1'])
    raw = {'position': {**part(), 'verdict': 'ahead', 'summary': '公司整体领先。',
                        'for': [borrowed_rank, milestone], 'against': [comparison]}}

    def review(system, payload):
        value = reviewer(system, payload)
        for check in value['checks']:
            check['company_milestone'] = check['field'] == 'position.for.1.text'
            check['like_for_like'] = comparable and check['field'] == 'position.against.0.text'
        return value

    result, view = apply(host, raw, review)
    assert result['published'] == ['position']
    position = view['analysis']['position']
    assert position['summary'] == (comparison if comparable else milestone)['text']
    assert position['verdict'] == 'unclear'
    assert 'peer_evidence_scope' in position['reason_codes']
    assert [item['text'] for item in position['for']] == [milestone['text']]
    assert [item['text'] for item in position['against']] == ([comparison['text']] if comparable else [])


@pytest.mark.parametrize('window', [24, {'months': 24}, {'months': 24, 'basis': '试验仍在招募。'}])
def test_optional_competition_window_never_blocks_product_evidence(host, window):
    from project_watch.studio.analyze_job import REVIEW_PROTOCOL
    research, _, _ = host
    research.execution.checkpoint(REVIEW_PROTOCOL, {'version': 7})
    milestone = dict(text='合成公司的设备完成登记。', refs=['S1'])
    raw = {'position': {**part(), 'for': [milestone], 'competition_window': window}}

    def review(system, payload):
        result = reviewer(system, payload)
        for check in result['checks']:
            check['company_milestone'] = check['field'] == 'position.for.0.text'
        return result

    result, view = apply(host, raw, review)
    assert result['published'] == ['position']
    position = view['analysis']['position']
    assert position['summary'] == milestone['text']
    if isinstance(window, dict) and window.get('basis'):
        assert position['competition_window'] == {'basis': window['basis']}
    else:
        assert 'competition_window' not in position


def test_position_reviewer_requires_the_boolean_in_the_response_field(host):
    from project_watch.studio.analyze_job import REVIEW_PROTOCOL
    research, _, _ = host
    research.execution.checkpoint(REVIEW_PROTOCOL, {'version': 8})
    milestones = [dict(text='合成公司的产品完成登记。', refs=['S1']),
                  dict(text='合成公司的产品获得许可。', refs=['S1']),
                  dict(text='合成公司的产品开始招募。', refs=['S1'])]
    raw = {'position': {**part(), 'for': milestones}}

    def review(system, payload):
        assert section_analysis.POSITION_SCHEMA in system and payload['position_review_schema'] == 2
        result = reviewer(system, payload)
        result['checks'][0]['reason'] = 'company_milestone=true'
        result['checks'][1]['company_milestone'] = True
        result['checks'][2].update(company_milestone=True, inference='direct')
        return result

    result, view = apply(host, raw, review)
    assert result['published'] == ['position']
    assert view['analysis']['position']['summary'] == milestones[2]['text']
    assert any('missing boolean company_milestone' in issue.get('reason', '')
               for issue in result['sections']['position']['issues'])


def test_competitor_news_can_publish_without_a_comparable_company_milestone(host):
    from project_watch.studio.analyze_job import REVIEW_PROTOCOL
    research, _, _ = host
    research.execution.checkpoint(REVIEW_PROTOCOL, {'version': 6})
    research.execution.checkpoint(section_analysis.SUMMARY_POLICY, {'withhold': True})
    signal = dict(peer='Synthetic study', event='同行的试验开始招募。', impact='可关注该试验的设计。', refs=['S1'])
    raw = {'position': {**part(), 'summary': '行业整体领先。', 'for': [],
                        'peers': [signal['peer']], 'competition_signals': [signal]}}
    result, view = apply(host, raw)
    assert result['published'] == ['position']
    assert view['analysis']['position']['summary'] == ''
    assert view['analysis']['position']['competition_signals'][0]['event'] == signal['event']


@pytest.mark.parametrize('retired', [None, [], ['operations']])
def test_completion_uses_the_published_jobs_frozen_section_scope(host, retired):
    from project_watch.studio.analyze_job import SECTION_SCOPE
    research, _, _ = host
    if retired is not None:
        research.execution.checkpoint(SECTION_SCOPE, {'retired': retired})
    _, view = apply(host, active_parts())
    assert view['status'] == ('current' if retired else 'partial')
    if not retired:
        _, complete = apply(host, {'operations': part()})
        assert complete['status'] == 'current'


def test_retired_stale_result_is_preserved_without_blocking_active_sections(host):
    from project_watch.studio.analyze_job import SECTION_SCOPE
    from project_watch.studio.execution import JobExecution
    research, _, _ = host
    _, old = apply(host, {'operations': part()})
    research.store.finish(research.execution.job['id'], lease_token=research.execution.job['lease_token'])
    research.store.enqueue(research.project_id, 'analyze', input_version='collect:new-scope')
    research.execution = JobExecution(research.store, research.store.claim())
    saved = material_snapshot.capture(research.execution)
    context = material_snapshot.read(research.store, research.project_id, saved['id'])
    host = research, context, section_analysis.numbered(context)
    research.execution.checkpoint(SECTION_SCOPE, {'retired': ['operations']})
    _, view = apply(host, active_parts())
    assert view['status'] == 'current'
    assert view['analysis']['operations'] == old['analysis']['operations']
    assert view['section_versions']['operations'] == old['section_versions']['operations']
    with research.store._connect() as db:
        db.execute("UPDATE studio_analysis_dependencies SET status='stale',record=json_set(record,'$.status','stale') WHERE project_id=? AND artifact_key=?",
                   (research.project_id, section_analysis.PREFIX + 'operations'))
    assert insight.load(research.store, research.project_id)['status'] == 'current'
    with research.store._connect() as db:
        db.execute("UPDATE studio_analysis_dependencies SET status='stale',record=json_set(record,'$.status','stale') WHERE project_id=? AND artifact_key=?",
                   (research.project_id, section_analysis.PREFIX + 'chain'))
    assert insight.load(research.store, research.project_id)['status'] == 'partial'


def test_unreferenced_counterevidence_blocks_an_otherwise_supported_summary(host):
    called = []
    def prepared(payload):
        called.append(payload)
        return {'issues': [{'field': 'operations.summary', 'code': 'evidence_contradicted',
                            'reason': 'synthetic unreferenced counterevidence'}], 'receipts': ['counter-receipt']}
    def scoped(system, payload):
        return reviewer(system, payload)
    scoped.prepare = prepared
    result, _ = apply(host, {'operations': part()}, scoped)
    assert len(called) == 1
    assert result['sections']['operations']['status'] == 'rejected'
    assert 'counter-receipt' in result['sections']['operations']['review_receipts']


def test_missing_new_section_retains_previous_version_and_date(host):
    _, first = apply(host, dict(operations=part()))
    result, second = apply(host, dict(chain=part()))
    assert result['sections']['operations']['status'] == 'missing'
    assert second['analysis']['operations'] == first['analysis']['operations']
    assert second['section_versions']['operations'] == first['section_versions']['operations']
    assert second['analysis']['chain']['summary']
    past = insight.history(host[0].store, host[0].project_id)
    assert past and past[0]['section_versions']['operations']['version_id'] == first['section_versions']['operations']['version_id']


def test_cross_section_conflict_blocks_only_affected_sections(host):
    def conflict(system, payload):
        if 'conflicts' in system:
            return dict(consistent=False, reason='synthetic conflict', conflicts=[dict(
                fields=['operations.summary', 'chain.summary'], reason='contradictory scope')])
        return reviewer(system, payload)
    result, view = apply(host, dict(operations=part(), chain=part()), conflict)
    assert result['published'] == [] and view is None
    assert all(result['sections'][name]['status'] == 'rejected' for name in ('operations', 'chain'))


def test_withdrawal_hides_section_but_keeps_version_history(host):
    _, view = apply(host, dict(operations=part()))
    research, context, _ = host
    version = view['section_versions']['operations']['version_id']
    research.store.evidence.dependencies.withdraw(research.project_id,
        context['materials'][0]['evidence_version_id'], 'Synthetic withdrawal', actor='test')
    after = insight.load(research.store, research.project_id)
    assert after['section_versions']['operations']['status'] == 'withdrawn'
    assert not after['analysis']['operations']['summary']
    with closing(research.store._connect()) as db:
        assert db.execute('SELECT 1 FROM studio_insight_versions WHERE id=?', (version,)).fetchone()


def test_invalid_review_quote_cannot_publish(host):
    def invalid(system, payload):
        response = reviewer(system, payload)
        response['checks'][0]['evidence'][0]['quote'] = 'Invented unrelated quote'
        return response
    result, view = apply(host, dict(operations=part()), invalid)
    assert result['published'] == [] and view is None


def test_settled_malformed_review_does_not_erase_independent_section(host):
    from project_watch.studio.llm import ModelError
    def malformed(system, payload):
        if any(field.startswith('operations.') for field in payload['fields']):
            raise ModelError('synthetic malformed review', code='model_output_invalid_shape')
        return reviewer(system, payload)
    result, view = apply(host, dict(operations=part(), chain=part()), malformed)
    assert result['published'] == ['chain']
    assert result['sections']['operations']['status'] == 'rejected'
    assert view['analysis']['chain']['summary']


def test_new_section_conflict_with_retained_baseline_preserves_old_version(host):
    _, old = apply(host, dict(operations=part()))
    research, context, sources = host
    version = old['section_versions']['operations']['version_id']
    baseline = {**context, 'baseline_analysis': {'snapshot-section:operations': version}}
    retained = section_analysis.retained_sections(research.store, research.project_id, baseline)
    def conflict(system, payload):
        if payload.get('phase') == 'consistency':
            assert 'operations.summary' in payload['fields']
            return dict(consistent=False, reason='synthetic mixed-version conflict', conflicts=[dict(
                fields=['operations.summary', 'chain.summary'], reason='incompatible statements')])
        return reviewer(system, payload)
    raw = dict(chain=part())
    outcomes = section_analysis.evaluate(research.execution, raw, sources, conflict, lambda: None, retained)
    result = section_analysis.publish(research.pipeline, research.execution, context, raw, sources, outcomes, lambda: None,
                                      targets=['chain'])
    assert result['status'] == 'partial' and not result['published']
    after = insight.load(research.store, research.project_id)
    assert after['section_versions']['operations']['version_id'] == version
    assert after['analysis']['operations'] == old['analysis']['operations']


def two_points():
    return dict(verdict='steady', confidence='medium', summary='合成材料仍在招募阶段。',
                **{'for': [dict(text='合成材料记录招募状态。', refs=['S1']),
                           dict(text='合成材料显示已完成全部入组。', refs=['S1'])], 'against': [], 'change_if': []})


def judging(unsupported=(), labels_seen=None, malformed_once=None):
    """Synthetic reviewer: listed paths are insufficient, every other field supported."""
    calls = []

    def review(system, payload):
        calls.append(sorted(payload['fields']))
        if 'conflicts' in system:
            return dict(consistent=True, reason='synthetic consistent', conflicts=[])
        if labels_seen is not None:
            labels_seen.update(p for p in payload['fields'] if p.split('.')[-1] in section_analysis.LABELS)
        if malformed_once is not None and not malformed_once:
            malformed_once.append(True)
            return dict(checks=[])  # misses every field: malformed
        return dict(checks=[dict(field=f, status='insufficient' if f in unsupported else 'supported',
                                 reason='synthetic', evidence=[dict(ref='S1', quote='RECRUITING')])
                            for f in payload['fields']])
    review.calls = calls
    return review


def test_an_unsupported_point_is_dropped_and_the_rest_published(host):
    result, view = apply(host, dict(operations=two_points()), judging({'operations.for.1.text'}))
    outcome = result['sections']['operations']
    assert result['published'] == ['operations'] and outcome['dropped'] == ['合成材料显示已完成全部入组。']
    texts = [p['text'] for p in view['analysis']['operations']['for']]
    assert texts == ['合成材料记录招募状态。'] and view['analysis']['operations']['confidence'] == 'low'


def test_an_unsupported_summary_still_rejects_the_section(host):
    result, _ = apply(host, dict(operations=two_points()), judging({'operations.summary'}))
    assert result['published'] == [] and result['sections']['operations']['status'] == 'rejected'


def test_labels_are_not_sent_for_quote_checking(host):
    seen = set()
    result, _ = apply(host, dict(operations=two_points()), judging(labels_seen=seen))
    assert result['published'] == ['operations'] and seen == set()


def test_a_malformed_review_is_reviewed_again_in_halves(host):
    review = judging(malformed_once=[])
    result, _ = apply(host, dict(operations=two_points()), review)
    assert result['published'] == ['operations']
    field_calls = [c for c in review.calls if c and not any('conflict' in x for x in c)]
    assert len(field_calls[0]) > 1 and sorted(field_calls[1] + field_calls[2]) == field_calls[0]


def test_supporting_and_opposing_points_are_not_a_conflict():
    conflict = dict(fields=['position.for.0.text', 'position.against.1.text'], code='evidence_cross_section_conflict')
    assert section_analysis._inherent(conflict)
    assert not section_analysis._inherent(dict(fields=['position.summary', 'operations.summary']))


def test_reviewer_quotes_are_compared_by_content():
    from project_watch.studio import judgment_review as review

    assert review.quoted_in('ＲＥＣＲＵＩＴＩＮＧ  status', 'Overall status: RECRUITING; status updated')
    assert review.quoted_in('Phase 3……met its primary endpoint', 'Phase 3 trial (n=800) met its primary endpoint.')
    assert not review.quoted_in('met its primary endpoint……Phase 3', 'Phase 3 trial (n=800) met its primary endpoint.')
    assert not review.quoted_in('failed its primary endpoint', 'Phase 3 trial met its primary endpoint.')
    aliases = review.ReviewFieldAliases({'fields': {'a.summary': 'x'},
                                         'evidence': {'S1': {'context': 'exact span', 'title': ''}}})
    decoded = aliases.decode({'checks': [{'field': 'F1', 'status': 'supported', 'reason': 'r',
                                          'evidence': [{'ref': 'S1', 'quote_id': 'Q1', 'quote': 'paraphrased echo'}]}]})
    assert decoded['checks'][0]['evidence'][0]['quote'] == 'exact span'


def test_a_whole_quote_containing_an_ellipsis_is_verbatim():
    from project_watch.studio import judgment_review as review

    source = 'Capacity reached 100GWh… with more lines planned in 2027.'
    assert review.quoted_in('100GWh… with', source)
    assert review.quoted_in('reached 100GWh...', 'Capacity reached 100GWh... in total.')


def test_an_unfound_citation_makes_only_that_field_unsupported():
    from project_watch.studio import judgment_review as review

    payload = {'fields': {'a.summary': 'x', 'a.for.0.text': 'y'},
               'evidence': {'S1': {'context': 'Enrollment is RECRUITING.', 'title': ''}}}
    checks = [dict(field='a.summary', status='supported', reason='r', evidence=[dict(ref='S1', quote='RECRUITING')]),
              dict(field='a.for.0.text', status='supported', reason='r',
                   evidence=[dict(ref='S1', quote='Enrollment completed')])]
    issues = review.validate_review({'checks': checks}, payload)
    assert [(i['field'], i['code']) for i in issues] == [('a.for.0.text', 'evidence_insufficient')]
    checks[1]['status'] = 'insufficient'  # a bad citation on a non-support verdict adds nothing
    assert [i['code'] for i in review.validate_review({'checks': checks}, payload)] == ['evidence_insufficient']


def test_quote_ids_take_their_span_source_and_unknown_ids_are_unverified():
    from project_watch.studio import judgment_review as review

    payload = {'fields': {'a.summary': 'x', 'a.for.0.text': 'y'},
               'evidence': {'S1': {'context': 'first span', 'title': ''}, 'S2': {'context': 'second span', 'title': ''}}}
    aliases = review.ReviewFieldAliases(payload)
    decoded = aliases.decode({'checks': [
        {'field': 'F1', 'status': 'supported', 'reason': 'r', 'evidence': [{'ref': 'S2', 'quote_id': 'Q1'}]},
        {'field': 'F2', 'status': 'supported', 'reason': 'r', 'evidence': [{'ref': 'S1', 'quote_id': 'Q99'}]}]})
    assert decoded['checks'][0]['evidence'] == [{'ref': 'S1', 'quote': 'first span'}]
    issues = review.validate_review(decoded, payload)
    assert [(i['field'], i['code']) for i in issues] == [('a.for.0.text', 'evidence_insufficient')]


def test_an_invented_citation_drops_only_its_point(host):
    def invented(system, payload):
        response = judging()(system, payload)
        for check in response.get('checks', []):
            if check['field'] == 'operations.for.1.text':
                check['evidence'] = [dict(ref='S1', quote='Invented unrelated quote')]
        return response
    result, _ = apply(host, dict(operations=two_points()), invented)
    assert result['published'] == ['operations'] and result['sections']['operations']['dropped'] == ['合成材料显示已完成全部入组。']


def test_a_point_omitted_by_the_normalizer_is_recorded_and_the_section_published(host):
    raw = dict(operations=two_points())
    raw['operations']['for'][1]['text'] = '合成材料显示公司获批进度全球领先。'
    result, view = apply(host, raw)
    assert result['published'] == ['operations']
    assert result['sections']['operations']['dropped'] == ['合成材料显示公司获批进度全球领先。']
    assert [p['text'] for p in view['analysis']['operations']['for']] == ['合成材料记录招募状态。']


def test_the_chain_outline_is_published_without_quote_checking(host):
    raw = dict(chain=dict(two_points(), outline={'upstream': [{'stage': '抗体与连接子原料', 'players': ['合成供应商']}],
                                                 'downstream': [{'stage': '医院与患者', 'players': []}]}))
    review = judging()
    result, view = apply(host, raw, review)
    assert result['published'] == ['chain']
    assert not any('outline' in field for call in review.calls for field in call)
    assert view['analysis']['chain']['outline']['upstream'] == [{'stage': '抗体与连接子原料', 'players': ['合成供应商']}]
    assert view['analysis']['chain']['outline']['downstream'][0]['stage'] == '医院与患者'


def test_a_wrong_industry_point_drops_only_that_point(host):
    raw = dict(industry=dict(verdict='growing', confidence='medium', summary='合成材料仍在招募阶段。',
                             drivers=[dict(text='合成材料记录招募状态。', refs=['S1'])],
                             headwinds=[dict(text='合成材料显示五款产品均已纳入医保。', refs=['S1'])]))
    def contradicted(system, payload):
        response = judging()(system, payload)
        for check in response.get('checks', []):
            if check['field'] == 'industry.headwinds.0.text':
                check['status'] = 'contradicted'
        return response
    result, view = apply(host, raw, contradicted)
    assert result['published'] == ['industry']
    assert result['sections']['industry']['dropped'] == ['合成材料显示五款产品均已纳入医保。']
    assert not view['analysis']['industry']['headwinds']


def test_a_summary_that_fails_review_is_rewritten_once_and_reviewed_again(host):
    from types import SimpleNamespace

    from project_watch.studio import analyze_job

    research, context, sources = host
    raw = dict(operations=two_points())
    raw['operations']['summary'] = '合成材料显示公司全面领先。'
    def review(system, payload):
        unsupported = {'operations.summary'} if '全面领先' in json_text(payload) else set()
        return judging(unsupported)(system, payload)
    rewrites = []
    llm = SimpleNamespace(ready=True, json=lambda system, user: rewrites.append(user) or {'summary': '合成材料仍在招募阶段。'})
    outcomes = section_analysis.evaluate(research.execution, raw, sources, review, lambda: None)
    assert outcomes['operations']['status'] == 'rejected'
    outcomes = analyze_job.repair_summaries(research.pipeline.insight_generator, research.execution, llm, raw, sources,
                                            outcomes, review, lambda: None, None)
    assert len(rewrites) == 1 and '全面领先' in rewrites[0]
    assert outcomes['operations']['status'] == 'approved'
    assert outcomes['operations']['repaired_summary']['status'] == 'approved'
    assert raw['operations']['summary'] == '合成材料仍在招募阶段。'
    result = section_analysis.publish(research.pipeline, research.execution, context, raw, sources, outcomes, lambda: None)
    assert result['published'] == ['operations']


def json_text(payload):
    import json
    return json.dumps(payload, ensure_ascii=False)


def test_repair_uses_only_reviewed_points_and_keeps_the_rejection_receipt(host):
    import json
    from types import SimpleNamespace

    from project_watch.studio import analyze_job

    research, context, sources = host
    research.execution.checkpoint(analyze_job.REVIEW_PROTOCOL, {'version': 2})
    raw = {'operations': two_points()}
    raw['operations']['summary'] = '合成材料显示公司全面领先。'
    bad = raw['operations']['for'][1]['text']
    def review(system, payload):
        unsupported = {'operations.summary', 'operations.for.1.text'} if '全面领先' in json_text(payload) else set()
        return judging(unsupported)(system, payload)
    outcomes = section_analysis.evaluate(research.execution, raw, sources, review, lambda: None)
    requests = []
    def rewrite(system, user):
        requests.append(json.loads(user))
        return {'summary': '合成材料仍在招募阶段。'}
    result = analyze_job.repair_summaries(research.pipeline.insight_generator, research.execution,
        SimpleNamespace(ready=True, json=rewrite), raw, sources, outcomes, review, lambda: None, None)
    assert [v['text'] for v in requests[0]['kept_points']['for']] == ['合成材料记录招募状态。']
    assert result['operations']['status'] == 'approved'
    assert bad in result['operations']['dropped']
    assert [v['text'] for v in raw['operations']['for']] == ['合成材料记录招募状态。']
    assert section_analysis.publish(research.pipeline, research.execution, context, raw, sources, result,
                                    lambda: None)['published'] == ['operations']


def test_repair_does_not_invent_a_summary_when_no_reviewed_points_remain(host):
    from types import SimpleNamespace

    from project_watch.studio import analyze_job
    research, _, sources = host
    research.execution.checkpoint(analyze_job.REVIEW_PROTOCOL, {'version': 2})
    raw = {'operations': part()}
    review = judging({'operations.summary', 'operations.for.0.text'})
    outcomes = section_analysis.evaluate(research.execution, raw, sources, review, lambda: None)
    llm = SimpleNamespace(ready=True, json=lambda *args: pytest.fail('no verified basis for rewrite'))
    result = analyze_job.repair_summaries(research.pipeline.insight_generator, research.execution, llm,
                                         raw, sources, outcomes, review, lambda: None, None)
    assert result['operations']['status'] == 'rejected'


def test_guard_placeholder_is_repaired_and_not_counted_as_completed(host):
    from types import SimpleNamespace

    from project_watch.studio import analyze_job
    research, context, sources = host
    research.execution.checkpoint(analyze_job.REVIEW_PROTOCOL, {'version': 2})
    raw = {'operations': dict(part(), verdict='pressured', summary='经营状况持续改善。')}
    generator = research.pipeline.insight_generator
    assert analyze_job._normalization_problem(generator, 'operations', raw['operations'], sources) is None  # legacy
    assert analyze_job._normalization_problem(generator, 'operations', raw['operations'], sources, modern=True)
    outcomes = section_analysis.evaluate(research.execution, raw, sources, judging(), lambda: None)
    result = section_analysis.publish(research.pipeline, research.execution, context, raw, sources, outcomes, lambda: None)
    assert result['published'] == []
    outcomes = section_analysis.evaluate(research.execution, raw, sources, judging(), lambda: None)
    llm = SimpleNamespace(ready=True, json=lambda *args: {'summary': '合成材料仍在招募阶段。'})
    outcomes = analyze_job.repair_summaries(generator, research.execution, llm, raw, sources, outcomes,
                                          judging(), lambda: None, None)
    assert outcomes['operations']['repaired_summary']['status'] == 'approved'


@pytest.mark.parametrize('previous_version', [None, 1, 2, 3, 4, 5])
def test_new_attempt_inherits_collection_review_protocol(host, previous_version):
    from types import SimpleNamespace

    from project_watch.studio import analyze_job
    research, _, _ = host
    prior = research.store.enqueue(research.project_id, 'analyze', input_version='collect:synthetic-batch')
    with closing(research.store._connect()) as db, db:
        if previous_version is not None:
            db.execute('INSERT INTO studio_job_checkpoints VALUES (?,?,?)',
                       (prior['id'], analyze_job.REVIEW_PROTOCOL, json_text({'version': previous_version})))
    saved = {}
    execution = SimpleNamespace(store=research.store, job={'id': 'synthetic-next', 'project_id': research.project_id},
        read_checkpoint=saved.get, checkpoint=lambda k, v: saved.update({k: v}))
    analyze_job.freeze_review_protocol(execution, 'synthetic-batch', fresh=True)
    assert saved[analyze_job.REVIEW_PROTOCOL]['version'] == (previous_version or 1)
    analyze_job.freeze_review_protocol(execution, None, fresh=True)
    assert saved[analyze_job.REVIEW_PROTOCOL]['version'] == (previous_version or 1)


def test_only_fresh_analysis_opts_into_new_review(host):
    from project_watch.studio import analyze_job
    research, _, _ = host
    analyze_job.freeze_review_protocol(research.execution, None, fresh=True)
    assert analyze_job._review_version(research.execution) == 8
    protocol = research.execution.read_checkpoint(analyze_job.REVIEW_PROTOCOL)
    assert protocol['position_company']['name'] == research.store.get_project(research.project_id)['name']


def test_normalization_repair_does_not_drop_a_shifted_valid_point_twice(host):
    import json
    from types import SimpleNamespace

    from project_watch.studio import analyze_job
    research, _, sources = host
    research.execution.checkpoint(analyze_job.REVIEW_PROTOCOL, {'version': 2})
    raw = {'operations': dict(two_points(), verdict='pressured', summary='经营状况持续改善。')}
    raw['operations']['for'].reverse()  # bad item 0; good item becomes 0 after trimming
    outcomes = section_analysis.evaluate(research.execution, raw, sources, judging({'operations.for.0.text'}), lambda: None)
    assert len(raw['operations']['for']) == 1
    requests = []
    def rewrite(system, user):
        requests.append(json.loads(user))
        return {'summary': '合成材料仍在招募阶段。'}
    result = analyze_job.repair_summaries(research.pipeline.insight_generator, research.execution,
        SimpleNamespace(ready=True, json=rewrite), raw, sources, outcomes, judging(), lambda: None, None)
    assert len(requests) == 1
    assert requests[0]['kept_points']['for'] == raw['operations']['for']
    assert raw['operations']['for'][0]['text'] == '合成材料记录招募状态。'
    assert result['operations']['status'] == 'approved'


def test_a_summary_a_guard_would_blank_is_rewritten_before_publication(host):
    from types import SimpleNamespace

    from project_watch.studio import analyze_job

    research, context, sources = host
    raw = dict(operations=two_points())
    raw['operations']['summary'] = '合成材料仍在招募阶段，收入为零。'
    reasons = []
    def rewrite(system, user):
        reasons.append(user)
        return {'summary': '合成材料仍在招募阶段。'}
    llm = SimpleNamespace(ready=True, json=rewrite)
    outcomes = section_analysis.evaluate(research.execution, raw, sources, judging(), lambda: None)
    outcomes = analyze_job.repair_summaries(research.pipeline.insight_generator, research.execution, llm, raw, sources,
                                            outcomes, judging(), lambda: None, None)
    assert len(reasons) == 1 and '收入为零' in reasons[0]
    result = section_analysis.publish(research.pipeline, research.execution, context, raw, sources, outcomes, lambda: None)
    assert result['published'] == ['operations']


def test_a_quote_that_only_partly_carries_the_claim_is_not_support():
    from project_watch.studio import judgment_review as review

    payload = {'fields': {'a.summary': 'x', 'a.for.0.text': 'y', 'a.for.1.text': 'z'},
               'evidence': {'S1': {'context': 'Enrollment is RECRUITING.', 'title': ''}}}
    def check(field, inference=None):
        row = dict(field=field, status='supported', reason='r', evidence=[dict(ref='S1', quote='RECRUITING')])
        return {**row, 'inference': inference} if inference else row
    issues = review.validate_review({'checks': [check('a.summary', 'partial'), check('a.for.0.text', 'partial'),
                                                check('a.for.1.text')]}, payload)  # a summary is a synthesis
    assert [(i['field'], i['code']) for i in issues] == [('a.for.0.text', 'evidence_insufficient')]
    assert 'partial' in issues[0]['reason']


def test_an_unsupported_gap_note_drops_only_that_note(host):
    raw = dict(chain=dict(two_points(), gaps=['合成材料未披露供应商名单。', '合成材料显示全年数据已完整披露。']))
    result, _ = apply(host, raw, judging({'chain.gaps.1'}))
    assert result['published'] == ['chain'] and result['sections']['chain']['dropped'] == ['合成材料显示全年数据已完整披露。']


def test_published_text_has_no_inline_source_codes_and_gaps_come_from_sections(host):
    raw = dict(operations=dict(two_points(), summary='合成材料仍在招募阶段（S1、S9）。',
                               gaps=['合成材料未披露入组人数（S1）。']))
    raw['operations']['for'][0]['text'] = '合成材料记录招募状态（S1）。'
    research, _, _ = host
    baseline = {'analysis': {'gaps': ['旧版整份分析的缺口，属于另一份材料快照']}}
    result, _ = apply(host, raw)
    assert result['published'] == ['operations']
    view = section_analysis.project(research.store, research.project_id, baseline)
    part = view['analysis']['operations']
    assert part['summary'] == '合成材料仍在招募阶段。' and part['for'][0]['text'] == '合成材料记录招募状态。'
    assert view['analysis']['gaps'] == ['合成材料未披露入组人数。']  # the older record's gaps are not carried over

def test_unknown_section_keeps_independent_judgment(host):
    from project_watch.studio.llm import ModelError
    from project_watch.studio.section_progress import outcome_state
    def interrupted(system, payload):
        if any(path.startswith('operations.') for path in payload.get('fields', {})):
            raise ModelError('timeout', code='request_outcome_unknown')
        return reviewer(system, payload)
    result, view = apply(host, dict(operations=part(), chain=part()), interrupted)
    assert result['published'] == ['chain'] and view['analysis']['chain']['summary']
    assert outcome_state(result['sections']['operations']) == 'unknown'
    assert outcome_state(result['sections']['technology']) == 'missing_draft'
    assert outcome_state({'status':'rejected','blocking':[{'code':'evidence_insufficient'}]}) == 'insufficient'
    assert outcome_state({'status':'rejected','blocking':[{'code':'invalid_review'}]}) == 'review_blocked'


def _two_field_review():
    from project_watch.studio import judgment_review as review

    payload = {'fields': {'a.summary': 'x', 'a.for.0.text': 'y'},
               'evidence': {'S1': {'context': 'first span', 'title': ''}}}
    return review, payload, review.ReviewFieldAliases(payload)


def test_a_partial_status_is_read_as_not_supported():
    """Live reviewers sometimes put the inference label in status; that field is not supported."""
    review, payload, aliases = _two_field_review()
    decoded = aliases.decode({'checks': [
        {'field': 'F1', 'status': 'supported', 'reason': 'r', 'evidence': [{'ref': 'S1', 'quote_id': 'Q1'}]},
        {'field': 'F2', 'status': 'partial', 'inference': 'partial', 'reason': 'half', 'evidence': []}]})
    issues = review.validate_review(decoded, payload)
    assert [(i['field'], i['code']) for i in issues] == [('a.for.0.text', 'evidence_insufficient')]
    # A reply saved before decoding mapped it is read the same way.
    saved = {'checks': [{'field': 'a.summary', 'status': 'partial', 'reason': 'half', 'evidence': []},
                        {'field': 'a.for.0.text', 'status': 'not_factual', 'reason': 'r', 'evidence': []}]}
    assert [i['code'] for i in review.validate_review(saved, payload)] == ['evidence_insufficient']
    assert saved['checks'][0]['status'] == 'insufficient'


def test_a_flattened_check_leaves_only_its_field_unverified():
    review, payload, aliases = _two_field_review()
    decoded = aliases.decode({'checks': [
        {'field': 'F1', 'status': 'supported', 'reason': 'r', 'evidence': [{'ref': 'S1', 'quote_id': 'Q1'}]},
        'field F2', 'status', 'supported', 'reason', 'looks fine', 'evidence', []]})
    issues = review.validate_review(decoded, payload)
    assert [(i['field'], i['code']) for i in issues] == [('a.for.0.text', 'evidence_insufficient')]
    assert {c['field']: c['status'] for c in decoded['checks']} == {'a.summary': 'supported',
                                                                     'a.for.0.text': 'insufficient'}


def test_counterevidence_replies_stay_strict():
    """A garbled counterevidence row could hide a contradiction: the reply is still rejected."""
    import pytest

    review, payload, _ = _two_field_review()
    aliases = review.ReviewFieldAliases({**payload, 'phase': 'counterevidence'})
    with pytest.raises(ValueError, match='review_check_invalid'):
        aliases.decode({'checks': ['field F1', 'status', 'contradicted']})


def test_outcome_records_only_sources_that_verified_scalar_fields(host):
    from project_watch.studio import analyze_job
    research, _, sources = host
    research.execution.checkpoint(analyze_job.REVIEW_PROTOCOL, {'version': 5})
    sources['S2'] = {**sources['S1'], 'context': 'Synthetic item', 'title': 'Synthetic item'}
    sources['S3'] = {**sources['S1'], 'context': 'Synthetic other', 'title': 'Synthetic other'}
    def review(system, payload):
        if 'conflicts' in system:
            return dict(consistent=True, reason='synthetic consistent', conflicts=[])
        def row(f):
            if f.endswith('.summary'):  # a scalar field verified by S1
                return dict(field=f, status='supported', reason='synthetic', evidence=[dict(ref='S1', quote='RECRUITING')])
            if f.endswith('.verdict') or f.endswith('.confidence'):  # supported, but the quote is not in S3
                return dict(field=f, status='supported', reason='synthetic', evidence=[dict(ref='S3', quote='absent text')])
            return dict(field=f, status='supported', reason='synthetic', evidence=[dict(ref='S2', quote='Synthetic item')])
        return dict(checks=[row(f) for f in payload['fields']])
    raw = {'operations': two_points()}
    outcomes = section_analysis.evaluate(research.execution, raw, sources, review, lambda: None)
    assert outcomes['operations']['supporting_refs'] == ['S1']  # not the item source, not the unquoted one


def test_older_protocols_keep_their_original_outcome_shape(host):
    research, _, sources = host
    outcomes = section_analysis.evaluate(research.execution, {'operations': two_points()}, sources, judging(), lambda: None)
    assert 'supporting_refs' not in outcomes['operations']


def test_a_conflict_naming_one_point_twice_drops_only_that_point(host):
    research, _, sources = host
    def review(system, payload):
        if 'conflicts' in system:
            return dict(consistent=False, reason='synthetic', conflicts=[
                dict(fields=['operations.for.1.text', 'operations.for.1.text'], reason='synthetic contradiction')])
        return dict(checks=[dict(field=f, status='supported', reason='synthetic', evidence=[dict(ref='S1', quote='RECRUITING')])
                            for f in payload['fields']])
    part = two_points()
    # More points than one review batch holds: the section-wide consistency check runs.
    part['for'] = [dict(text=f'合成材料记录第{i}项招募状态。', refs=['S1']) for i in range(section_analysis.review.MAX_FIELDS + 2)]
    raw = {'operations': part}
    outcomes = section_analysis.evaluate(research.execution, raw, sources, review, lambda: None)
    assert outcomes['operations']['status'] == 'approved'
    assert [p['text'] for p in raw['operations']['for']] == [p['text'] for i, p in enumerate(part['for']) if i != 1]
    assert not any(i.get('code') == 'invalid_review' for i in outcomes['operations']['issues'])


def test_a_stored_article_citation_shows_its_items_title_and_link(host):
    """Live M2: stored article bodies carry no metadata, so citations showed only 'item:<id>'."""
    research, _context, sources = host
    with closing(research.store._connect()) as db, db:
        item = db.execute('SELECT id,title,url FROM studio_items WHERE project_id=? LIMIT 1',
                          (research.project_id,)).fetchone()
    assert item and item[1] and item[2]
    sources['S1'].update(title='item:' + item[0], url='', source='', date='')
    _, view = apply(host, dict(operations=part()))
    cited = view['analysis']['cited'][0]
    assert (cited['text'], cited['url']) == (item[1], item[2])
    assert view['analysis']['operations']['for'][0]['refs'][0]['url'] == item[2]
    with closing(research.store._connect()) as db:
        stored = [json.loads(r[0]) for r in db.execute(
            "SELECT record FROM studio_insight_versions WHERE project_id=? AND artifact_key LIKE 'snapshot-section:%'",
            (research.project_id,))]
    assert stored and all(r['numbered']['S1']['title'] == 'item:' + item[0] for r in stored)  # display only


def test_an_unknown_item_citation_keeps_its_key(host):
    _, _, sources = host
    sources['S1'].update(title='item:missing', url='', source='', date='')
    _, view = apply(host, dict(operations=part()))
    assert view['analysis']['cited'][0]['text'] == 'item:missing'


def test_material_dismissed_during_the_run_withholds_only_the_sections_citing_it(host):
    """A live analysis failed at publication because one snapshot item was dismissed meanwhile."""
    research, context, sources = host
    outcomes = section_analysis.evaluate(research.execution, dict(operations=part()), sources, reviewer, lambda: None)
    with closing(research.store._connect()) as db, db:
        db.execute("UPDATE studio_items SET status='dismissed' WHERE project_id=?", (research.project_id,))
    result = section_analysis.publish(research.pipeline, research.execution, context, dict(operations=part()),
                                      sources, outcomes, lambda: None)
    assert result['status'] == 'partial' and result['published'] == []
    assert result['withheld_excluded_material'] == ['operations']
    view = insight.load(research.store, research.project_id)
    assert view is None or view['analysis'].get('operations', {}).get('summary') != part()['summary']


def test_material_excluded_but_not_cited_does_not_stop_publication(host, monkeypatch):
    monkeypatch.setattr(material_snapshot, 'excluded_since', lambda *a: {'synthetic-uncited-evidence'})
    result, view = apply(host, dict(operations=part()))
    assert result['published'] == ['operations'] and 'withheld_excluded_material' not in result
    assert view['analysis']['operations']['summary'] == part()['summary']
