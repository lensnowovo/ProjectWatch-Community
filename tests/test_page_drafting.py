"""Whole-project page summaries that read only unextracted material; real storage, synthetic model, no network."""
import json
import threading
import time
from types import SimpleNamespace

import pytest
from synthetic_providers import legacy_job
from test_incremental_drafting import Research

from project_watch.studio import analyze_job as a
from project_watch.studio import page_drafting as pd
from project_watch.studio import page_summaries as pages
from project_watch.studio.execution import JobExecution
from project_watch.studio.llm import ModelError

EXTRACT, MERGE, SYNTHESIS = '开篇摘要准备素材', '整理某一页开篇摘要的候选事实', '本页候选事实'


class Summaries(Research):
    """The analysis harness's project, read by whole-project page summary jobs."""

    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path, monkeypatch)
        self.calls, self.fail, self.in_flight, self.peak = [], set(), 0, 0
        self.lock = threading.Lock()
        monkeypatch.setattr(pages, 'select_context', lambda store, pid, context, targets: a.select(store, pid, context))
        monkeypatch.setattr(a, 'MAX_MATERIALS', 2)  # two materials per extraction request
        monkeypatch.setattr(self.pipeline, 'tools', lambda **kw: (None, None, SimpleNamespace(json=self.respond), None))

    def add_peers(self, count):
        from project_watch.studio.monitoring_contracts import EvidenceInput, EvidencePart

        for i in range(count):
            self.pipeline.evidence.save(EvidenceInput(
                project_id=self.pid, source_key=f'competition:synthetic:{i}',
                extraction_version='synthetic-peer', visibility='public', source_type='public_page',
                read_scope='partial', parts=[EvidencePart(locator_kind='stored_text', locator='synthetic article',
                                                         text=f'Peer {i} announced a product update.')],
            ))

    def respond(self, system, user, **kwargs):
        payload = json.loads(user)
        kind = EXTRACT if EXTRACT in system else MERGE if MERGE in system else SYNTHESIS if SYNTHESIS in system else 'draft'
        with self.lock:
            self.calls.append((kind, payload))
            number = len(self.calls)
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
        try:
            time.sleep(0.05)  # long enough for requests sent together to overlap
            if (kind, number) in self.fail or (kind, None) in self.fail:
                raise ModelError('synthetic lost request', code='request_outcome_unknown')
            if kind == EXTRACT:
                return {'points': [dict(section='trials', field='facts', text=f'{code} 记录了试验招募状态。', refs=[code],
                                        weight='high') for code in payload['materials']]}
            if kind == MERGE:
                return {'points': [dict(section=page, field=field, text=p['text'], refs=p['refs'], weight=p['weight'])
                                   for page, fields in payload['candidates'].items()
                                   for field, points in fields.items() for p in points[:3]]}
            if kind == SYNTHESIS:
                [page] = payload['page_contracts']
                refs = [ref for point in payload['candidates'] for ref in point['refs']]
                return {page: dict(status='ready', sentences=[dict(text='合成试验仍在招募受试者。', refs=refs[:1]),
                                                              dict(text='研究处于入组阶段。', refs=refs[:1])],
                                   details=[dict(text=f'{ref} 登记为招募中。', refs=[ref]) for ref in refs[1:]])}
            raise AssertionError('a whole-project job sent a cumulative draft')
        finally:
            with self.lock:
                self.in_flight -= 1

    def _reviewer(self, _pipeline, _execution, _llm, guard):
        """Supports each field with its own first citation, so details stay in the publication."""
        def review(system, payload):
            guard()
            if 'conflicts' in system:
                return dict(consistent=True, reason='synthetic', conflicts=[])
            checks = []
            for field in payload['fields']:
                page, group, index, _ = field.split('.')
                ref = payload['analysis'][page][group][int(index)]['refs'][0]
                checks.append(dict(field=field, status='supported', reason='synthetic source match', standalone=True,
                                   evidence=[dict(ref=ref, quote=payload['evidence'][ref]['context'][:12])]))
                if page == 'competition' and payload.get('bound_evidence'):
                    checks[-1]['inference'] = 'direct'
                    checks[-1]['impact_first'] = field == 'competition.sentences.0.summary'
                    checks[-1]['development_adds_fact'] = field == 'competition.sentences.1.summary'
            return dict(checks=checks)
        review.prepare = lambda payload: {'issues': [], 'receipts': []}
        return review

    def summarize(self, *, targets=None, version='analyze:x'):
        job = legacy_job(self.store, self.pid, 'page_summary', status='running', input_version=version)
        execution = JobExecution(self.store, job)
        start = len(self.calls)
        result = pages.run(self.pipeline, execution, targets=targets)
        return execution, result, self.calls[start:]

    def shown(self):
        return pages.read(self.store, self.pid).get('trials')

    def summary_head(self):
        from contextlib import closing
        with closing(self.store._connect()) as db:
            row = db.execute('SELECT v.record FROM studio_insight_heads h JOIN studio_insight_versions v ON v.id=h.version_id '
                             "WHERE h.project_id=? AND h.artifact_key='page-summary:trials'", (self.pid,)).fetchone()
        return json.loads(row[0]) if row else None


def of(calls, kind):
    return [payload for k, payload in calls if k == kind]


def read(calls):
    return {payload['materials'][c]['evidence_version_id'] for payload in of(calls, EXTRACT) for c in payload['materials']}


def cited(record):
    return {record['numbered'][r]['evidence_version_id'] for row in record['raw']['sentences'] + record['raw']['details']
            for r in row['refs']}


@pytest.fixture
def project(tmp_path, monkeypatch):
    return Summaries(tmp_path, monkeypatch)


def test_a_later_job_reads_only_new_material_and_keeps_earlier_facts(project):
    project.add(4)
    first, result, calls = project.summarize()
    assert {k: v for k, v in first.read_checkpoint(pd.MODE).items() if k != 'binding'} == {'version': 1, 'enabled': True, 'prior': None}
    assert len(of(calls, EXTRACT)) == 2 and result['published'] == ['trials']
    assert result['pages']['papers'] == 'no_material'
    before = read(calls)
    project.add(2)
    second, result, calls = project.summarize()
    assert second.read_checkpoint(pd.MODE)['prior'] == first.job['id']
    assert len(of(calls, EXTRACT)) == 1 and not read(calls) & before  # only the two new trials
    [synthesis] = of(calls, SYNTHESIS)
    assert len(synthesis['candidates']) == 6  # facts from every trial, earlier ones carried
    assert result['published'] == ['trials'] and len(cited(project.summary_head())) == 6


def test_with_nothing_new_no_request_is_sent_and_the_publication_stands(project):
    project.add(2)
    project.summarize()
    head = project.summary_head()
    _, result, calls = project.summarize()
    assert calls == []
    assert result['pages']['trials'] == 'unchanged' and result['status'] == 'completed'
    assert project.summary_head()['id'] == head['id']


def test_extraction_requests_are_sent_several_at_a_time(project):
    project.add(12)
    _, _, calls = project.summarize()
    assert len(of(calls, EXTRACT)) == 6 and project.peak >= 2


def test_material_whose_extraction_failed_is_read_again_next_time(project):
    project.add(6)
    project.fail = {(EXTRACT, 2)}
    _, result, calls = project.summarize()
    lost = {payload['materials'][c]['evidence_version_id'] for payload in of(calls, EXTRACT)[1:2] for c in payload['materials']}
    assert result['published'] == ['trials'] and not cited(project.summary_head()) & lost
    project.fail = set()
    _, _, calls = project.summarize()
    assert read(calls) == lost
    assert lost <= cited(project.summary_head())


def test_a_failed_page_keeps_its_publication_and_is_written_next_time(project):
    project.add(2)
    project.summarize()
    head = project.summary_head()
    project.add(2)
    project.fail = {(SYNTHESIS, None)}
    _, result, _ = project.summarize()
    assert result['failures'] == {'trials': 'request_outcome_unknown'} and result['status'] == 'partial'
    assert project.summary_head()['id'] == head['id']
    project.fail = set()
    _, result, calls = project.summarize()
    assert not of(calls, EXTRACT) and len(of(calls, SYNTHESIS)) == 1  # facts carried, page written again
    assert result['published'] == ['trials'] and len(cited(project.summary_head())) == 4


def test_a_large_page_pool_is_merged_before_writing(project, monkeypatch):
    monkeypatch.setattr(pd, 'POOL_CHARS', 600)
    project.add(12)
    _, _, calls = project.summarize()
    assert of(calls, MERGE)
    [synthesis] = of(calls, SYNTHESIS)
    assert len(json.dumps(synthesis['candidates'], ensure_ascii=False)) <= pd.POOL_CHARS


def test_withdrawn_material_leaves_the_carried_facts(project):
    project.add(4)
    project.summarize()
    gone = sorted(cited(project.summary_head()))[0]
    project.pipeline.evidence.dependencies.withdraw(project.pid, gone, 'Synthetic withdrawal', actor='test')
    project.add(1)
    _, _, calls = project.summarize()
    [synthesis] = of(calls, SYNTHESIS)
    assert len(synthesis['candidates']) == 4
    assert gone not in cited(project.summary_head())


def test_manual_single_page_jobs_keep_the_cumulative_reading(project):
    project.add(2)
    project.add_peers(2)
    calls = []

    def cumulative(system, user, **kwargs):
        calls.append(json.loads(user))
        return {}
    project.pipeline.tools = lambda **kw: (None, None, SimpleNamespace(json=cumulative), None)
    execution, _, _ = project.summarize(targets=('competition',))
    assert execution.read_checkpoint(pd.MODE)['enabled'] is False
    assert len(calls) == 1 and 'previous_draft' in calls[0]
    assert all('Peer ' in source['text'] for source in calls[0]['materials'].values())


def test_automatic_peer_summary_extracts_once_and_reuses_unchanged_facts(project, monkeypatch):
    project.add(2)
    project.add_peers(6)
    original = project.respond

    def peer(system, user, **kwargs):
        answer = original(system, user, **kwargs)
        if EXTRACT in system:
            for point in answer['points']:
                point['section'] = 'competition'
        if SYNTHESIS in system:
            opening, development = answer['competition']['sentences']
            opening['text'] = '同行更新产品，公司需要验证自身方案的差异。'
            development['text'] = '同行披露了产品更新。'
        return answer

    monkeypatch.setattr(project.pipeline, 'tools', lambda **kw: (None, None, SimpleNamespace(json=peer), None))
    first, result, calls = project.summarize(targets=('competition',), version='competition-summary:first')
    assert first.read_checkpoint(pd.MODE)['enabled'] is True
    assert len(of(calls, EXTRACT)) == 3 and len(of(calls, SYNTHESIS)) == 1
    assert len(read(calls)) == 6 and all('Peer ' in source['text']
        for batch in of(calls, EXTRACT) for source in batch['materials'].values())
    assert result['published'] == ['competition']
    assert len(pages.read(project.store, project.pid)['competition']['text']) > 0
    second, again, calls = project.summarize(targets=('competition',), version='competition-summary:next')
    assert second.read_checkpoint(pd.MODE)['prior'] == first.job['id']
    assert calls == [] and again['pages']['competition'] == 'unchanged'


def test_peer_refresh_does_not_invalidate_the_previous_whole_reading(project):
    project.add(4)
    whole, _, _ = project.summarize()
    peer, _, _ = project.summarize(targets=('competition',), version='competition-summary:between')
    assert peer.read_checkpoint(pd.MODE)['enabled'] is True
    following, result, calls = project.summarize()
    assert following.read_checkpoint(pd.MODE)['prior'] == whole.job['id']
    assert calls == [] and result['pages']['trials'] == 'unchanged'


def test_existing_peer_summary_keeps_its_frozen_cumulative_requests(project):
    project.add(2)
    job = legacy_job(project.store, project.pid, 'page_summary', status='running', input_version='competition-summary:old')
    execution = JobExecution(project.store, job)
    execution.checkpoint(pd.MODE, {'version': 1, 'enabled': False, 'prior': None})
    calls = []

    def cumulative(system, user, **kwargs):
        calls.append(json.loads(user))
        return {}

    project.pipeline.tools = lambda **kw: (None, None, SimpleNamespace(json=cumulative), None)
    pages.run(project.pipeline, execution, targets=('competition',))
    assert execution.read_checkpoint(pd.MODE)['enabled'] is False
    assert calls and 'previous_draft' in calls[0]


def test_a_job_that_could_not_read_all_material_is_partial(project):
    project.add(12)
    project.fail = {(EXTRACT, None)}
    _, result, calls = project.summarize()
    assert len(of(calls, EXTRACT)) <= 3 + 3  # sends stop after two failed waves
    assert result['status'] == 'partial' and result['draft_failure']['unread'] == 12


def test_a_carried_fact_that_lost_one_of_its_sources_is_dropped(project, monkeypatch):
    project.add(2)
    joined = project.respond

    def extract_together(system, user, **kwargs):
        value = joined(system, user, **kwargs)
        if EXTRACT in system:  # one fact drawing on both materials of the batch
            codes = list(json.loads(user)['materials'])
            value['points'] = [dict(section='trials', field='facts', text='两项试验均在招募。', refs=codes, weight='high')]
        return value
    monkeypatch.setattr(project.pipeline, 'tools', lambda **kw: (None, None, SimpleNamespace(json=extract_together), None))
    project.summarize()
    gone = sorted(cited(project.summary_head()))[0]
    project.pipeline.evidence.dependencies.withdraw(project.pid, gone, 'Synthetic withdrawal', actor='test')
    project.add(1)
    _, _, calls = project.summarize()
    [synthesis] = of(calls, SYNTHESIS)
    assert [p['text'] for p in synthesis['candidates']] == ['两项试验均在招募。']  # only the new batch's fact
    assert len(synthesis['candidates'][0]['refs']) == 1


def test_a_resumed_job_reports_the_page_it_published_without_new_requests(project):
    from contextlib import closing
    project.add(2)
    execution, _, _ = project.summarize()
    with closing(project.store._connect()) as db, db:  # as if the job yielded right after publishing
        db.execute('DELETE FROM studio_job_checkpoints WHERE job_id=? AND stage=?',
                   (execution.job['id'], pages.PROTOCOL + ':result'))
    sent = len(project.calls)
    again = pages.run(project.pipeline, execution)
    assert len(project.calls) == sent
    assert again['published'] == ['trials'] and again['pages']['trials'] == 'approved'


def test_an_unwrapped_page_with_long_sentences_is_kept_with_its_facts(project, monkeypatch):
    project.add(2)
    wrapped = project.respond

    def unwrapped(system, user, **kwargs):
        value = wrapped(system, user, **kwargs)
        if SYNTHESIS not in system:
            return value
        [(_, body)] = value.items()
        ref = body['sentences'][0]['refs']
        body['sentences'] = [dict(text=f'第{i}句' + '合成试验仍在招募受试者。' * 9, refs=ref) for i in range(3)]
        return body  # a single page answered without its page key
    monkeypatch.setattr(project.pipeline, 'tools', lambda **kw: (None, None, SimpleNamespace(json=unwrapped), None))
    _, result, _ = project.summarize()
    assert result['published'] == ['trials'] and 'failures' not in result
    head = project.summary_head()
    assert len(head['raw']['sentences']) == 2 and head['raw']['details'][0]['text'].startswith('第2句')


def test_opening_sentences_still_too_long_are_condensed_once(project, monkeypatch):
    project.add(2)
    plain = project.respond
    condensing = []

    def long_then_short(system, user, **kwargs):
        if '压缩某一页开篇摘要' in system:
            rows = json.loads(user)['sentences']
            condensing.append(rows)
            return {'sentences': [dict(text='合成试验仍在招募。', refs=rows[0]['refs']),
                                  dict(text='研究处于入组阶段。', refs=rows[0]['refs'])]}
        value = plain(system, user, **kwargs)
        if SYNTHESIS in system:
            [(_, body)] = value.items()
            ref = body['sentences'][0]['refs']
            body['sentences'] = [dict(text=f'第{i}句' + '合成试验仍在招募受试者。' * 25, refs=ref) for i in range(3)]
            body['details'].append(dict(text='引用了候选之外的来源。', refs=['S999']))  # loses its only citation
        return value
    monkeypatch.setattr(project.pipeline, 'tools', lambda **kw: (None, None, SimpleNamespace(json=long_then_short), None))
    _, result, _ = project.summarize()
    assert len(condensing) == 1 and len(condensing[0]) == 1  # the others moved to details; one sentence is too long alone
    assert result['published'] == ['trials'] and 'failures' not in result
    head = project.summary_head()
    assert [r['text'] for r in head['raw']['sentences']] == ['合成试验仍在招募。', '研究处于入组阶段。']
    assert all(r['text'] != '引用了候选之外的来源。' for r in head['raw']['details'])


def test_long_openings_are_fitted_without_another_request(project, monkeypatch):
    project.add(2)
    plain = project.respond
    sent = []

    def long_sentences(system, user, **kwargs):
        sent.append(system)
        value = plain(system, user, **kwargs)
        if SYNTHESIS in system:
            [(_, body)] = value.items()
            ref = body['sentences'][0]['refs']
            body['sentences'] = [dict(text=f'第{i}句' + '合成试验仍在招募受试者。' * 15, refs=ref) for i in range(2)]
        return value
    monkeypatch.setattr(project.pipeline, 'tools', lambda **kw: (None, None, SimpleNamespace(json=long_sentences), None))
    _, result, _ = project.summarize()
    assert not any('压缩某一页开篇摘要' in system for system in sent)
    assert result['published'] == ['trials']
    head = project.summary_head()
    assert [r['text'][:3] for r in head['raw']['sentences']] == ['第0句']
    assert head['raw']['details'][0]['text'].startswith('第1句')


def test_a_merge_reply_with_a_placeholder_page_key_keeps_the_page_facts(project, monkeypatch):
    monkeypatch.setattr(pd, 'POOL_CHARS', 600)
    project.add(12)
    plain = project.respond

    def placeholder(system, user, **kwargs):
        value = plain(system, user, **kwargs)
        if MERGE in system:  # the model copies the schema's example key instead of the page's
            value['points'] = [{**p, 'section': '页面键'} for p in value['points']]
        return value
    monkeypatch.setattr(project.pipeline, 'tools', lambda **kw: (None, None, SimpleNamespace(json=placeholder), None))
    _, result, calls = project.summarize()
    assert of(calls, MERGE) and result['published'] == ['trials']
    [synthesis] = of(calls, SYNTHESIS)
    assert synthesis['candidates']


def test_an_empty_merge_reply_never_erases_the_group(project, monkeypatch):
    monkeypatch.setattr(pd, 'POOL_CHARS', 600)
    project.add(12)
    plain = project.respond

    def empty(system, user, **kwargs):
        value = plain(system, user, **kwargs)
        if MERGE in system:
            value['points'] = []
        return value
    monkeypatch.setattr(project.pipeline, 'tools', lambda **kw: (None, None, SimpleNamespace(json=empty), None))
    _, result, calls = project.summarize()
    [synthesis] = of(calls, SYNTHESIS)
    assert synthesis['candidates'] and result['published'] == ['trials']


def test_facts_saved_under_other_prompt_wording_are_still_carried(project, monkeypatch):
    project.add(2)
    first, _, _ = project.summarize()
    state = first.read_checkpoint(pd.STATE)
    legacy = {k: v for k, v in state.items() if k != 'facts_version'}
    legacy['signature'] = 'a digest of older prompt text'
    first.checkpoint_chunked(pd.STATE, legacy)  # as saved before FACTS_VERSION existed
    monkeypatch.setattr(pd, 'EXTRACT_SYSTEM', pd.EXTRACT_SYSTEM + '\n（措辞调整）')
    second, _, calls = project.summarize()
    assert second.read_checkpoint(pd.MODE)['prior'] == first.job['id'] and not of(calls, EXTRACT)
    monkeypatch.setattr(pd, 'FACTS_VERSION', pd.FACTS_VERSION + 1)  # a change in what a fact means
    third, _, calls = project.summarize()
    assert third.read_checkpoint(pd.MODE)['prior'] is None and len(of(calls, EXTRACT)) == 1


def test_refused_material_is_reread_alone_and_only_a_lone_refusal_counts_as_read(project, monkeypatch):
    project.add(12)
    plain = project.respond
    sent, poison = [], set()

    def refuse(system, user, **kwargs):
        if EXTRACT in system:
            materials = json.loads(user)['materials']
            sent.append(len(materials))
            if not poison:
                poison.add(next(iter(materials.values()))['evidence_version_id'])  # one source the provider refuses
            if any(m['evidence_version_id'] in poison for m in materials.values()):
                raise ModelError('synthetic refusal', code='model_content_rejected')
        return plain(system, user, **kwargs)
    monkeypatch.setattr(project.pipeline, 'tools', lambda **kw: (None, None, SimpleNamespace(json=refuse), None))
    _, result, _ = project.summarize()
    assert sent == [2] * 6  # a refusal does not stop the other batches
    assert result['draft_failure']['unread'] == 2  # the refused batch's two sources are reported, not hidden
    sent.clear()
    _, result, _ = project.summarize()
    assert sorted(sent) == [1, 1] and 'draft_failure' not in result  # read one at a time; the lone refusal is read
    sent.clear()
    _, _, calls = project.summarize()
    assert sent == [] and not of(calls, EXTRACT)  # nothing retried


def test_too_many_refusals_stop_the_remaining_batches(project, monkeypatch):
    from project_watch.studio import section_drafting as sd
    project.add(20)
    sent = []

    def refuse_all(system, user, **kwargs):
        if EXTRACT in system:
            sent.append(1)
            raise ModelError('synthetic refusal', code='model_content_rejected')
        return project.respond(system, user, **kwargs)
    monkeypatch.setattr(project.pipeline, 'tools', lambda **kw: (None, None, SimpleNamespace(json=refuse_all), None))
    _, result, _ = project.summarize()
    assert sd.REFUSAL_LIMIT <= len(sent) < 10  # ten batches; the rest are not sent once refusals pile up
    assert result['draft_failure']['unread'] == 20



def test_an_opening_rejected_in_review_is_rewritten_once_from_verified_details(project, monkeypatch):
    project.add(2)
    plain, base = project.respond, project._reviewer
    repairs = []

    def respond(system, user, **kwargs):
        if '为某一页重写开篇正文' in system:
            facts = json.loads(user)['facts']
            repairs.append(facts)
            return {'sentences': [dict(text='重写：合成试验仍在招募。', refs=facts[0]['refs'])]}
        return plain(system, user, **kwargs)

    def reviewer(*args):
        review = base(*args)

        def strict(system, payload):
            response = review(system, payload)
            for check in response.get('checks', []):
                text = payload['fields'].get(check['field'], '')
                if '.sentences.' in check['field'] and not text.startswith('重写'):
                    check.update(status='insufficient', evidence=[])  # the written openings fail
            return response
        strict.prepare = review.prepare
        return strict
    monkeypatch.setattr(project.pipeline, 'tools', lambda **kw: (None, None, SimpleNamespace(json=respond), None))
    monkeypatch.setattr(pages.analyze_job, '_reviewer', reviewer)
    _, result, _ = project.summarize()
    assert len(repairs) == 1 and result['pages']['trials'] == 'repaired_approved'
    assert result['published'] == ['trials'] and result['status'] == 'completed'
    head = project.summary_head()
    assert [r['text'] for r in head['raw']['sentences']] == ['重写：合成试验仍在招募。'] and head['raw']['details']


def test_verified_facts_that_only_leaned_on_a_failed_opening_inform_the_rewrite(project, monkeypatch):
    # A live brief lost its financing and revenue facts: the first sentence failed, and the
    # verified second sentence and details referred back to it, so the rewrite had almost nothing.
    project.add(2)
    plain, base = project.respond, project._reviewer
    repairs = []

    def respond(system, user, **kwargs):
        if '为某一页重写开篇正文' in system:
            payload = json.loads(user)
            repairs.append((system, payload))
            ref = payload['context_facts'][0]['refs'][0]
            return {'sentences': [dict(text='重写：合成公司试验仍在招募。', refs=[ref])]}
        return plain(system, user, **kwargs)

    def reviewer(*args):
        review = base(*args)

        def strict(system, payload):
            response = review(system, payload)
            for check in response.get('checks', []):
                text = payload['fields'].get(check['field'], '')
                if text.startswith('重写'):
                    check['inference'] = 'direct'
                elif check['field'].endswith('sentences.0.summary'):
                    check.update(status='insufficient', evidence=[])
                else:
                    check.update(inference='direct', standalone=False)  # verified, but leans on sentence 0
            return response
        strict.prepare = review.prepare
        return strict
    monkeypatch.setattr(project.pipeline, 'tools', lambda **kw: (None, None, SimpleNamespace(json=respond), None))
    monkeypatch.setattr(pages.analyze_job, '_reviewer', reviewer)
    execution, result, _ = project.summarize()
    assert execution.read_checkpoint(pages.EXECUTION_PROTOCOL)['context_repair'] is True
    [(system, payload)] = repairs
    assert payload['facts'] == [] and payload['company']['name']
    assert payload['context_facts'][0]['text'] == '研究处于入组阶段。'
    assert pd.CONTEXT_REPAIR in system
    assert result['pages']['trials'] == 'repaired_approved' and result['published'] == ['trials']
    head = project.summary_head()
    assert [r['text'] for r in head['raw']['sentences']] == ['重写：合成公司试验仍在招募。']
    assert head['raw']['details'] == []  # facts that needed context are not republished as details


def test_a_job_started_before_context_repair_rewrites_from_verified_details_only(project, monkeypatch):
    project.add(2)
    plain, base = project.respond, project._reviewer
    repairs = []

    def respond(system, user, **kwargs):
        if '为某一页重写开篇正文' in system:
            payload = json.loads(user)
            repairs.append((system, payload))
            return {'sentences': [dict(text='重写：合成试验仍在招募。', refs=payload['facts'][0]['refs'])]}
        return plain(system, user, **kwargs)

    def reviewer(*args):
        review = base(*args)

        def strict(system, payload):
            response = review(system, payload)
            for check in response.get('checks', []):
                text = payload['fields'].get(check['field'], '')
                if text.startswith('重写') or '.details.' in check['field']:
                    check['inference'] = 'direct'  # details stay standalone and verified
                elif check['field'].endswith('sentences.0.summary'):
                    check.update(status='insufficient', evidence=[])
                else:
                    check.update(inference='direct', standalone=False)
            return response
        strict.prepare = review.prepare
        return strict
    monkeypatch.setattr(project.pipeline, 'tools', lambda **kw: (None, None, SimpleNamespace(json=respond), None))
    monkeypatch.setattr(pages.analyze_job, '_reviewer', reviewer)
    job = legacy_job(project.store, project.pid, 'page_summary', status='running', input_version='analyze:x')
    execution = JobExecution(project.store, job)
    # The protocol an existing job froze before this change: no context_repair flag.
    execution.checkpoint(pages.EXECUTION_PROTOCOL, {
        'version': 1, 'binding': project.pipeline.model_binding(), 'peer_scope': False, 'dated_claims': True,
        'competition_editorial': 3, 'company_reading': True, 'brief_progress': 2})
    result = pages.run(project.pipeline, execution)
    [(system, payload)] = repairs
    assert pd.CONTEXT_REPAIR not in system and set(payload) == {'page_contract', 'facts'}
    assert payload['facts'] and result['pages']['trials'] == 'repaired_approved'


def test_a_newer_fact_state_that_does_not_match_is_not_skipped_for_an_older_one(project, monkeypatch):
    project.add(2)
    first, _, _ = project.summarize()
    state = first.read_checkpoint(pd.STATE)
    first.checkpoint_chunked(pd.STATE, {k: v for k, v in state.items() if k != 'facts_version'})  # legacy
    project.add(1)
    second, _, _ = project.summarize()
    assert second.read_checkpoint(pd.MODE)['prior'] == first.job['id']
    monkeypatch.setitem(pages.CONTRACTS, 'trials', pages.CONTRACTS['trials'] + '（定义已改）')
    third, _, _ = project.summarize()
    assert third.read_checkpoint(pd.MODE)['prior'] is None  # the legacy state behind the newer one is not used
