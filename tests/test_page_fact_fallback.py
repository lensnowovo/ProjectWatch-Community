"""A page whose opening sentences all fail review opens with its verified details. Synthetic, offline."""
from project_watch.studio import page_summaries

OPENING = ['合成公司III期研究完成首例给药并启动全国多中心试验。', '后续可跟踪III期数据与商业化合作落地。']
DETAILS = [('合成公司完成5200万美元B轮融资。', 'S2'), ('合成公司与合成药业达成独家商业化合作。', 'S3'),
           ('合成公司发布生命科学基座模型。', 'S4'), ('合成公司定位为临床阶段新药研发公司。', 'S1')]


def draft():
    return {'status': 'ready',
            'sentences': [{'text': OPENING[0], 'refs': ['S1']}, {'text': OPENING[1], 'refs': ['S1']}],
            'details': [{'text': text, 'refs': [ref]} for text, ref in DETAILS]}


def sources():
    return {ref: {'context': text, 'title': text} for text, ref in DETAILS}


def response():
    checks = [dict(field=f'overview.sentences.{i}.summary', status='insufficient', reason='not verified', evidence=[])
              for i in range(2)]
    checks += [dict(field=f'overview.details.{i}.text', status='supported', inference='direct', reason='quoted',
                    evidence=[dict(ref=ref, quote=text)]) for i, (text, ref) in enumerate(DETAILS)]
    return {'checks': checks}


def review(**options):
    return page_summaries.reviewed_fields('overview', draft(), sources(), response(), {'issues': []}, **options)


def test_without_the_fallback_a_page_with_failed_openings_is_rejected():
    assert review()['status'] == 'rejected'


def test_verified_details_open_the_page_instead():
    outcome = review(fact_fallback=True)
    assert outcome['status'] == 'approved' and outcome['fact_fallback'] is True
    assert [s['text'] for s in outcome['selected']['sentences']] == [DETAILS[0][0], DETAILS[1][0]]
    assert [d['text'] for d in outcome['selected']['details']] == [DETAILS[2][0]]
    assert OPENING[0] not in str(outcome['selected'])


def test_a_detail_citing_a_failed_sentence_source_is_not_used():
    # The company profile (S1) was cited by the failed opening; it may lean on it.
    texts = str(review(fact_fallback=True)['selected'])
    assert DETAILS[3][0] not in texts


def test_a_detail_that_is_only_partly_supported_is_not_used():
    answer = response()
    for check in answer['checks'][2:]:
        check['inference'] = 'partial'
    outcome = page_summaries.reviewed_fields('overview', draft(), sources(), answer, {'issues': []},
                                             fact_fallback=True)
    assert outcome['status'] == 'rejected'


def test_the_opening_keeps_its_length_limit():
    from project_watch.studio.page_drafting import SENTENCE_CHARS
    long_text = '合成公司' + '披露长篇参数' * (SENTENCE_CHARS // 6)
    answer = response()
    body = draft()
    body['details'][0]['text'] = long_text
    answer['checks'][2]['evidence'][0]['quote'] = long_text
    src = sources()
    src['S2'] = {'context': long_text, 'title': long_text}
    outcome = page_summaries.reviewed_fields('overview', body, src, answer, {'issues': []}, fact_fallback=True)
    opening = outcome['selected']['sentences']
    assert outcome['status'] == 'approved' and long_text not in [s['text'] for s in opening]
    assert sum(len(s['text']) for s in opening) <= SENTENCE_CHARS


def test_a_standalone_detail_can_open_the_page_and_is_not_repeated():
    answer = response()
    answer['checks'][2]['standalone'] = True
    outcome = page_summaries.reviewed_fields('overview', draft(), sources(), answer, {'issues': []},
                                             fact_fallback=True)
    texts = [s['text'] for s in outcome['selected']['sentences']] + [d['text'] for d in outcome['selected']['details']]
    assert outcome['status'] == 'approved' and texts.count(DETAILS[0][0]) == 1


def test_facts_dropped_only_for_missing_context_are_listed_for_a_rewrite():
    answer = response()
    answer['checks'][1].update(status='supported', inference='direct', standalone=False,
                               evidence=[dict(ref='S1', quote=DETAILS[3][0])])
    answer['checks'][3]['inference'] = 'partial'
    outcome = page_summaries.reviewed_fields('overview', draft(), sources(), answer, {'issues': []},
                                             context_repair=True)
    assert outcome['status'] == 'rejected'
    texts = [f['text'] for f in outcome['context_facts']]
    assert OPENING[1] in texts and DETAILS[0][0] in texts
    assert OPENING[0] not in texts and DETAILS[1][0] not in texts  # failed and partial facts stay out
    assert 'context_facts' not in page_summaries.reviewed_fields('overview', draft(), sources(), answer,
                                                                  {'issues': []})


def test_an_approved_page_lists_no_context_facts():
    outcome = review(fact_fallback=True, context_repair=True)
    assert outcome['status'] == 'approved' and 'context_facts' not in outcome


def dependent_answer():
    answer = response()
    for check in answer['checks'][2:]:
        check['standalone'] = False
    return answer


def test_a_contradicted_fact_is_not_offered_to_a_rewrite():
    contradiction = {'field': 'overview.details.0.text', 'code': 'contradicted', 'reason': 'counter source'}
    outcome = page_summaries.reviewed_fields('overview', draft(), sources(), dependent_answer(),
                                             {'issues': [contradiction]}, context_repair=True)
    texts = [f['text'] for f in outcome['context_facts']]
    assert DETAILS[0][0] not in texts and DETAILS[1][0] in texts


def test_a_fact_whose_quote_is_from_another_source_is_not_offered_to_a_rewrite():
    answer = dependent_answer()
    answer['checks'][2]['evidence'] = [dict(ref='S3', quote=DETAILS[1][0])]  # cites S2, quotes S3
    outcome = page_summaries.reviewed_fields('overview', draft(), sources(), answer, {'issues': []},
                                             context_repair=True)
    assert DETAILS[0][0] not in [f['text'] for f in outcome['context_facts']]
