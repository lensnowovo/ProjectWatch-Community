import json
from types import SimpleNamespace

import pytest

from project_watch.studio import judgment_review, page_summaries, review_source_traversal
from project_watch.studio.llm import ModelError
from project_watch.studio.peer_editorial import (
    INTRO,
    _competition_sentences,
    _narrowed,
    _write_intro,
    candidate,
)


def row(text, refs=None):
    return {'text': text, 'refs': refs or ['S1']}


def test_specs_are_evidence_only_and_opening_avoids_unsupported_rank():
    allowed = {'S1'}
    effect = row('公司的原型联调让运营商有了验证国产互联方案的入口。')
    event = row('发布会展示了国产互联方案。')
    details = row('发布会展示 400Gbps 和 260 纳秒。')
    value = {'competition': {'impact': effect, 'development': event, 'details': [details]},
             'position': {'summary': row('公司整体落后。'), 'milestones': [event]}}
    assert candidate(value, allowed) == {'competition': {'status': 'ready', 'sentences': [effect, event], 'details': [details]}}
    value['competition']['development'] = details
    assert candidate(value, allowed)['competition'] == {'status': 'ready', 'sentences': [effect], 'details': [details]}
    value['competition']['impact'] = details
    assert not candidate(value, allowed)
    value['competition'].update(impact=effect, development=row('联调测试的速度提升近一倍，达到了 400G。'))
    assert candidate(value, allowed)['competition']['sentences'] == [effect]


def test_candidate_rejects_unknown_refs_and_unanchored_date():
    event = row('发布会展示了国产互联方案。')
    value = {'position': {'summary': row('公司完成了原型验证。'),
                          'milestones': [event, row('至今尚未量产。'), row('对手仍在测试。', ['S3'])],
                          'comparisons': []}}
    assert candidate(value, {'S1'})['position']['for'] == [event]


def test_intro_reuses_both_anchors_and_preserves_specs_on_resume():
    anchors = [row('公司获得新的接口验证机会。', ['S1']), row('公司与合作方联合演示。', ['S2'])]
    facts = [*anchors, row('其他独立报道。', ['S3'])]
    outline = {'competition': {'impact': anchors[0], 'development': anchors[1]}}
    specs = row('联合演示达到 400Gbps。', ['S2'])
    checkpoints, calls = {}, []

    def answer(system, payload, **_options):
        assert system == INTRO and json.loads(payload)['facts'] == anchors
        calls.append(system)
        return {'impact': anchors[0], 'development': specs}

    execution = SimpleNamespace(read_checkpoint=checkpoints.get, checkpoint_chunked=checkpoints.__setitem__)
    llm = SimpleNamespace(json=answer)
    allowed = {'S1', 'S2', 'S3'}
    draft = _write_intro(execution, llm, {'name': '合成公司'}, facts, outline, allowed, lambda: None)
    assert candidate(draft, allowed)['competition'] == {'status': 'ready', 'sentences': [anchors[0]], 'details': [specs]}
    assert _write_intro(execution, llm, {'name': '合成公司'}, facts, outline, allowed, lambda: None) == draft
    assert calls == [INTRO]


@pytest.mark.parametrize('code', ['request_outcome_unknown', 'model_rate_limited'])
def test_intro_persists_unknown_but_not_transient_rate_limit(code):
    checkpoints, calls = {}, []
    fact = row('已完成联合演示。')

    def answer(*_args, **_options):
        calls.append(code)
        raise ModelError('synthetic provider failure', code=code)

    execution = SimpleNamespace(read_checkpoint=checkpoints.get, checkpoint_chunked=checkpoints.__setitem__)
    llm = SimpleNamespace(json=answer)

    def write():
        return _write_intro(execution, llm, {'name': '合成公司'}, [fact], {}, {'S1'}, lambda: None)

    if code == 'model_rate_limited':
        with pytest.raises(ModelError, match='synthetic provider failure'):
            write()
        assert checkpoints == {}
    else:
        assert not candidate(write(), {'S1'})
        assert not candidate(write(), {'S1'})
    assert calls == [code]


def test_narrowing_requires_a_rejected_lead_and_new_wording():
    checkpoints, calls = {}, []
    opening = 'competition.sentences.0.summary'
    position = 'position.summary'
    competing_event = row('公司展示原型。', ['S2'])
    passed = {'position.for.0.text': competing_event}
    fields = {position: competing_event, opening: row('公司获得合作机会。')}

    def answer(_system, payload, **_options):
        calls.append(json.loads(payload)['requested'])
        return {'position': {**competing_event, 'text': ' 公司展示原型！ '}}

    execution = SimpleNamespace(read_checkpoint=checkpoints.get, checkpoint_chunked=checkpoints.__setitem__)
    llm = SimpleNamespace(json=answer)
    args = execution, llm, {'name': '合成公司'}
    assert _narrowed(*args, {}, passed, lambda: None) == {}
    assert _narrowed(*args, fields, passed, lambda: None) == {}
    assert calls == [['position']]


def test_citations_bound_to_each_sentence_and_other_sources_remain_available():
    first = 'competition.sentences.0.summary'
    second = 'competition.sentences.1.summary'
    material = {'S1': {'context': '联合演示了设备。'}, 'S2': {'context': '完成了另一项融资。'}}
    payload = {'analysis': {}, 'fields': {first: '公开展示设备', second: '有联合演示案例'},
               'bound_evidence': {first: ['S1'], second: ['S2']}, 'evidence': material}
    aliases, system, wire = review_source_traversal._wire(judgment_review.SYSTEM, payload)
    assert judgment_review.BOUND_SUPPORT in system
    assert json.loads(wire)['bound_evidence'] == {'F1': ['S1'], 'F2': ['S2']}
    reply = aliases.decode({'checks': [
        dict(field=alias, status='supported', inference='direct', reason='quoted',
             evidence=[dict(ref='S1', quote='联合演示了设备。')])
        for alias in ('F1', 'F2')]})
    issues = judgment_review.validate_review(reply, payload)
    assert [(i['field'], i['code']) for i in issues] == [(second, 'evidence_insufficient')]
    assert set(json.loads(wire)['evidence']) == {'S1', 'S2'}


def test_competition_repair_cannot_pivot_to_an_unrelated_event_with_the_same_citation():
    opening = 'competition.sentences.0.summary'
    development = 'competition.sentences.1.summary'
    passed = {'position.for.0.text': row('公司披露上市进展。')}
    fields = {opening: row('公司取得注册准入。')}
    checkpoints = {}
    execution = SimpleNamespace(read_checkpoint=checkpoints.get, checkpoint_chunked=checkpoints.__setitem__)
    def answer(_system, payload, **_options):
        assert json.loads(payload)['passages'] == {'impact': [event]}
        return {'impact': row('公司取得在医疗场景提供设备的准入。')}
    llm = SimpleNamespace(json=answer)
    args = execution, llm, {'name': '合成公司'}, fields
    assert _narrowed(*args, passed, lambda: None, version=5) == {}
    event = row('合成设备获注册批准。')
    assert opening in _narrowed(*args, {**passed, development: event}, lambda: None, version=5)


def test_native_competition_requires_verified_company_impact_before_publishing():
    impact = row('注册获批为公司打开了设备商业化的入口。')
    event = row('公司的植入式设备取得注册许可。')
    draft = {'status': 'ready', 'sentences': [impact, event], 'details': []}
    quote = '公司的植入式设备取得注册许可。'
    sources = {'S1': {'context': quote}}
    paths = [f'competition.sentences.{i}.summary' for i in (0, 1)]
    checks = [dict(field=path, status='supported', inference='direct', standalone=True,
                   reason='quoted', evidence=[dict(ref='S1', quote=quote)]) for path in paths]

    def checked():
        return page_summaries.reviewed_fields('competition', draft, sources, {'checks': checks}, {'issues': []},
                                             competition_editorial=True)

    assert checked()['status'] == 'rejected'
    assert checked()['repair_basis'] == [event]
    checks[0]['impact_first'] = True
    assert checked()['selected']['sentences'] == [impact]
    checks[1]['development_adds_fact'] = True
    assert checked()['selected']['sentences'] == [impact, event]


def test_native_competition_rewrite_uses_supported_lead_and_checks_counterevidence():
    first, second = [f'competition.sentences.{i}.summary' for i in range(2)]
    facts = [row('合成公司的器械取得注册许可。'), row('临床记录列出10名受试者。', ['S2'])]
    draft = {'status': 'ready', 'sentences': facts, 'details': []}
    sources = {fact['refs'][0]: {'context': fact['text']} for fact in facts}
    response = {'checks': [dict(field=path, status='supported', inference='direct', standalone=True,
                                reason='quoted', impact_first=False,
                                evidence=[dict(ref=fact['refs'][0], quote=fact['text'])])
                           for path, fact in zip((first, second), facts, strict=True)]}
    bindings, _ = page_summaries._claims('competition', draft, sources, response, competition_editorial=2)
    assert set(bindings) == {first, second}
    result = page_summaries.reviewed_fields('competition', draft, sources, response,
        {'issues': [{'field': second, 'code': 'evidence_contradicted'}]}, competition_editorial=2)
    assert result['status'] == 'rejected'
    assert result['repair_basis'] == [facts[0]]
    response['checks'][0]['impact_first'] = True
    response['checks'][1]['development_adds_fact'] = False
    bindings, _ = page_summaries._claims('competition', draft, sources, response, competition_editorial=2)
    assert set(bindings) == {first, second}


@pytest.mark.parametrize('inference', ['direct', 'partial', None])
def test_native_competition_requires_direct_impact(inference):
    first = 'competition.sentences.0.summary'
    statement = '合成公司的器械纳入本市医用耗材目录。'
    draft = {'status': 'ready', 'sentences': [row(statement)], 'details': []}
    sources = {'S1': {'context': statement}}
    response = {'checks': [dict(field=first, status='supported', inference=inference, standalone=True,
                                reason='offline source', impact_first=True, evidence=[dict(ref='S1', quote=statement)])]}
    result = page_summaries.reviewed_fields('competition', draft, sources, response,
                                          {'issues': []}, competition_editorial=3)
    assert result['status'] == ('approved' if inference == 'direct' else 'rejected')


def test_native_competition_keeps_an_extra_checked_line_in_details():
    facts = [row('本地目录已收录该设备。'), row('医院完成价格备案。'), row('原文列出10名受试者。')]
    draft = {'status': 'ready', 'sentences': facts, 'details': []}
    sources = {'S1': {'context': ''.join(fact['text'] for fact in facts)}}
    review = {'checks': [
        dict(field=f'competition.sentences.{i}.summary', status='supported', inference='direct', standalone=True,
             reason='offline source', impact_first=i == 0, development_adds_fact=i != 0,
             evidence=[dict(ref='S1', quote=fact['text'])])
        for i, fact in enumerate(facts)
    ]}
    result = page_summaries.reviewed_fields('competition', draft, sources, review,
                                          {'issues': []}, competition_editorial=3)
    assert result['selected']['sentences'] == facts[:2]
    assert result['selected']['details'] == facts[2:]


def test_summary_uses_pair_decision_for_the_final_lead_and_keeps_valid_impact_on_missing_metadata():
    opening = 'competition.sentences.0.summary'
    development = 'competition.sentences.1.summary'
    lead = row('公司获得公开展示技术路线的案例。')
    follow = row('公司与研究机构于十月联合展示设备。')
    check = {'field': opening, 'development_adds_fact': True}
    receipts = {
        'original': {'support': {'checks': [{**check, 'development_adds_fact': False}]}},
        'repair': {'support': {'checks': [check]}},
        'ambiguous': {'support': {'checks': [check, check]}},
    }
    execution = SimpleNamespace(read_checkpoint=receipts.get)
    accepted = {opening: lead, development: follow}
    assert _competition_sentences(execution, accepted, 'repair', version=4) == [lead, follow]
    for receipt in ('original', 'ambiguous', 'missing'):
        assert _competition_sentences(execution, accepted, receipt, version=4) == [lead]
    assert _competition_sentences(execution, {opening: lead, development: lead}, 'repair', version=4) == [lead]
