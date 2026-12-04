"""One extra set of scoped API queries when a first round lacks readable evidence."""

from collections import defaultdict
from contextlib import closing, suppress

from project_watch.studio import material_snapshot
from project_watch.studio.collection_plan import make_plan
from project_watch.studio.collection_scope import BASE_DIRECTIONS
from project_watch.studio.http import HttpError
from project_watch.studio.public_profile import safe_url
from project_watch.studio.public_reading import read_page
from project_watch.studio.query_names import cjk

STAGE = 'collection_extra:foundation'
SELECTION = 'collection_foundation_v1'
SOURCE = 'foundation_web'
QUERIES = {
    'company': ('官网 公司简介 主营业务 公告', 'official company profile business filings'),
    'technology': ('产品 技术 验证 交付 公告', 'product technology validation delivery announcement'),
    'competitor': ('同类产品 对标 市场 竞争', 'similar products peers market comparison'),
    'chain': ('客户 合作 供应链 中标 公告', 'customers suppliers partnership contract announcement'),
    'industry': ('所在行业 市场需求 产业报告', 'industry market demand sector report'),
    'policy': ('适用监管 政策 标准 指南', 'applicable regulation policy standards guidance'),
}


def missing(execution, primary, supplemental=None):
    directions = {u['id']: u['category'] for u in primary['units']
                  if u['category'] in BASE_DIRECTIONS}
    sources = defaultdict(set)
    pid = execution.job['project_id']
    with closing(execution.store._connect()) as db:
        bodies = db.execute(
            "SELECT DISTINCT o.unit_id,b.evidence_version_id,i.url FROM studio_collection_observations o "
            "JOIN studio_item_evidence b ON b.item_id=o.item_id AND b.project_id=? "
            "JOIN studio_items i ON i.id=o.item_id AND i.project_id=b.project_id "
            "JOIN studio_evidence_heads h ON h.project_id=b.project_id AND h.evidence_version_id=b.evidence_version_id "
            "WHERE o.job_id=? AND b.basis='own_text' AND b.read_status IN ('article_body','partial_body','filing_text')",
            (pid, execution.job['id']))
        for row in bodies:
            direction = directions.get(row['unit_id'])
            if direction:
                _remember_source(db, pid, row['evidence_version_id'], direction, sources, url=row['url'])
        if supplemental:
            categories = {unit['id']: unit['category'] for unit in supplemental.plan['units']}
            for receipt in supplemental.receipts:
                direction = categories[receipt['unit_id']]
                for ref in receipt.get('evidence_refs', ()):
                    _remember_source(db, pid, ref['evidence_version_id'], direction, sources)
    # Search queries alone cannot credit one generic page as the answer to every direction.
    found = {next(iter(categories)) for categories in sources.values() if len(categories) == 1}
    return [direction for direction in BASE_DIRECTIONS if direction not in found]


def _remember_source(db, pid, evidence_id, direction, sources, *, url=''):
    with suppress(material_snapshot.NotPermitted):
        evidence = material_snapshot._permitted(db, pid, evidence_id)
        url = evidence.get('source_metadata', {}).get('url') or url
        sources[url or evidence_id].add(direction)


def freeze(execution, frozen, primary, rows):
    saved = execution.read_checkpoint(SELECTION)
    if saved is not None:
        return saved
    gaps = missing(execution, primary)
    # An unknown search is not retried under a fresh key. A different direction
    # can still be completed as part of this same task.
    held = {r['category'] for r in rows if r['source'] == 'search' and
            (r['outcome'] == 'unknown' or r['reason'] in ('unknown_not_resent', 'unsafe_redirect'))}
    seen = {' '.join(u['query'].split()).casefold() for u in primary['units'] if u['source'] == 'search'}
    name = frozen['names'][0]
    language = 0 if cjk(name) else 1
    candidates = []
    search_worked = any(r['source'] == 'search' and r['outcome'] in ('success', 'partial') for r in rows)
    decision = frozen['source_decisions'].get('search', {})
    if search_worked and decision.get('selection', decision.get('capability')) not in ('disabled', 'not_applicable'):
        for direction in gaps:
            query = f'{name} {QUERIES[direction][language]}'
            if direction not in held and ' '.join(query.split()).casefold() not in seen:
                candidates.append(dict(source=SOURCE, target_id='foundation:' + direction, category=direction,
                                       query_version='foundation-v1', query=query, capability='available',
                                       window_start=None, window_end=frozen['at']))
    plan = make_plan(round_id=primary['round_id'], project_id=primary['project_id'], binding=primary['binding'],
                     mode=primary['mode'], candidates=candidates, at=frozen['at'])
    result = {'plan': plan, 'missing_before': gaps}
    execution.checkpoint_chunked(SELECTION, result)
    return result


def save_background(execution, reader, unit, items):
    from project_watch.studio.agent_analysis import register_background
    from project_watch.studio.collection_runner import STOP

    pid = execution.job['project_id']
    project = execution.store.get_project(pid) or {}
    refs, read_errors = [], set()
    with closing(execution.store._connect()) as db:
        # Carry forward the primary pass's reading decisions. Do not read the
        # same known irrelevant result again just because another query found it.
        skipped = db.execute(
            "SELECT url,json_extract(extra,'$.original_url') FROM studio_items WHERE project_id=? "
            "AND (status='dismissed' OR relevant=0 OR json_extract(extra,'$.body_prefilter.read')=0 "
            "OR body_status IN ('article_body','partial_body','filing_text'))", (pid,))
        seen = {url for row in skipped for url in row if url}
    for item in items:
        url = item.get('url') or ''
        if url in seen or not safe_url(url):
            continue
        seen.add(url)
        try:
            body = read_page(execution, reader, url)
        except HttpError as exc:
            if exc.code in STOP:
                raise
            read_errors.add(exc.code)
            continue
        except (ConnectionError, TimeoutError):
            read_errors.add('request_outcome_unknown')
            continue
        if body['status'] not in ('article_body', 'partial_body') or not body['text'].strip():
            continue
        source = dict(title=item['title'], url=body.get('resolved_url') or url,
                      published_at=item.get('published_at'), text=body['text'])
        with closing(execution.store._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            execution._guard(db)
            evidence_id = register_background(execution.store, db, pid, unit['category'], source, project.get('website'))
        refs.append({'evidence_version_id': evidence_id})
    return {'saved_count': len(refs), 'evidence_refs': refs, 'read_errors': sorted(read_errors)}
