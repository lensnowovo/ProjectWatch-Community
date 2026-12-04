import json

import pytest

from project_watch.studio import page_summaries, section_drafting
from project_watch.studio.llm import ModelError
from project_watch.studio.shared_public_facts import EXTRACT_SYSTEM, REPLY_SCHEMA, _clean

MATERIALS = {'S1': {'text': '第一段原文。'}, 'S2': {'text': '第二段原文。'}}


def extract(judgments, pages, *, schema=REPLY_SCHEMA):
    return _clean({'judgments': judgments, 'pages': pages}, ('position',), ('external',), MATERIALS,
                  judgment_refs={'S1'}, page_groups=[{'S1'}, {'S2'}], schema=schema)


def point(section, field, quotes):
    return dict(section=section, field=field, text='事实', quotes=quotes)


def test_missing_judgment_list_does_not_discard_valid_page_facts():
    page = point('external', 'facts', {'S2': '第二段原文'})
    result = extract(None, [page])
    assert result['pages_complete'] and result['pages'][0]['refs'] == ['S2']
    assert not result['judgments_complete'] and not result['judgments']


def test_invalid_page_reply_does_not_discard_valid_judgments():
    judgment = point('position', 'for', {'S1': '第一段原文'})
    result = extract([judgment], {'facts': 'invalid'})
    assert result['judgments_complete'] and result['judgments'][0]['refs'] == ['S1']
    assert not result['pages_complete'] and not result['pages']


def test_out_of_scope_reference_cannot_be_stripped_to_make_a_fact_pass():
    quotes = {'S1': '第一段原文', 'S2': '第二段原文'}
    result = extract([point('position', 'for', quotes)], [point('external', 'facts', quotes)])
    assert not result['judgments_complete'] and not result['judgments']
    assert not result['pages_complete'] and not result['pages']


def test_fact_requiring_more_references_than_the_point_contract_can_carry_is_not_shortened():
    materials = {f'S{i}': {'text': f'原文{i}'} for i in range(5)}
    quoted = {ref: material['text'] for ref, material in materials.items()}
    valid = point('external', 'facts', {'S0': '原文0'})
    result = _clean({'judgments': [], 'pages': [point('external', 'facts', quoted), valid]},
                    ('position',), ('external',), materials, schema=REPLY_SCHEMA)
    assert not result['pages_complete'] and len(result['pages']) == 1
    assert result['pages'][0]['refs'] == ['S0']


def test_saved_legacy_response_still_uses_its_original_shape():
    judgment = dict(section='position', field='for', text='事实', refs=['S1'],
                    proof=[dict(ref='S1', quote='第一段原文')])
    result = extract([judgment], [], schema=1)
    assert result['judgments_complete'] and result['judgments'][0]['refs'] == ['S1']
    assert result['pages_complete']


def test_two_unusable_halves_are_a_shape_failure():
    with pytest.raises(ModelError, match='shared public facts'):
        extract(None, {})


def test_prompt_example_uses_registered_targets_and_fields():
    example = json.loads('{' + EXTRACT_SYSTEM.split('\n{', 1)[1])
    judgment = example['judgments'][0]
    page = example['pages'][0]
    assert judgment['field'] in section_drafting.FIELDS[judgment['section']]
    assert page['section'] in page_summaries.PUBLIC_CONTRACTS
    assert page['field'] == 'facts'
