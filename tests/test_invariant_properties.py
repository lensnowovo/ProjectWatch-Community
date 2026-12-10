"""Property tests for invariants that earlier fixes protect. Synthetic data, no network.

Each test states one invariant and lets Hypothesis search for a counterexample:

- the request journal never resends a request whose outcome is unknown, and replays
  a completed answer instead of sending it again;
- a chunked checkpoint reads back exactly what was written, whatever text it holds,
  and a smaller rewrite leaves no stale parts behind;
- the analysis selection reads every character of every selected material (no tail
  is dropped) and its fragment references rebuild it exactly;
- draft batches cover every source once, in order, within their bounds;
- a carried-forward seed only cites sources that exist, with the same source text;
- the incremental view drafts exactly the material that was not carried forward;
- combining retained sections never lets a citation point at a missing source;
- one damaged source record (an emoji cut in half) does not reject its whole query.
"""
import json
import socket
import sqlite3
import uuid
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from project_watch.studio import analyze_job, dispatch, section_analysis
from project_watch.studio import incremental_drafting as inc
from project_watch.studio.execution import JobExecution
from project_watch.studio.http import HttpError, Response

# Each example namespaces its own rows, so sharing one isolated store per test is safe.
SHARED = settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
PURE = settings(max_examples=300, deadline=None)


@pytest.fixture
def store(tmp_path, monkeypatch):
    from project_watch.studio.app import create_studio_app

    monkeypatch.setattr(socket, 'create_connection', lambda *a, **k: pytest.fail('network prohibited'))
    monkeypatch.setattr('time.sleep', lambda _s: None)
    pipeline = create_studio_app(tmp_path, start_worker=False).state.studio_pipeline
    project = pipeline.repository.create_project('Synthetic Subject')
    pipeline.store.upsert_project(project.id, {'legal_name': 'Synthetic Subject Ltd'}, consent=True)
    with pipeline.store._connect() as db:
        db.execute("UPDATE studio_jobs SET status='done' WHERE project_id=?", (project.id,))
    return pipeline.store, project.id


def leased(store, pid, kind='analyze'):
    with store._connect() as db:  # one running job at a time; earlier examples' jobs are finished
        db.execute("UPDATE studio_jobs SET status='done' WHERE project_id=? AND status IN ('queued','running')", (pid,))
        db.execute('DELETE FROM studio_provider_backoff')
    store.enqueue(pid, kind, input_version='property:' + uuid.uuid4().hex)
    return JobExecution(store, store.claim())


# --- Request journal -------------------------------------------------------------------

OUTCOMES = st.sampled_from(['answer', 'lost', 'not_sent', 'rate_limited'])
STEPS = st.lists(st.tuples(st.integers(0, 3), OUTCOMES, st.binary(max_size=16)), min_size=1, max_size=12)


@SHARED
@given(steps=STEPS)
def test_journal_never_resends_an_unknown_and_replays_completed_answers(store, steps):
    """For one job, any order of answered, lost, not-sent and rate-limited requests."""
    db_store, pid = store
    work = leased(db_store, pid)
    state = {}  # logical key -> ('answered', body) | 'unknown' | 'retry'
    for index, outcome, body in steps:
        key, sent = f'request-{index}', []

        def transport(outcome=outcome, body=body, sent=sent):
            sent.append(1)
            if outcome == 'lost':
                raise TimeoutError('synthetic lost response')
            if outcome == 'not_sent':
                raise HttpError('connection_not_sent')
            return Response(429 if outcome == 'rate_limited' else 200, {}, body)
        before = state.get(key)
        with db_store._connect() as db:  # backoff is time, not the rule under test: let every step reach the rule
            db.execute('DELETE FROM studio_provider_backoff')
        try:
            response = work.call('model', key, transport, provider='synthetic')
        except dispatch.NotSent as exc:
            assert not sent, 'a request reported as not sent was dispatched'
            assert before == 'unknown' and exc.code == 'unknown_not_resent', (before, exc.code)
            continue
        except (TimeoutError, HttpError):
            assert before != 'unknown' and not isinstance(before, tuple), 'a settled request was sent again'
            assert sent == [1]
            state[key] = 'unknown' if outcome == 'lost' else 'retry'
            continue
        if isinstance(before, tuple):
            assert not sent, 'a completed answer was sent again'
            assert response.body == before[1]
            continue
        assert before != 'unknown', 'an unknown request was resent'
        assert sent == [1]
        state[key] = 'retry' if response.status == 429 else ('answered', body)


# --- Chunked checkpoints -----------------------------------------------------------------

JSON = st.recursive(
    st.none() | st.booleans() | st.integers(-2**53, 2**53) | st.text(max_size=40),
    lambda children: st.lists(children, max_size=4) | st.dictionaries(st.text(max_size=8), children, max_size=4),
    max_leaves=20)


@SHARED
@given(first=JSON, second=JSON, filler=st.integers(0, 3))
def test_chunked_checkpoint_reads_back_exactly_and_shrinks_cleanly(store, first, second, filler):
    db_store, pid = store
    work = leased(db_store, pid)
    big = {'value': first, 'padding': 'x' * (filler * 100_000)}  # spans several parts
    work.checkpoint_chunked('property', big)
    assert work.read_checkpoint('property') == big
    work.checkpoint_chunked('property', second)
    assert work.read_checkpoint('property') == second
    with db_store._connect() as db:
        parts = db.execute("SELECT count(*) FROM studio_job_checkpoints WHERE job_id=? AND stage LIKE 'cpchunk:%'",
                           (work.job['id'],)).fetchone()[0]
    assert parts == max(1, -(-len(json.dumps(second, ensure_ascii=False)) // 100_000))


# --- Selection traversal ---------------------------------------------------------------

# Long parts must be common: fragment boundaries sit at every 4,000 characters.
NOISE = st.text(alphabet=st.sampled_from('ab \n'), max_size=5)
PART = st.builds(lambda head, n, tail: head + 'ab' * n + tail, NOISE,
                 st.sampled_from([0, 0, 1, 1999, 2000, 2001, 4000, 4500]), NOISE)
MATERIAL = st.tuples(st.lists(PART, min_size=1, max_size=3),
                     st.sampled_from(['major', 'notable', 'routine', None]),
                     st.sampled_from(['company', 'policy', 'trial', None]),
                     st.booleans(), st.booleans(), st.integers(1, 28))


def selection_store(materials):
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.executescript('CREATE TABLE studio_item_evidence(evidence_version_id TEXT,item_id TEXT); '
                     'CREATE TABLE studio_items(id TEXT,project_id TEXT,relevant INT,triaged INT,importance TEXT,'
                     'published_at TEXT,collected_at TEXT,category TEXT);')
    for i, (_, importance, category, relevant, triaged, day) in enumerate(materials):
        db.execute('INSERT INTO studio_item_evidence VALUES (?,?)', (f'e{i}', f'i{i}'))
        db.execute('INSERT INTO studio_items VALUES (?,?,?,?,?,?,?,?)',
                   (f'i{i}', 'p', int(relevant), int(triaged), importance, f'2026-11-{day:02}', '', category))

    class Shared:
        def close(self):
            pass

        def __getattr__(self, name):
            return getattr(db, name)
    return SimpleNamespace(_connect=lambda: Shared())


@settings(PURE, max_examples=150)
@given(materials=st.lists(MATERIAL, max_size=8))
def test_selection_reads_every_character_and_its_references_rebuild_it(materials):
    context = dict(id='snapshot', exclusions=[], materials=[
        dict(evidence_version_id=f'e{i}', source_key=f'k{i}', read_scope='full',
             evidence=dict(parts=[dict(text=text) for text in parts]))
        for i, (parts, *_) in enumerate(materials)])
    store = selection_store(materials)
    selected = analyze_job.select(store, 'p', context)
    expected = {f'e{i}' for i, (parts, _, _, relevant, triaged, _) in enumerate(materials)
                if relevant and triaged and any(text.strip() for text in parts)}
    seen = {}
    for material in selected['materials']:
        fragment = material['evidence']['parts'][0]['text']
        assert 0 < len(fragment) <= analyze_job.MAX_CHARS
        seen.setdefault(material['evidence_version_id'], []).append(fragment)
    assert set(seen) == expected
    for eid, fragments in seen.items():
        original = ''.join(part['text'] for part in context['materials'][int(eid[1:])]['evidence']['parts'])
        assert ''.join(fragments) == original, 'a selected material lost part of its text'
    assert selected['coverage']['fragments'] == len(selected['materials'])
    excluded = {e['evidence_version_id'] for e in selected['coverage']['excluded']}
    assert excluded | set(seen) == {m['evidence_version_id'] for m in context['materials']}
    plan = analyze_job._references(selected)
    assert analyze_job.materialize(context, json.loads(json.dumps(plan))) == selected


# --- Draft batches ---------------------------------------------------------------------

@PURE
@given(lengths=st.lists(st.integers(0, 70_000), max_size=40), most=st.integers(1, 90),
       chars=st.integers(1, 70_000))
def test_draft_batches_cover_every_source_once_in_order_within_bounds(lengths, most, chars):
    sources = {f'S{i + 1}': {'text': 'x' * n} for i, n in enumerate(lengths)}
    batches = list(analyze_job.source_batches(sources, {'materials': most, 'chars': chars}))
    assert [code for batch in batches for code in batch] == list(sources)
    for batch in batches:
        assert batch and len(batch) <= most
        assert len(batch) == 1 or sum(len(s['text']) for s in batch.values()) <= chars


# --- Seeds and the incremental view ----------------------------------------------------

SOURCE = st.tuples(st.sampled_from(['e1', 'e2', 'e3', 'e4']), st.sampled_from(['A', 'B', 'C']))
CODE = st.sampled_from(['S1', 'S2', 'S3', 'S4', 'S5', 'X9'])
ITEM = st.fixed_dictionaries({'text': st.text(max_size=6), 'refs': st.lists(CODE, max_size=4)})
RAW = st.fixed_dictionaries({'summary': st.text(max_size=6), 'for': st.lists(ITEM, max_size=4),
                             'against': st.lists(ITEM, max_size=3), 'change_if': st.lists(st.text(max_size=4), max_size=2)},
                            optional={'refs': st.lists(CODE, max_size=3),
                                      'competition_window': st.fixed_dictionaries({'basis': st.text(max_size=4),
                                                                                   'refs': st.lists(CODE, max_size=2)})})


def numbering(pairs):
    return {f'S{i + 1}': {'evidence_version_id': eid, 'text': text} for i, (eid, text) in enumerate(pairs)}


def cited(value):
    if isinstance(value, dict):
        own = [value['refs']] if isinstance(value.get('refs'), list) else []
        return own + [refs for key, child in value.items() if key != 'refs' for refs in cited(child)]
    if isinstance(value, list):
        return [refs for child in value for refs in cited(child)]
    return []


@PURE
@given(raw=RAW, old=st.lists(SOURCE, max_size=5), new=st.lists(SOURCE, max_size=5),
       omitted=st.lists(st.text(max_size=6), max_size=2))
def test_a_renumbered_seed_cites_only_existing_sources_with_the_same_text(raw, old, new, omitted):
    numbered, sources = numbering(old), numbering(new)
    seed, stats = inc.renumber(raw, numbered, sources, omitted)
    identity = {code: (s['evidence_version_id'], s['text']) for code, s in sources.items()}
    for refs in cited(seed):
        assert len(refs) == len(set(refs)) and all(code in sources for code in refs)
    for name in ('for', 'against'):
        assert all(item['refs'] for item in seed[name]), 'a carried item lost every citation but was kept'
        assert not any(item['text'] in omitted for item in seed[name])
        # Each kept item cites exactly the sources it cited before that still exist.
        before = [item for item in raw[name] if item['text'] not in omitted]
        survivors = iter(item for item in before
                         if any(c in numbered and (numbered[c]['evidence_version_id'], numbered[c]['text'])
                                in identity.values() for c in item['refs']))
        for item in seed[name]:
            original = next(survivors)
            expected = {(numbered[c]['evidence_version_id'], numbered[c]['text']) for c in original['refs']
                        if c in numbered} & set(identity.values())
            assert {identity[c] for c in item['refs']} == expected
    assert stats['kept_items'] == sum(len(seed[name]) for name in ('for', 'against'))
    assert seed['summary'] == raw['summary'] and seed['change_if'] == raw['change_if']


@PURE
@given(count=st.integers(0, 30), data=st.data())
def test_the_incremental_view_drafts_exactly_what_was_not_carried(count, data):
    sources = {f'S{i + 1}': {'text': str(i)} for i in range(count)}
    carried = data.draw(st.sets(st.integers(0, max(count - 1, 0)), max_size=count)) if count else set()
    frozen = {'carried': sorted(carried), 'targets': ['chain'], 'seeds': {'chain': {'raw': {}, 'version_id': 'v'}}}
    selected = {'id': 's', 'coverage': {'fragments': count}}
    draft, seed, view = inc.view(frozen, selected, sources)
    assert list(draft) == [code for i, code in enumerate(sources) if i not in carried]
    assert view['coverage']['carried_fragments'] + view['coverage']['new_fragments'] == count
    assert seed == {'chain': {}}


# --- Combined review evidence ----------------------------------------------------------

@PURE
@given(raw=st.dictionaries(st.sampled_from(section_analysis.SECTIONS), RAW, max_size=3),
       retained=st.dictionaries(st.sampled_from(section_analysis.SECTIONS), RAW, max_size=3),
       pairs=st.lists(SOURCE, max_size=5))
def test_combined_review_never_cites_a_missing_source(raw, retained, pairs):
    sources = numbering(pairs)
    assume(all(c in sources for part in raw.values() for refs in cited(part) for c in refs))
    records = {name: {'raw': part, 'numbered': {c: {'text': c} for refs in cited(part) for c in refs}}
               for name, part in retained.items()}
    combined, evidence = section_analysis.combine(raw, sources, records)
    assert set(combined) == set(raw) | set(retained)
    for part in combined.values():
        for refs in cited(part):
            assert all(code in evidence for code in refs)
    for code, value in sources.items():
        assert evidence[code] == value  # retained aliases never shadow this job's sources


# --- Counterexamples Hypothesis found (lone surrogates, malformed seeds) ----------------

# st.text() leaves surrogates out by default; splice them in, often. A provider or a model
# can cut an emoji in half, and json.loads then yields a lone surrogate.
SURROGATES = st.text(alphabet=st.characters(min_codepoint=0xD800, max_codepoint=0xDFFF, exclude_categories=()),
                     min_size=1, max_size=2)
ANY_TEXT = st.builds(lambda head, cut, tail: head + cut + tail, st.text(max_size=5), SURROGATES, st.text(max_size=5))
ANY_JSON = st.recursive(st.none() | st.booleans() | st.integers(-2**53, 2**53) | ANY_TEXT,
                        lambda children: st.lists(children, max_size=4)
                        | st.dictionaries(ANY_TEXT, children, max_size=4), max_leaves=16)


@SHARED
@given(value=ANY_JSON)
def test_a_chunked_checkpoint_with_any_text_reads_back_as_json_would(store, value):
    # Exact, except that a high half directly followed by a low half has one JSON spelling: the
    # character they pair into (as for any JSON writer). Lone halves read back unchanged.
    db_store, pid = store
    work = leased(db_store, pid)
    work.checkpoint_chunked('property', value)
    assert work.read_checkpoint('property') == json.loads(json.dumps(value))


@PURE
@given(pieces=st.lists(ANY_TEXT, min_size=1, max_size=5))
def test_a_streamed_answer_with_emoji_halves_is_received_not_lost(pieces):
    """A provider can send an emoji's two halves in separate events; a lost response would hold the job."""
    import io

    from project_watch.studio.model_stream import read_completion

    events = b''.join(('data: ' + json.dumps({'choices': [{'index': 0, 'delta': {'content': piece},
                                                           'finish_reason': None}]}) + '\n\n').encode()
                      for piece in pieces)
    events += b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
    stream = io.BytesIO(events)
    stream.status, stream.headers = 200, {'content-type': 'text/event-stream'}
    answer = json.loads(read_completion(stream, 1_000_000, lambda _n: None))
    assert answer['choices'][0]['message']['content'] == json.loads(json.dumps(''.join(pieces)))


@settings(SHARED, max_examples=8)  # each example builds a fresh application
@given(title=ANY_TEXT, snippet=ANY_TEXT)
def test_one_damaged_record_does_not_reject_its_whole_query(tmp_path_factory, title, snippet):
    import collection_fixtures
    from test_collection_ingest import trial

    _research, unit, ingest = collection_fixtures.host(tmp_path_factory.mktemp('ingest'))
    damaged = {**trial(), 'title': 'Synthetic ' + title, 'snippet': snippet}
    other = trial(url='https://clinicaltrials.gov/study/NCT00000002')
    other['extra'] = {**other['extra'], 'source_identity': 'clinical:NCT00000002', 'nct_id': 'NCT00000002'}
    result = ingest(unit, [damaged, other])
    assert result['saved_count'] == 2
    from project_watch.studio.collection_ingest import well_formed
    marked = well_formed('Synthetic ' + title)
    assert len(marked) == len('Synthetic ' + title)  # one mark per damaged character, nothing else changed


@PURE
@given(text=st.one_of(st.text(max_size=4), st.lists(st.text(max_size=3), max_size=2),
                      st.dictionaries(st.text(max_size=2), st.text(max_size=2), max_size=1), st.none()))
def test_renumbering_tolerates_a_point_whose_text_is_not_a_string(text):
    sources = {'S1': {'evidence_version_id': 'e', 'text': 't'}}
    seed, _ = inc.renumber({'for': [{'text': text, 'refs': ['S1']}]}, sources, sources, ['omitted'])
    assert seed['for'] == [{'text': text, 'refs': ['S1']}]
