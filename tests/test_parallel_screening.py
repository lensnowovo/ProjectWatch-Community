"""Screening batches of a new job go out together; older jobs keep one batch at a time. Synthetic."""
import re
import threading
import time
from types import SimpleNamespace

import pytest

from project_watch.studio.llm import ModelError
from project_watch.studio.pipeline import TRIAGE_WAVE
from tests.test_studio_triage_split import _setup


class Screener:
    """Answers every item; records how many requests overlap and what each request contained."""
    ready = True

    def __init__(self, fail=None, delay=0.15):
        self.lock, self.active, self.peak, self.requests = threading.Lock(), 0, 0, []
        self.fail, self.delay = fail or {}, delay

    def json(self, system, user, **_kwargs):
        ids, titles = re.findall(r"id=([0-9a-f]+)", user), re.findall(r"标题：(.*)", user)
        with self.lock:
            self.requests.append(tuple(ids))
            number = len(self.requests)
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            time.sleep(self.delay)
            code = self.fail.get(number) or next((c for first, c in self.fail.items() if first == ids[0]), None)
            if code:
                raise ModelError('synthetic', code=code)
            return {"results": [{"id": i, "source_title": t, "source_quote": t, "relevant": True,
                                 "importance": "notable", "summary": "s", "impact": "i"}
                                for i, t in zip(ids, titles, strict=True)]}
        finally:
            with self.lock:
                self.active -= 1


def job(store, project, *, calls=False, width=3):
    saved = {}
    row = dict(store.enqueue(project.id, 'analyze', input_version='collect:batch-a'))
    if calls:
        with store._connect() as db:
            db.execute("INSERT INTO studio_job_calls(job_id,call_key,kind,provider,status,created_at) "
                       "VALUES (?,'k','model','p','completed','2026-12-10')", (row['id'],))
    return SimpleNamespace(job=row, store=store, parallel_width=width, _guard=None,
                           read_checkpoint=saved.get, checkpoint=saved.__setitem__,
                           consecutive_unresolved=lambda: 0), saved


def screen(pipeline, store, project, llm, execution):
    pipeline._execution_state.current = execution
    try:
        pipeline.triage(project.id, llm, store.get_project(project.id), {"competitors": []}, lambda _: None)
    finally:
        pipeline._execution_state.current = None


def test_a_new_jobs_screening_batches_go_out_together(tmp_path):
    """Live profile 2026-12-10: 51 screening batches ran strictly one after another (30 minutes)."""
    store, project, pipeline = _setup(tmp_path, 70)
    execution, saved = job(store, project)
    llm = Screener()
    screen(pipeline, store, project, llm, execution)
    assert saved[TRIAGE_WAVE] == {'width': 3}
    assert llm.peak >= 2 and len(llm.requests) == 4  # 20+20+20 together, then the last 10
    screened = [i for request in llm.requests for i in request]
    assert len(screened) == len(set(screened)) == 70  # every item exactly once
    assert store.untriaged(project.id) == []
    assert all(i['importance'] == 'notable' for i in store.list_items(project_id=project.id, include_dismissed=True))


@pytest.mark.parametrize('calls', [True, False])
def test_a_job_under_way_or_a_retry_of_its_batch_keeps_one_batch_at_a_time(tmp_path, calls):
    store, project, pipeline = _setup(tmp_path, 45)
    if not calls:  # another analysis of the same collection batch already exists
        with store._connect() as db:
            db.execute("INSERT INTO studio_jobs(id,project_id,kind,status,created_at,input_version) "
                       "VALUES ('earlier',?,'analyze','failed','2026-12-09','collect:batch-a')", (project.id,))
    execution, saved = job(store, project, calls=calls)
    llm = Screener(delay=0)
    screen(pipeline, store, project, llm, execution)
    assert saved[TRIAGE_WAVE] == {'width': 1}
    assert llm.peak == 1 and [len(r) for r in llm.requests] == [20, 20, 5]  # the original batches


def test_a_pause_in_one_batch_still_saves_the_answers_of_the_others(tmp_path):
    store, project, pipeline = _setup(tmp_path, 60)
    execution, _ = job(store, project)
    llm = Screener(fail={2: 'project_paused'})
    with pytest.raises(ModelError, match='synthetic'):
        screen(pipeline, store, project, llm, execution)
    assert len(llm.requests) == 3
    assert len(store.untriaged(project.id)) == 20  # only the paused batch waits; its answers were never received


def test_a_cut_off_batch_in_a_wave_stays_unassessed_and_is_not_resent(tmp_path):
    store, project, pipeline = _setup(tmp_path, 60)
    execution, _ = job(store, project)
    llm = Screener(fail={1: 'request_outcome_unknown'})
    screen(pipeline, store, project, llm, execution)
    items = store.list_items(project_id=project.id, include_dismissed=True)
    assert len(llm.requests) == 3 and store.untriaged(project.id) == []
    assert sum('中断' in i['impact'] for i in items) == 20 and sum(i['importance'] == 'notable' for i in items) == 40


class StopsOnce(Screener):
    """The second request of the first wave hands the job back (a stop or time slice) before sending."""

    def __init__(self, stop_at, **kwargs):
        super().__init__(**kwargs)
        self.stop_at = stop_at

    def json(self, system, user, **kwargs):
        if self.stop_at is not None and len(self.requests) + 1 == self.stop_at:
            from project_watch.studio.execution import JobYield
            ids = tuple(re.findall(r"id=([0-9a-f]+)", user))
            with self.lock:
                self.requests.append(('YIELD', ids))
            self.stop_at = None
            raise JobYield()
        return super().json(system, user, **kwargs)


def test_a_wave_cut_short_saves_the_answers_and_resumes_with_the_same_batches(tmp_path):
    from project_watch.studio.execution import JobYield
    store, project, pipeline = _setup(tmp_path, 60)
    execution, _ = job(store, project)
    llm = StopsOnce(stop_at=2, delay=0.05)
    with pytest.raises(JobYield):
        screen(pipeline, store, project, llm, execution)
    assert len(store.untriaged(project.id)) == 20  # the two answered batches were saved
    yielded = next(ids for request in llm.requests if request[0] == 'YIELD' for ids in [request[1]])
    store.add_items(project.id, 'company', [{"key": "late", "title": "光启视界新闻 late", "url": "https://n.example/late",
                                            "source": "示例", "snippet": "", "published_at": None}])
    screen(pipeline, store, project, llm, execution)
    assert llm.requests[3] == yielded  # the frozen batch exactly, not mixed with the new item
    assert store.untriaged(project.id) == [] and len(llm.requests) == 5


def test_two_unanswered_batches_in_one_wave_hold_the_round_and_resume_as_themselves(tmp_path):
    store, project, pipeline = _setup(tmp_path, 60)
    execution, _ = job(store, project)
    queue = [row['id'] for row in store.untriaged(project.id, limit=60)]
    # By batch, not by arrival order: the first two batches of the wave get no answer.
    llm = Screener(fail={queue[0]: 'request_outcome_unknown', queue[20]: 'request_outcome_unknown'})
    with pytest.raises(ModelError):
        screen(pipeline, store, project, llm, execution)
    items = store.list_items(project_id=project.id, include_dismissed=True)
    assert sum('中断' in i['impact'] for i in items) == 20  # the first is kept unassessed
    assert sum(i['importance'] == 'notable' for i in items) == 20  # the answered batch is saved
    held = tuple(queue[20:40])
    assert held in llm.requests and set(held) == {i['id'] for i in store.untriaged(project.id)}
    llm.fail = {}
    screen(pipeline, store, project, llm, execution)
    assert llm.requests[3] == held and store.untriaged(project.id) == []  # resent as itself, alone


def test_after_a_held_request_the_wave_still_goes_out_together(tmp_path, monkeypatch):
    """Live 2026-12-11: after one network drop, every later wave sent its first batch alone (1.6 in flight, not 3)."""
    from project_watch.studio import parallel_steps
    store, project, pipeline = _setup(tmp_path, 40)
    execution, _ = job(store, project)
    monkeypatch.setattr(parallel_steps, 'unresolved', lambda _execution: True)  # this job holds a request
    queue = [row['id'] for row in store.untriaged(project.id, limit=40)]
    # The held batch is refused before it is sent (nothing paid); the others are answered and saved.
    llm = Screener(fail={queue[0]: 'unknown_not_resent'})
    screen(pipeline, store, project, llm, execution)
    assert llm.peak == 2  # both batches at once; the first was not sent alone
    items = store.list_items(project_id=project.id, include_dismissed=True)
    assert store.untriaged(project.id) == [] and sum(i['importance'] == 'notable' for i in items) == 20
    assert sum('中断' in i['impact'] for i in items) == 20
