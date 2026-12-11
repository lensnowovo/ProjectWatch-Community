"""Evidence-reviewed section versions; one bad section cannot erase another."""
import json
from contextlib import closing
from copy import deepcopy

from project_watch.studio import judgment_review as review
from project_watch.studio import material_snapshot
from project_watch.studio.llm import ModelError
from project_watch.studio.step_outcomes import ISOLATABLE
from project_watch.studio.store import digest, now

SECTIONS = ('position', 'technology', 'industry', 'operations', 'chain')
PREFIX = 'snapshot-section:'
UNKNOWN_ERRORS = frozenset({'request_outcome_unknown', 'model_timeout', 'unknown_not_resent', 'request_in_flight'})
POSITION_SUPPORT = """\nposition_company 是正在跟踪的公司。为 position.for.N.text 返回 company_milestone 布尔值。
只在原文直接证明该公司某个具名产品或项目已达到具体节点时填 true，例如公开演示、注册获批、具体项目交付。
融资、上市、行业规模、别的产品的市场份额或其他公司的成果，不能作为本产品的阶段依据。
为 position.against.N.text 返回 like_for_like 布尔值。只在原文直接覆盖双方，且产品用途、指标、单位、
期间和验证条件相同时填 true；同一有明确口径的里程碑也可比较。原型对营收、子市场份额对产品进展均填 false。"""
POSITION_SCHEMA = """\n位置复核必须返回 JSON。下面两个 check 展示各自的完整字段。实际 field 必须用输入给定的编号，
field_paths 指明它属于 position.for 或 position.against。每个 for 项填独立的 company_milestone 布尔字段，
每个 against 项填独立的 like_for_like 布尔字段，成立填 true，否则填 false。reason 只写解释，不能代替布尔字段。
{"checks":[{"field":"F1","status":"supported","inference":"direct","company_milestone":true,
"reason":"原文明确记录本公司产品获批","evidence":[{"ref":"S1","quote_id":"Q1"}]},
{"field":"F2","status":"insufficient","inference":"related","like_for_like":false,
"reason":"两边验证场景不同","evidence":[]}]}"""


# Frozen per job (analyze_job.freeze_summary_policy): a summary that fails review is
# withheld and the reviewed section is published without it, instead of rejecting it.
SUMMARY_POLICY = 'analyze_summary_policy_v1'
WITHHELD_NOTE = '总结句未通过证据核查，本栏只列出已核实的依据。'


def withholds_summary(execution):
    return bool((execution.read_checkpoint(SUMMARY_POLICY) or {}).get('withhold'))


def _summary_issue(name, issue):
    if not isinstance(issue, dict):
        return False
    return (issue.get('fields') or [issue.get('field')]) == [name + '.summary']


def _hold_summary(name, issues, withhold):
    """Split the issues that name only this section's summary, when the job withholds it."""
    if not withhold:
        return issues, []
    held = [i for i in issues if _summary_issue(name, i)]
    return [i for i in issues if not _summary_issue(name, i)], held


def _withhold(trimmed, outcome, held):
    """The rest of the section stands on its reviewed items; only the summary is left out."""
    if not held or trimmed is None:
        return
    trimmed['summary'] = ''
    trimmed['confidence'] = 'low'
    reason = '；'.join(str(i.get('reason') or i.get('code')) for i in held)
    outcome['summary_withheld'] = '；'.join(filter(None, [outcome.get('summary_withheld'), reason]))[:600]


def _isolated(execution):
    return (execution.read_checkpoint('analysis_review_sources_v1') or {}).get('version', 1) >= 3


def blocked_outcome(exc):
    code = 'request_outcome_unknown' if exc.code in UNKNOWN_ERRORS else exc.code
    return dict(status='blocked', issues=[code])
# Classification labels are judgments, not quotable facts; the consistency review covers them.
LABELS = frozenset({'verdict', 'confidence', 'maturity', 'consensus'})
# Validated against the section itself (a peer must be a listed competitor), not against a quote.
STRUCTURAL = frozenset({'peer'})
# A window is one number plus the sentence that justifies it: an unsupported basis drops the
# whole value instead of failing the section that carries it.
WINDOWS = frozenset({'competition_window'})
# General industry outline (chain.outline): stated as AI industry knowledge, never quote-checked.
OUTLINE = 'outline'
# A one-line label naming the section's subject (technology.route): unsupported, it is left out and
# the section stands on its verified points. A live round lost a whole technology judgment, with its
# verified papers and trial items, because "AI-driven small molecule and cyclic peptide design" had
# no verbatim source.
DROPPABLE = frozenset({'route'})
# Review protocol from which DROPPABLE applies; jobs frozen earlier keep blocking on the route.
DROPPABLE_VERSION = 9


def _reviewed(path: str) -> bool:
    parts = path.split('.')
    return parts[-1] not in LABELS and parts[-1] not in STRUCTURAL and OUTLINE not in parts
# Evidence lists: each item stands on its own refs and can be dropped without the section.
ITEMS = frozenset({'for', 'against', 'academic', 'industry', 'risks', 'drivers', 'headwinds', 'peers', 'change_if', 'gaps',
                   'competition_signals'})


def _item(path):
    parts = path.split('.')
    return (parts[1], int(parts[2])) if len(parts) >= 3 and parts[1] in ITEMS and parts[2].isdigit() else None


def _window(path):
    parts = path.split('.')
    return parts[1] if len(parts) >= 2 and parts[1] in WINDOWS else None


def _inherent(conflict):
    """Supporting and opposing evidence of one section are expected to differ."""
    paths = conflict.get('fields') or []
    lists = {p.split('.')[1] for p in paths if len(p.split('.')) > 1}
    return len({p.split('.')[0] for p in paths}) == 1 and lists == {'for', 'against'}


def _droppable(path):
    parts = path.split('.')
    return len(parts) == 2 and parts[1] in DROPPABLE


def trim(part, issues, *, keep_blocked=False, drop_labels=False):
    """Drop the list items an issue names, and an unsupported route label; any issue on the summary
    blocks the section."""
    drop, windows, labels, blocking = set(), set(), set(), []
    for issue in issues:
        paths = issue.get('fields') or [issue.get('field')] if isinstance(issue, dict) else [None]
        for path in paths:
            if not isinstance(path, str):
                blocking.append(issue)
            elif _item(path):
                drop.add(_item(path))
            elif _window(path):
                # Losing the basis loses the number with it; the section stands on its evidence.
                windows.add(_window(path))
            elif drop_labels and _droppable(path) and isinstance(issue, dict) and issue.get('code') == 'evidence_insufficient':
                # Unsupported only; a contradicted route still blocks the section.
                labels.add(path.split('.')[1])
            elif _reviewed(path):
                blocking.append(issue)
    if blocking and not keep_blocked:
        return None, [], blocking
    trimmed, dropped = deepcopy(part), []
    for key in {k for k, _ in drop}:
        values = trimmed.get(key) or []
        dropped.extend((v.get('text') or v.get('event') or v.get('peer')) if isinstance(v, dict) else v
                       for i, v in enumerate(values) if (key, i) in drop)
        trimmed[key] = [v for i, v in enumerate(values) if (key, i) not in drop]
    for key in windows:
        basis = (trimmed.pop(key, None) or {}).get('basis')
        if basis:
            dropped.append(basis)
    for key in labels:
        if trimmed.get(key):
            dropped.append(trimmed[key])
            trimmed[key] = ''
    if dropped:
        trimmed['confidence'] = 'low'
    return trimmed, dropped, blocking


def normalization_problem(generator, name, part, sources):
    """A guard-produced placeholder is not a completed, supported summary."""
    full = generator.normalize({name: part}, sources)
    checks = [c for c in (*full.get('consistency_checks', ()), *full.get('qualifier_checks', ()))
              if str(c.get('path', '')) == name + '.summary'
              and c.get('action') in ('omitted', 'uncertain', 'neutralized')]
    if full[name].get('summary') and not checks:
        return None
    return '；'.join(str(c.get('reason') or '') for c in checks) or '总结句含未能核实的表述'


def _review(reviewer, system, payload):
    try:
        return dict(response=reviewer(system, payload))
    except ModelError as exc:
        if exc.code not in ('model_output_invalid_shape', 'model_output_invalid_json', 'model_output_truncated'):
            raise
        return dict(response=None, error=exc.code)


def numbered(context):
    result = {}
    for material in context['materials']:
        evidence = material['evidence']
        text = ''.join(part['text'] for part in evidence['parts'])
        try:
            meta = json.loads(text)
            meta = meta if isinstance(meta, dict) else {}
        except ValueError:
            meta = {}
        meta = evidence.get('source_metadata') or meta
        # Collection proves provenance, not that a source is company news.
        code = 'S' + str(len(result) + 1)
        result[code] = dict(kind='public', text=text, context=text,
            title=meta.get('title') or material['source_key'], url=meta.get('url', ''),
            source=meta.get('source', ''), date=meta.get('published_at') or '',
            evidence_version_id=material['evidence_version_id'], read_scope=material['read_scope'])
    return result


def _refs(value, sources):
    found = set()
    if isinstance(value, dict):
        for key, child in value.items():
            if key == 'refs':
                if not isinstance(child, list) or any(not isinstance(c, str) or c not in sources for c in child):
                    raise ValueError('invalid section reference')
                found.update(child)
            else:
                found.update(_refs(child, sources))
    elif isinstance(value, list):
        for child in value:
            found.update(_refs(child, sources))
    elif value is not None and not isinstance(value, str):
        raise ValueError('invalid section field type')
    return found


def _review_key(batch):
    return 'section-review:' + digest([review.VERSION, batch])[:40]


def _send_review(execution, reviewer, guard, batch, position, *, guarded=False, failed=None):
    """The saved answer to one review batch, sending it once if there is none yet."""
    if not guarded:
        guard()
    key = _review_key(batch)
    if failed and key in failed:
        raise failed[key]  # it already failed while prefetched: the same outcome, not a second request
    saved = execution.read_checkpoint(key)
    if saved is None:
        system = review.CONSISTENCY_SYSTEM if batch['phase'] == 'consistency' else review.SYSTEM
        if position and batch['phase'] == 'fields':
            system += POSITION_SUPPORT
            if batch.get('position_review_schema') == 2:
                system += POSITION_SCHEMA
        saved = _review(reviewer, system, batch)
        execution.checkpoint_chunked(key, saved)
    return key, saved


def _checked(execution, reviewer, guard, batch, refs, sources, *, split=True, supporting=None, position_proofs=None,
             failed=None):
    """Issues and receipts for one review batch. A malformed reply is reviewed once more in
    two halves (new, smaller requests); a half still malformed marks its own fields."""
    guard()
    structured_position = batch.get('position_review_schema') == 2
    key, saved = _send_review(execution, reviewer, guard, batch, position_proofs is not None, guarded=True,
                              failed=failed)
    try:
        if saved.get('response') is None:
            raise ValueError(saved.get('error') or 'review_unavailable')
        if batch['phase'] == 'consistency':
            found = [c for c in review.validate_consistency(saved['response'], batch) if not _inherent(c)]
        else:
            found = review.validate_review(saved['response'], batch)
            flagged = {issue['field'] for issue in found}
            for check in saved['response'].get('checks', []):
                field = check['field']
                quoted = {witness['ref'] for witness in check.get('evidence', []) if witness.get('ref') in sources}
                refs.update(quoted)
                item = _item(field) if position_proofs is not None else None
                if item and item[0] in ('for', 'against'):
                    group, index = item
                    marker = 'company_milestone' if group == 'for' else 'like_for_like'
                    missing_marker = structured_position and type(check.get(marker)) is not bool
                    direct = not structured_position or check.get('inference') == 'direct'
                    if (field not in flagged and check['status'] == 'supported' and check.get(marker) is True
                            and direct and quoted and field.endswith('.text')):
                        row = batch['analysis']['position'][group][index]
                        position_proofs[digest([group, row])] = sorted(quoted)
                    elif field not in flagged or not structured_position:
                        found.append(dict(field=field, code='evidence_insufficient',
                                          reason=(f'position review missing boolean {marker}' if missing_marker else
                                                  'position item has no verified milestone or like-for-like comparison')))
                # Sources that verified a scalar field (route, summary, headline): list
                # items carry their own refs, and a support claim validation rejected
                # (unquoted or partial) supports nothing.
                if (supporting is not None and check.get('status') == 'supported'
                        and check.get('field') not in flagged and _item(str(check.get('field'))) is None):
                    supporting.update(quoted)
        return found, [key]
    except ValueError:
        fields = list(batch['fields'])
        if split and batch['phase'] == 'fields' and len(fields) > 1:
            half = len(fields) // 2
            issues, receipts = [], [key]
            for chunk in (fields[:half], fields[half:]):
                sub = {**batch, 'fields': {path: batch['fields'][path] for path in chunk}}
                found, keys = _checked(execution, reviewer, guard, sub, refs, sources, split=False,
                                       supporting=supporting, position_proofs=position_proofs)
                issues.extend(found)
                receipts.extend(keys)
            return issues, receipts
        return [dict(code='invalid_review', field=fields[0] if len(fields) == 1 else None, fields=fields)], [key]


def _sanitize(part, sources):
    """Drop cited codes that do not exist, and the items left with none.

    A single invented code used to reject the whole section. Here it costs the item that
    named it: everything else in the section was cited from material that exists.
    """
    if not isinstance(part, dict):
        return part, 0
    cleaned, lost = deepcopy(part), 0
    for key in ITEMS & set(cleaned):
        values = cleaned.get(key)
        if not isinstance(values, list):
            continue
        kept = []
        for value in values:
            if not isinstance(value, dict) or 'refs' not in value:
                kept.append(value)
                continue
            codes = [c for c in value.get('refs') or [] if isinstance(c, str) and c in sources]
            if len(codes) != len(value.get('refs') or []):
                lost += 1
            if not codes:
                continue  # an uncited item is not evidence for anything
            kept.append({**value, 'refs': codes})
        cleaned[key] = kept
    return cleaned, lost


def _section_input(name, part, sources, protocol):
    """One section's sanitized draft, cited codes, support-review batches and position proofs."""
    frozen_version = protocol.get('version', 1)
    part, _uncited = _sanitize(part, sources)
    position_proofs = {} if name == 'position' and frozen_version >= 6 else None
    if position_proofs is not None:
        part.update(summary='', verdict='unclear', confidence='low')
    if name == 'position' and frozen_version >= 7 and 'competition_window' in part:
        window = part.pop('competition_window')
        # Only the qualitative basis can be published. An unsupported or
        # malformed optional estimate must not block the cited points.
        if isinstance(window, dict) and isinstance(basis := window.get('basis'), str) and basis.strip():
            part['competition_window'] = {'basis': basis}
    refs = _refs(part, sources)
    if not refs:
        raise ValueError('section has no evidence')
    payload = review.review_input({name: part}, {'numbered': sources})
    payload['fields'] = {path: text for path, text in payload['fields'].items() if _reviewed(path)}
    if position_proofs is not None:
        payload['position_company'] = protocol.get('position_company', {})
        if frozen_version >= 8:
            payload['position_review_schema'] = 2
        payload['bound_evidence'] = {
            path: part[group][index]['refs']
            for path in payload['fields'] if (item := _item(path))
            for group, index in (item,) if group in ('for', 'against') and path.endswith('.text')
        }
    return part, refs, review.review_batches(payload), position_proofs


def _prefetch_reviews(execution, raw, sources, retained, reviewer, guard, protocol):
    """Send every section's first support-review requests together, the job's width at a time.

    The reviews are independent: each has its own content-keyed checkpoint and journal
    row, so the order they go out in changes no request and an unknown one is still held.
    The section-by-section pass that follows reads these saved answers; it sends only
    what a malformed answer needs (the two halves) and what failed here. A failure here
    is left for that pass to meet again from the journal, so one section's problem keeps
    blocking only that section. Stops, pauses and lost leases still end the job.
    """
    from project_watch.studio import parallel_steps

    failed, queues, seen = {}, [], set()
    for name in SECTIONS:
        part = raw.get(name)
        if not isinstance(part, dict) or not part:
            continue
        if execution.read_checkpoint('section-unit-v3:' + digest([name, part, sources, retained])[:40]) is not None:
            continue
        try:
            _, _, batches, position_proofs = _section_input(name, deepcopy(part), sources, protocol)
        except (ValueError, TypeError, KeyError):
            continue
        queue = []
        for batch in batches:
            key = _review_key(batch)
            if key not in seen and execution.read_checkpoint(key) is None:
                seen.add(key)
                queue.append((name, batch, position_proofs is not None))
        if queue:
            queues.append(queue)
    # Round-robin, so every section's first request goes out early.
    pending = [item for row in range(max(map(len, queues), default=0)) for queue in queues for item in queue[row:row + 1]]
    if len(pending) < 2:
        return failed
    blocked = set()

    def task(name, batch, position):
        def send():
            if name in blocked:
                return  # the section pass stops at its failed batch: its later batches are not paid for
            try:
                _send_review(execution, reviewer, guard, batch, position)
            except ModelError as exc:
                if exc.code not in ISOLATABLE | UNKNOWN_ERRORS:
                    raise  # a pause, backoff or account error stops new requests, as before
                blocked.add(name)
                failed[_review_key(batch)] = exc  # the section pass blocks on it; never resent
        return send
    # No first-request-alone step: a held request is refused before it is sent (nothing paid),
    # and every other answer is checkpointed and read by the section pass. Waiting on the first
    # only serialised the reviews of any job that had met one network drop (live, 2026-12-10).
    parallel_steps.run(execution, [task(*item) for item in pending],
                       limit=parallel_steps.width(execution, parallel_steps.WAVE_DEFAULT), cautious=False)
    return failed


def evaluate(execution, raw, sources, reviewer, guard, retained=None):
    """Review fixed fields and cross-section dependencies; unsupported items are dropped.

    raw is updated in place with the trimmed sections that publish() will use.
    """
    outcomes, valid = {}, {}
    isolated = _isolated(execution)
    withhold = withholds_summary(execution)
    counter_signature = None
    protocol = execution.read_checkpoint('analysis_review_sources_v1') or {}
    frozen_version = protocol.get('version', 1)
    if isolated:
        from project_watch.studio import review_source_traversal as traversal
        contract = [frozen_version, review.VERSION, traversal.PROTOCOL,
                    traversal.COUNTER_SYSTEM + traversal.METRIC_SCOPE]
        if frozen_version >= 4:
            contract.append(getattr(reviewer, 'contract', ''))
        if traversal.relevant_scope(execution):
            contract.append([traversal.SCOPE, traversal.SCOPE_CHARS, traversal.FIELD_CHARS, traversal.PER_FIELD])
        counter_signature = digest(contract)
        # Freeze before any provider work. A changed contract cannot turn an old
        # successful/uncertain review into a fresh request under a different key.
        scope = digest([raw, sources, retained])[:32]
        meta_key = 'section-counter-meta-v3:' + scope
        frozen = execution.read_checkpoint(meta_key)
        if frozen is None:
            execution.checkpoint_chunked(meta_key, {'signature': counter_signature})
        elif frozen.get('signature') != counter_signature:
            raise RuntimeError('analysis counterevidence contract changed; existing results retained')
    counter = {'issues': [], 'receipts': []}
    if hasattr(reviewer, 'prepare') and not isolated:
        combined, evidence = combine(raw, sources, retained)
        payload = review.review_input(combined, {'numbered': evidence})
        payload['fields'] = {path: text for path, text in payload['fields'].items() if _reviewed(path)}
        counter = reviewer.prepare(payload)
    failed = _prefetch_reviews(execution, raw, sources, retained, reviewer, guard, protocol) if isolated else {}
    for name in SECTIONS:
        part = raw.get(name)
        if not isinstance(part, dict) or not part:
            outcomes[name] = dict(status='missing', issues=['section_missing'])
            continue
        unit_key = 'section-unit-v3:' + digest([name, part, sources, retained])[:40]
        unit = execution.read_checkpoint(unit_key) if isolated else None
        if unit is not None:
            outcomes[name] = unit['outcome']
            if unit.get('raw') is not None:
                valid[name] = raw[name] = unit['raw']
            continue
        try:
            part, refs, batches, position_proofs = _section_input(name, part, sources, protocol)
        except (ValueError, TypeError, KeyError):
            outcomes[name] = dict(status='rejected', issues=['invalid_section_or_reference'])
            continue
        if isolated:
            counter = {'issues': [], 'receipts': []}
        issues = [issue for issue in counter['issues'] if issue['field'].split('.')[0] == name]
        receipts = list(counter['receipts'])
        supporting = set()
        try:
            for batch in batches:
                found, keys = _checked(execution, reviewer, guard, batch, refs, sources, supporting=supporting,
                                       position_proofs=position_proofs, failed=failed)
                issues.extend(found)
                receipts.extend(keys)
        except ModelError as exc:
            if exc.code not in (ISOLATABLE | UNKNOWN_ERRORS if isolated else UNKNOWN_ERRORS):
                raise
            outcomes[name] = blocked_outcome(exc)
            if isolated:
                execution.checkpoint_chunked(unit_key, dict(outcome=outcomes[name], raw=None))
            continue
        kept, held = _hold_summary(name, issues, withhold)
        trimmed, dropped, blocking = trim(part, kept, drop_labels=frozen_version >= DROPPABLE_VERSION)
        if trimmed is not None and not _refs(trimmed, sources):
            trimmed, blocking = None, [dict(code='section_without_supported_items', field=name)]
        outcomes[name] = dict(status='approved' if trimmed is not None else 'rejected', issues=issues,
                              refs=sorted(_refs(trimmed, sources) if trimmed is not None else refs),
                              review_receipts=receipts, dropped=dropped, blocking=blocking)
        if frozen_version >= 5:
            # Only v5 jobs use it; older jobs keep their original outcome (and publication identity).
            outcomes[name]['supporting_refs'] = sorted(supporting)
        if position_proofs is not None:
            outcomes[name]['position_proofs'] = position_proofs
        _withhold(trimmed, outcomes[name], held)
        if trimmed is None:
            basis, removed, _ = trim(part, issues, keep_blocked=True, drop_labels=frozen_version >= DROPPABLE_VERSION)
            outcomes[name].update(repair_basis=basis, dropped=removed)
        if trimmed is not None:
            valid[name] = raw[name] = trimmed
        if isolated:
            execution.checkpoint_chunked(unit_key, dict(outcome=outcomes[name], raw=trimmed))
            from project_watch.studio.review_source_traversal import safe_yield
            safe_yield(execution)
    if isolated and valid and hasattr(reviewer, 'prepare'):
        # Direct support is independent; the complete counterevidence traversal
        # is shared. An uncertain shared request blocks every dependent section.
        # Use the supported drafts consistently so field identities match trim().
        _, counter_sources = combine({}, sources, retained)
        payload = review.review_input(valid, {'numbered': counter_sources})
        payload['fields'] = {path: text for path, text in payload['fields'].items() if _reviewed(path)}
        key = 'section-counter-v3:' + digest([counter_signature, payload])[:40]
        guard()
        counter = execution.read_checkpoint(key)
        if counter is None:
            try:
                counter = reviewer.prepare(payload)
            except ModelError as exc:
                if exc.code not in ISOLATABLE | UNKNOWN_ERRORS:
                    raise
                counter = {'blocked_code': exc.code}
            execution.checkpoint_chunked(key, counter)
        if counter.get('blocked_code'):
            for name in valid:
                outcomes[name] = blocked_outcome(ModelError('shared counter unavailable', code=counter['blocked_code']))
            return outcomes
        for name in list(valid):
            found = [issue for issue in counter['issues'] if issue['field'].split('.')[0] == name]
            candidate = valid[name]
            kept, held = _hold_summary(name, found, withhold)
            trimmed, dropped, blocking = trim(candidate, kept, drop_labels=frozen_version >= DROPPABLE_VERSION)
            outcome = outcomes[name]
            outcome['issues'] = outcome['issues'] + found
            outcome['review_receipts'] = outcome['review_receipts'] + list(counter['receipts'])
            outcome['dropped'] = outcome['dropped'] + dropped
            if trimmed is None or not _refs(trimmed, sources):
                outcome.update(status='rejected', blocking=blocking or [dict(code='section_without_supported_items', field=name)])
                basis, _, _ = trim(candidate, found, keep_blocked=True, drop_labels=frozen_version >= DROPPABLE_VERSION)
                outcome['repair_basis'] = basis
                del valid[name]
            else:
                _withhold(trimmed, outcome, held)
                raw[name] = valid[name] = trimmed
                outcome['refs'] = sorted(_refs(trimmed, sources))
    combined, evidence = combine(valid, sources, retained)
    if valid and len(combined) > 1:
        payload = {**review.review_input(combined, {'numbered': evidence}), 'phase': 'consistency'}
        key = 'section-consistency:' + digest([review.VERSION, payload])[:40]
        guard()
        saved = execution.read_checkpoint(key)
        if saved is None:
            try:
                saved = _review(reviewer, review.CONSISTENCY_SYSTEM, payload)
            except ModelError as exc:
                if not isolated or exc.code not in ISOLATABLE | UNKNOWN_ERRORS:
                    raise
                # Every new candidate in this combined review depends on its
                # completion. Keep old publications; do not publish unchecked peers.
                saved = dict(response=None, blocked_code=exc.code)
            execution.checkpoint_chunked(key, saved)
        if saved.get('blocked_code'):
            for name in valid:
                code = saved['blocked_code']
                outcomes[name] = dict(status='blocked', issues=[
                    'request_outcome_unknown' if code in UNKNOWN_ERRORS else code])
            guard()
            return outcomes
        try:
            conflicts = [c for c in review.validate_consistency(saved['response'], payload) if not _inherent(c)]
        except ValueError:
            conflicts = None
        if conflicts is None:
            for name in valid:
                outcomes[name].update(status='rejected', issues=[dict(code='invalid_consistency_review')])
        for name in list(valid) if conflicts else []:
            mine = [dict(c, fields=[p for p in c['fields'] if p.split('.')[0] == name]) for c in conflicts
                    if any(p.split('.')[0] == name for p in c['fields'])]
            if not mine:
                continue
            kept, held = _hold_summary(name, mine, withhold)
            trimmed, dropped, blocking = trim(valid[name], kept, drop_labels=frozen_version >= DROPPABLE_VERSION)
            if trimmed is None or not _refs(trimmed, sources):
                outcomes[name].update(status='rejected', issues=outcomes[name]['issues'] + mine, blocking=blocking or mine)
                basis, removed, _ = trim(valid[name], mine, keep_blocked=True, drop_labels=frozen_version >= DROPPABLE_VERSION)
                outcomes[name].update(repair_basis=basis, dropped=outcomes[name]['dropped'] + removed)
                continue
            _withhold(trimmed, outcomes[name], held)
            raw[name] = valid[name] = trimmed
            outcomes[name].update(refs=sorted(_refs(trimmed, sources)), dropped=outcomes[name]['dropped'] + dropped,
                                  issues=outcomes[name]['issues'] + mine)
    if 'position' in valid:
        position = outcomes['position']
        if position['status'] == 'approved' and (proofs := position.pop('position_proofs', None)) is not None:
            part = valid['position']
            for group in ('for', 'against'):
                part[group] = [{**row, 'refs': verified} for row in part.get(group) or ()
                               if (verified := proofs.get(digest([group, row])))]
            anchors = part['against'] or part['for']
            if anchors:
                lead = anchors[0]
                part['summary'] = lead['text']
                position.update(position_scope='peer_evidence_scope', summary_refs=lead['refs'])
            else:
                position['summary_withheld'] = '本轮补充了竞品动态，暂无可用的阶段依据或对照。'
            position['refs'] = sorted(_refs(part, sources))
    guard()
    return outcomes


def combine(raw, sources, retained=None):
    combined, evidence = deepcopy(raw), dict(sources)
    for name, record in (retained or {}).items():
        if name in combined:
            continue
        aliases = {ref: 'retained_' + name + '_' + ref for ref in record['numbered']}
        def remap(value, aliases=aliases):
            if isinstance(value, dict):
                return {key: [aliases[ref] for ref in child] if key == 'refs' else remap(child)
                        for key, child in value.items()}
            return [remap(child) for child in value] if isinstance(value, list) else value
        combined[name] = remap(record['raw'])
        evidence.update({aliases[ref]: value for ref, value in record['numbered'].items()})
    return combined, evidence


def retained_sections(store, pid, context):
    """Only the frozen baseline, with its original permitted evidence and date."""
    result = {}
    with closing(store._connect()) as db:
        for key, version in context['baseline_analysis'].items():
            if not key.startswith(PREFIX):
                continue
            row = db.execute('SELECT record FROM studio_insight_versions WHERE project_id=? AND id=?', (pid, version)).fetchone()
            if not row:
                continue
            record = json.loads(row[0])
            try:
                for eid in record['evidence_ids']:
                    material_snapshot._permitted(db, pid, eid)
            except ValueError:
                continue
            if (store.evidence.dependencies.get(pid, key) or {}).get('status') == 'current':
                result[record['section']] = record
    return result


def _reviewed_head_of_this_job(execution, pid, name):
    with closing(execution.store._connect()) as db:
        row = db.execute('SELECT v.record FROM studio_insight_heads h JOIN studio_insight_versions v '
                         'ON v.id=h.version_id WHERE h.project_id=? AND h.artifact_key=?',
                         (pid, PREFIX + name)).fetchone()
    if not row:
        return False
    record = json.loads(row[0])
    return record.get('job_id') == execution.job['id'] and bool((record.get('analysis') or {}).get('summary'))


def publish(pipeline, execution, context, raw, sources, outcomes, guard, *, targets=SECTIONS, traversal=None):
    """Publish only independently approved sections, preserving prior heads.

    ``traversal`` records which drafted prefix the candidate reflects (not part of the
    version's identity); a later incremental round reads only material beyond it.
    """
    pid = execution.job['project_id']
    generator = pipeline.insight_generator
    accepted = {}
    for name, result in outcomes.items():
        if result['status'] != 'approved':
            continue
        try:
            withhold = withholds_summary(execution)
            part = raw[name]
            problem = ((execution.read_checkpoint('analysis_review_sources_v1') or {}).get('version', 1) >= 2
                       and normalization_problem(generator, name, part, sources))
            if problem and not withhold:
                raise ValueError('section summary replaced by normalization guard')
            full = generator.normalize({name: part}, sources)
            normalized = full[name]
            if withhold and (problem or not normalized.get('summary')):
                # A guard placeholder or a blank summary is not a conclusion: publish the
                # cited, reviewed points and say plainly that the summary was left out.
                # Peer names and change conditions carry no source of their own.
                if not any(isinstance(p, dict) and p.get('refs') for k in ITEMS - {'gaps'}
                           for p in normalized.get(k) or ()):
                    raise ValueError('section has no reviewed items to publish without a summary')
                if _reviewed_head_of_this_job(execution, pid, name):
                    # Keep the earlier draft of this job whose conclusion passed review.
                    result['kept_earlier'] = True
                    continue
                normalized['summary'] = ''
                normalized['confidence'] = 'low'
                # The labels are the unverified judgment the summary stated.
                for label in ('verdict', 'maturity', 'consensus'):
                    if label in normalized:
                        normalized[label] = 'unclear'
                normalized['gaps'] = [WITHHELD_NOTE, *[g for g in normalized.get('gaps') or [] if g != WITHHELD_NOTE]]
                if not result.get('summary_withheld'):
                    result['summary_withheld'] = problem or 'summary_blank_after_normalization'
            if not normalized.get('summary') and not withhold:
                raise ValueError('section has no supported summary')
            if (context.get('scope') != 'internal' and (execution.read_checkpoint('analyze_protocol_v2') or {}).get('dated_claims')
                    and review.has_unanchored_time(normalized)):
                result.update(status='rejected', issues=['unanchored_time_claim'])
                continue
            if name == 'position' and result.get('position_scope') == 'peer_evidence_scope' and normalized.get('summary'):
                normalized.update(verdict='unclear', state='judged', verdict_source='policy')
                normalized['reason_codes'] = [*normalized.get('reason_codes', []), 'peer_evidence_scope']
                normalized['summary_refs'] = [
                    {'code': ref, 'kind': 'public', 'label': '公开依据',
                     'text': sources[ref]['title'], 'url': sources[ref]['url'], 'date': sources[ref]['date'],
                     'source': sources[ref]['source']}
                    for ref in result['summary_refs']]
                normalized['evidence_counts']['sources'] = len({sources[ref]['evidence_version_id'] for ref in result['refs']})
            accepted[name] = normalized, part
            # Points the normalizer's guards omitted are recorded like review-trimmed ones.
            omitted = [c['path'] for c in (*full.get('consistency_checks', ()), *full.get('qualifier_checks', ()))
                       if c.get('action') in ('omitted', 'uncertain') and str(c.get('path', '')).startswith(name + '.')]
            for path in dict.fromkeys(omitted):
                parts = path.split('.')
                if len(parts) >= 3 and parts[2].isdigit():
                    points = part.get(parts[1]) if isinstance(part, dict) else None
                    kept = {p.get('text') for p in normalized.get(parts[1]) or () if isinstance(p, dict)}
                    if isinstance(points, list) and int(parts[2]) < len(points) and isinstance(points[int(parts[2])], dict) \
                            and points[int(parts[2])].get('text') not in kept:
                        result.setdefault('dropped', []).append(points[int(parts[2])].get('text'))
        except (ValueError, TypeError, KeyError, AttributeError):
            result.update(status='rejected', issues=['section_normalization_failed'])
    guard()
    # Material the owner dismissed, or screening excluded, while this analysis ran used to fail
    # the whole publication. Only a section that cites it is withheld; the others publish.
    excluded = material_snapshot.excluded_since(execution.store, pid, context['id'])
    published, withheld = [], []
    with closing(execution.store._connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        material_snapshot._guard(execution, db)
        for name, (section, part) in accepted.items():
            key = PREFIX + name
            signature = digest([context['id'], part, outcomes[name], section])
            identity = digest([pid, key, signature])
            exists = db.execute('SELECT 1 FROM studio_insight_versions WHERE id=?', (identity,)).fetchone()
            if exists:
                # Replaying a publication must never move a newer head backwards.
                published.append(name)
                continue
            evidence_ids = sorted({sources[ref]['evidence_version_id'] for ref in outcomes[name]['refs']})
            try:
                if excluded.intersection(evidence_ids):
                    raise material_snapshot.NotPermitted('cited material excluded during the run')
                for eid in evidence_ids:
                    material_snapshot._permitted(db, pid, eid)
            except material_snapshot.NotPermitted:
                withheld.append(name)
                continue
            dependency = pipeline.evidence.dependencies.track(pid, key, 'insight', evidence_ids, db=db)
            if context['object_versions']:
                dependency = pipeline.evidence.dependencies.track_objects(pid, key, context['object_versions'], db=db,
                                                                          refs_matter=False)
            if dependency['status'] != 'current':
                raise ValueError('section evidence changed')
            previous = db.execute('SELECT version_id FROM studio_insight_heads WHERE project_id=? AND artifact_key=?', (pid, key)).fetchone()
            record = dict(id=identity, section=name, analysis=section, raw=part,
                empty_analysis=generator.normalize({}, {}),
                snapshot_id=context['id'], job_id=execution.job['id'], generated_at=now(),
                parent_version_id=previous[0] if previous else None, evidence_ids=evidence_ids,
                review=outcomes[name], numbered={ref: sources[ref] for ref in outcomes[name]['refs']})
            if traversal is not None:
                record['traversal'] = traversal
            db.execute('INSERT INTO studio_insight_versions VALUES (?,?,?,?,?,?)',
                       (identity, pid, key, signature, json.dumps(record, ensure_ascii=False), record['generated_at']))
            db.execute('INSERT INTO studio_insight_heads VALUES (?,?,?) ON CONFLICT(project_id,artifact_key) DO UPDATE SET version_id=excluded.version_id',
                       (pid, key, identity))
            published.append(name)
    return dict(status='completed' if set(published) == set(targets) else 'partial', targets=list(targets),
                snapshot_id=context['id'], sections=outcomes, published=published,
                **({'withheld_excluded_material': withheld} if withheld else {}))


def _strip_codes(value):
    """Records published before inline codes were stripped at normalization."""
    from project_watch.studio.citation_text import strip_inline_codes

    if isinstance(value, dict):
        for key, child in value.items():
            if key in ('text', 'summary') and isinstance(child, str):
                value[key] = strip_inline_codes(child)
            else:
                _strip_codes(child)
    elif isinstance(value, list):
        for child in value:
            _strip_codes(child)


def _item_label(db, pid, ref):
    """A stored article body carries no title or link; show the collected item's own.

    Display only: the numbered sources sent to the model are unchanged.
    """
    key = str(ref.get('text') or '')
    if ref.get('url'):
        return {}
    if key.startswith('competition:summary:'):
        return {'text': '同行研究摘要（本机整理）'}
    if key.startswith('public-profile:'):
        url = key[len('public-profile:'):]
        return {'text': '公开档案来源', 'url': url if url.startswith(('https://', 'http://')) else ''}
    if not key.startswith('item:'):
        return {}
    row = db.execute('SELECT title,url,source,published_at FROM studio_items WHERE project_id=? AND id=?',
                     (pid, key[5:])).fetchone()
    if not row or not row[0]:
        return {}
    return {'text': row[0], 'url': row[1] or '', 'source': row[2] or '', 'date': row[3] or ''}


def project(store, pid, baseline):
    """Compose per-section dates without relabelling retained results as new."""
    with closing(store._connect()) as db:
        rows = db.execute('SELECT v.record FROM studio_insight_heads h JOIN studio_insight_versions v ON v.id=h.version_id '
                          'WHERE h.project_id=? AND h.artifact_key LIKE ?', (pid, PREFIX + '%')).fetchall()
        if not rows:
            return baseline
        records = [json.loads(row[0]) for row in rows]
        # Completion follows the scope of the latest published job, not today's global
        # defaults. Old five-section jobs and their saved results keep their contract.
        from project_watch.studio.analyze_job import SECTION_SCOPE
        from project_watch.studio.execution import JobExecution
        latest = max(records, key=lambda record: (record['generated_at'], record['id']))
        scope = JobExecution(store, {'id': latest['job_id']}).read_checkpoint(SECTION_SCOPE, db=db) or {}
        required = set(SECTIONS) - set(scope.get('retired', ()))
        result = dict(baseline or {})
        analysis = {**records[0]['empty_analysis'], **(result.get('analysis') or {})}
        meta, references, source_counts = {}, {}, {}
        def citations(value, numbered_sources):
            if isinstance(value, dict):
                if 'code' in value and 'kind' in value and 'label' in value:
                    source = numbered_sources.get(value['code'], {})
                    identity = source.get('evidence_version_id') or digest(value)
                    if identity not in references:
                        prefix = value['code'][0]
                        source_counts[prefix] = source_counts.get(prefix, 0) + 1
                        references[identity] = {**value, **_item_label(db, pid, value),
                                                'code': prefix + str(source_counts[prefix])}
                    value.update(references[identity])
                else:
                    for child in value.values():
                        citations(child, numbered_sources)
            elif isinstance(value, list):
                for child in value:
                    citations(child, numbered_sources)
        for record in records:
            name = record['section']
            try:
                for eid in record['evidence_ids']:
                    material_snapshot._permitted(db, pid, eid)
                permitted = True
            except ValueError:
                permitted = False
            dependency = store.evidence.dependencies.get(pid, PREFIX + name)
            status = (dependency or {}).get('status', 'stale') if permitted else 'withdrawn'
            meta[name] = dict(version_id=record['id'], snapshot_id=record['snapshot_id'],
                              generated_at=record['generated_at'], status=status)
            if permitted:
                analysis[name] = deepcopy(record['analysis'])
                if status != 'current':
                    analysis[name]['state'] = 'stale'
                citations(analysis[name], record['numbered'])
                _strip_codes(analysis[name])
            else:
                analysis[name] = dict(records[0]['empty_analysis'][name])
                analysis[name].update(state='absent', verdict_source='unavailable',
                                      reason_codes=['sources_withdrawn'])
        # Mixed-version sections do not gain a newly generated global headline. Gaps come from the
        # published sections only; an older whole-analysis record's gaps belong to another snapshot.
        analysis['headline'] = ''
        analysis['gaps'] = list(dict.fromkeys(g for name in SECTIONS if name in meta
                                              for g in (analysis.get(name) or {}).get('gaps') or []))
        for name in SECTIONS:
            if name in meta:
                # State was already decided per record above; a withdrawn section stays absent.
                continue
            if baseline and baseline.get('analysis', {}).get(name):
                analysis[name] = deepcopy(analysis[name])
                citations(analysis[name], baseline.get('numbered', {}))
                meta[name] = dict(status='retained', generated_at=baseline.get('generated_at'), version_id=baseline.get('id'))
                analysis[name]['state'] = 'stale'
            else:
                # Nothing was ever published for this section. Say so explicitly: the empty
                # template is indistinguishable from a model that chose "undetermined".
                analysis[name] = dict(analysis.get(name) or records[0]['empty_analysis'][name])
                analysis[name].update(state='absent', verdict_source='unavailable',
                                      reason_codes=['never_published'])
        analysis['cited'] = list(references.values())
        result.update(analysis=analysis, section_versions=meta, generated_at=max(r['generated_at'] for r in records),
                      total=len(references), counts=source_counts, model='saved-material-analysis',
                      status='current' if required and all(meta.get(name, {}).get('status') == 'current'
                                                          for name in required) else 'partial',
                      publication_policy='per-section-v1')
        result.pop('artifact_key', None)
        return result
