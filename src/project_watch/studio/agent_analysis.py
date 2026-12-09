"""Owner-approved model analysis of a completed Codex collection, with no collection lane."""

import json
import re
from collections import Counter
from contextlib import closing
from urllib.parse import urlsplit

from project_watch.studio.materials import model_binding
from project_watch.studio.monitoring_contracts import EvidenceInput, EvidencePart
from project_watch.studio.provenance import provenance
from project_watch.studio.settings import MODEL_PROTOCOLS, SettingsUnavailable
from project_watch.studio.store import digest, now

PREFIX = 'agent-analysis:'
INPUT = 'agent-analysis-input-v1'
PEER_PROTOCOL = 5
EARLIER_LIMIT = 60  # most recent earlier excerpts carried into a later round's analysis
PROFILE = 'agent-profile-v1'  # outcome of the company profile built from this job's excerpts
GAP_ATTEMPTS = 3  # rounds that may retry a never-published page or judgment
PEER_PROTOCOLS = (1, 2, 3, 4, PEER_PROTOCOL)
PAGES = {
    'company': ('brief', 'overview', 'external'),
    'competitor': ('competition',),
    'chain': ('brief', 'chain'),
    'industry': ('brief', 'industry'),
    'policy': ('brief', 'policy', 'industry'),
    'paper': ('technology',),
    'patent': ('technology',),
    'trial': ('technology',),
    'technology': ('brief', 'overview', 'technology'),
}


def is_job(job):
    return job.get('kind') == 'analyze' and (job.get('input_version') or '').startswith(PREFIX)


def approved_binding(model):
    if not model.ready or model.protocol not in MODEL_PROTOCOLS:
        return ''
    try:
        endpoint = urlsplit(model.base_url)
    except ValueError:
        return ''
    if endpoint.scheme != 'https' or not endpoint.hostname or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment:
        return ''
    return model_binding(model)


def require_current_model(settings_store, binding):
    from project_watch.studio.dispatch import NotSent

    try:
        current = approved_binding(settings_store.load().model)
    except SettingsUnavailable:
        current = ''
    if current != binding:
        raise NotSent('model_binding_changed')


def owner_binding(db, pid):
    row = db.execute('SELECT value FROM studio_state WHERE key=?', ('agent_auto:' + pid,)).fetchone()
    return (json.loads(row[0]).get('analysis_binding') or '') if row else ''


def allowed(db, job):
    pid = job['project_id']
    row = db.execute(
        'SELECT p.execution_mode,p.status,p.consent_at,c.data FROM studio_projects p '
        'LEFT JOIN studio_job_checkpoints c ON c.job_id=? AND c.stage=? WHERE p.project_id=?',
        (job['id'], INPUT, pid),
    ).fetchone()
    return bool(row and row['execution_mode'] == 'agent' and row['status'] != 'removed' and row['consent_at']
                and row['data'] and json.loads(row['data'])['binding'] == owner_binding(db, pid))


def dispatch_allowed(db, job):
    from project_watch.studio import material_snapshot

    if not allowed(db, job):
        return False
    pid = job['project_id']
    snapshot = material_snapshot._existing(db, pid, material_snapshot.KEY + ':' + job['id'])
    if snapshot is None:
        return False
    try:
        for material in snapshot['materials']:
            material_snapshot._permitted(db, pid, material['evidence_version_id'])
    except material_snapshot.NotPermitted:
        return False
    return True


def stable_reads_allowed(db, job):
    """Public read-only requests of the stable-sources step: planned, permitted, before the snapshot."""
    from project_watch.studio import material_snapshot

    if not allowed(db, job):
        return False
    row = db.execute('SELECT data FROM studio_job_checkpoints WHERE job_id=? AND stage=?', (job['id'], INPUT)).fetchone()
    return bool(json.loads(row[0]).get('stable_sources')) and material_snapshot._existing(
        db, job['project_id'], material_snapshot.KEY + ':' + job['id']) is None


def _save_excerpt(store, db, project_id, source_key, extraction_version, source, website):
    body = source['text']
    return store.evidence.save(EvidenceInput(
        project_id=project_id, source_key=source_key, extraction_version=extraction_version,
        source_type='public_page', visibility='public', read_scope='partial',
        source_metadata={key: source[key] for key in ('title', 'url', 'published_at')},
        **provenance(source['url'], body, company_website=website or ''),
        parts=[EvidencePart(locator_kind='stored_text', locator='Agent public excerpt', text=body)],
    ), db=db)


def register_background(store, db, project_id, direction, source, website):
    source_key = 'agent-background:' + digest([direction, source['url'], source['text']])
    return _save_excerpt(store, db, project_id, source_key, 'agent-public-background-v1', source, website)['id']


def register_excerpt(store, db, project_id, item_id, source, website):
    """Agent-reported excerpts retain partial provenance. The existing verifier checks claims against them."""
    body = source['text']
    prior = db.execute("SELECT v.id FROM studio_item_evidence e JOIN studio_evidence_versions v ON v.id=e.evidence_version_id "
                       "WHERE e.item_id=? AND v.extraction_version='agent-public-excerpt-v1'", (item_id,)).fetchone()
    if not body.strip() or source['read_scope'] == 'summary':
        if prior:
            store.evidence.dependencies.withdraw(project_id, prior[0], 'Agent source no longer has an original excerpt',
                                                 actor='agent-result', db=db)
        return None
    record = _save_excerpt(store, db, project_id, 'item:' + item_id, 'agent-public-excerpt-v1', source, website)
    db.execute("INSERT INTO studio_item_evidence VALUES (?,?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET "
               "evidence_version_id=excluded.evidence_version_id,basis=excluded.basis,read_status=excluded.read_status,"
               "updated_at=excluded.updated_at",
               (item_id, project_id, record['id'], 'own_text', 'agent_excerpt', now()))
    return record['id'] if prior is None or prior[0] != record['id'] else None


def targets(categories):
    from project_watch.studio.analyze_job import AFFECTS
    from project_watch.studio.section_analysis import SECTIONS

    categories = set(categories)
    pages = sorted({p for category in categories for p in PAGES[category]})
    affected = {s for category in categories for s in AFFECTS[category]}
    sections = [s for s in SECTIONS if s in affected and s != 'operations']
    return pages, sections


def with_gaps(pages, sections, plans, published):
    """Add pages and judgments earlier rounds planned but never published.

    Live rounds only re-read what new news touched, so a section rejected once (a chain or
    technology judgment) stayed empty for good. Peer-round pages keep their own editorial
    protocol and are not borrowed; a gap is retried for a bounded number of rounds.
    """
    planned = Counter()
    for plan in plans:
        if 'peer_editorial' not in plan:
            planned.update(['page-summary:' + p for p in plan.get('pages', ())]
                           + ['snapshot-section:' + s for s in plan.get('sections', ())])
    missing = {key for key, count in planned.items() if key not in published and count < GAP_ATTEMPTS}
    known = {page for group in PAGES.values() for page in group}
    retried = {key.split(':', 1)[1] for key in missing if key.startswith('page-summary:')} & known
    return (sorted(set(pages) | retried),
            [s for s in section_order() if s in set(sections) or 'snapshot-section:' + s in missing])


def section_order():
    from project_watch.studio.section_analysis import SECTIONS

    return [s for s in SECTIONS if s != 'operations']


def schedule(store, db, run_id, receipts, binding):
    """Admit only evidence from this successful run's persisted public write receipts."""
    run = db.execute('SELECT project_id,started_at,status FROM studio_agent_runs WHERE id=?', (run_id,)).fetchone()
    if not run or not run['started_at'] or run['status'] != 'done' or owner_binding(db, run['project_id']) != binding:
        return None
    pid = run['project_id']
    from project_watch.studio import material_snapshot
    from project_watch.studio.agent_results import confirmed_public_batches

    evidence, categories = set(), set()
    for result in confirmed_public_batches(db, pid, receipts, run['started_at']):
        for eid, category in result.get('model_evidence', ()):
            head = db.execute('SELECT 1 FROM studio_evidence_heads WHERE project_id=? AND evidence_version_id=?',
                              (pid, eid)).fetchone()
            if head:
                try:
                    material_snapshot._permitted(db, pid, eid)
                except material_snapshot.NotPermitted:
                    continue
                evidence.add(eid)
                categories.add(category)
    if not evidence:
        return None
    pages, sections = targets(categories)
    scoped_peer = pages == ['competition'] and sections == ['position']
    # A rewritten page covers the company so far, not only this round: earlier rounds'
    # admitted excerpts stay in scope while they are current and permitted.
    earlier, plans = set(), []
    for (data,) in db.execute('SELECT c.data FROM studio_job_checkpoints c JOIN studio_jobs j ON j.id=c.job_id '
                              'WHERE j.project_id=? AND c.stage=?', (pid, INPUT)):
        plans.append(json.loads(data))
        earlier.update(plans[-1].get('evidence', ()))
    if not scoped_peer:
        published = {row[0] for row in db.execute(
            "SELECT artifact_key FROM studio_insight_heads WHERE project_id=? AND "
            "(artifact_key LIKE 'page-summary:%' OR artifact_key LIKE 'snapshot-section:%')", (pid,))}
        pages, sections = with_gaps(pages, sections, plans, published)
    if scoped_peer:
        earlier &= material_snapshot.peer_versions(store, pid)
    carried, background = [], set()
    for eid in sorted(earlier - evidence):
        row = db.execute('SELECT v.seq FROM studio_evidence_heads h JOIN studio_evidence_versions v '
                         'ON v.id=h.evidence_version_id WHERE h.project_id=? AND h.evidence_version_id=?',
                         (pid, eid)).fetchone()
        if row:
            try:
                material_snapshot._permitted(db, pid, eid)
            except material_snapshot.NotPermitted:
                continue
            key = db.execute('SELECT source_key FROM studio_evidence_versions WHERE id=?', (eid,)).fetchone()[0]
            if key.startswith('agent-background:'):
                background.add(eid)  # company basics (profile material) do not age out
            else:
                carried.append((row[0], eid))
    # Bounded so a weekly round's analysis cost stays flat as history grows.
    evidence.update(eid for _, eid in sorted(carried, reverse=True)[:EARLIER_LIMIT])
    evidence.update(background)
    job = store.enqueue(pid, 'analyze', input_version=PREFIX + run_id, db=db, once_per_input=True)
    if job.get('input_version') != PREFIX + run_id:
        return None
    db.execute('INSERT OR IGNORE INTO studio_job_checkpoints VALUES (?,?,?)',
               (job['id'], INPUT, json.dumps({'binding': binding, 'evidence': sorted(evidence),
                                             'pages': pages, 'sections': sections,
                                             # From 2026-12-07: the company profile is built from the same excerpts.
                                             **({'profile': 1} if not scoped_peer and (
                                                 'overview' in pages or not db.execute(
                                                     'SELECT 1 FROM studio_public_profile WHERE project_id=?',
                                                     (pid,)).fetchone()) else {}),
                                             **({'questions': 1} if not scoped_peer else {}),
                                             **({'stable_sources': 1} if not scoped_peer else {}),
                                             **({'peer_editorial': PEER_PROTOCOL} if scoped_peer else {})})))
    return job['id']


def run(pipeline, execution):
    from project_watch.studio import (
        analyze_job,
        material_snapshot,
        page_summaries,
        shared_public_facts,
    )
    from project_watch.studio.step_outcomes import attempt

    plan = execution.read_checkpoint(INPUT)
    with closing(execution.store._connect()) as db:
        if not allowed(db, execution.job):
            return {'status': 'partial', 'reason': 'model_permission_changed', 'published': [], 'pages': []}
    settings = pipeline.settings_store.load()
    if approved_binding(settings.model) != plan['binding']:
        return {'status': 'partial', 'reason': 'model_binding_changed', 'published': [], 'pages': []}
    _, _, llm, _ = pipeline.tools(settings, execution=execution)
    pid = execution.job['project_id']
    evidence = plan['evidence']
    if plan.get('stable_sources'):
        # Announcements and the official website, read once per job alongside Codex's excerpts.
        from project_watch.studio import agent_sources

        _, found = attempt(execution, 'agent_sources', lambda: agent_sources.collect(pipeline, execution, settings))
        evidence = sorted(set(evidence) | set((found or {}).get('evidence', ())))
    snapshot = material_snapshot.capture(execution, version_ids=evidence)
    context = material_snapshot.read(execution.store, pid, snapshot['id'])
    if not context['materials']:
        return {'status': 'partial', 'reason': 'no_permitted_excerpts', 'published': [], 'pages': []}
    with execution.call_scope({'model'}, admission=lambda: require_current_model(pipeline.settings_store, plan['binding'])):
        if pipeline.insight_generator is None:
            return {'status': 'partial', 'reason': 'insight_generator_missing', 'published': [], 'pages': []}
        shared_public_facts.prepare(pipeline, execution, llm, context, targets=(plan['pages'], plan['sections']))
        if execution.read_checkpoint(shared_public_facts.RESULT) is None:
            return {'status': 'partial', 'reason': 'no_shared_facts', 'published': [], 'pages': []}
        if (plan.get('peer_editorial') in PEER_PROTOCOLS
                and plan['pages'] == ['competition'] and plan['sections'] == ['position']):
            from project_watch.studio import peer_editorial

            _, result = attempt(execution, 'peer_editorial', lambda: peer_editorial.run(
                pipeline, execution, llm, context, plan['binding'], version=plan['peer_editorial']))
            return {**(result or {'status': 'partial', 'pages': [], 'published': []}),
                    'finished_at': now(), 'snapshot_id': snapshot['id']}
        _, pages = attempt(execution, 'agent_pages', lambda: page_summaries.run(
            pipeline, execution, targets=plan['pages'], shared_context=context, shared_llm=llm))
        _, sections = attempt(execution, 'agent_sections', lambda: analyze_job.sections(
            pipeline, execution, llm, context, affected=set(plan['sections']), strict_targets=True))
        profile = None
        if plan.get('profile'):
            _, profile = attempt(execution, 'agent_profile', lambda: build_profile(pipeline, execution, llm, context))
        advisor = getattr(pipeline, 'question_advisor', None)
        if plan.get('questions') and advisor is not None:
            # Research questions were only assessed by the classic analysis; hybrid rounds left them all open.
            attempt(execution, 'agent_questions', lambda: assess_questions(pipeline, execution, advisor, llm))
    pages, sections = pages or {}, sections or {}
    published_pages, published_sections = pages.get('published', []), sections.get('published', [])
    return {'status': 'complete' if set(published_pages) == set(plan['pages'])
            and set(published_sections) == set(plan['sections']) else 'partial',
            'finished_at': now(), 'snapshot_id': snapshot['id'], 'pages': published_pages,
            'published': published_sections, 'fingerprint': digest([published_pages, published_sections]),
            **({'profile': profile} if profile is not None else {})}


BACKFILL_DAYS = 7


def settle_backfilled_hits(store, pid, watches, started):
    """Hits just routed for older news carry the news date and count as already notified.

    Codex news was never routed on write, so the first routing finds months of events; stamped
    now, they would fire a burst of alerts and read as fresh hits.
    """
    marks = ','.join('?' * len(watches))
    with closing(store._connect()) as db, db:
        db.execute(f'''UPDATE studio_watch_hits AS h SET notified_at=?, created_at=(
                SELECT coalesce(e.event_at, i.published_at, e.created_at) FROM studio_items i
                LEFT JOIN studio_events e ON e.id=i.event_id WHERE i.id=h.item_id)
            WHERE h.watch_id IN ({marks}) AND h.created_at>=? AND h.notified_at IS NULL AND EXISTS (
                SELECT 1 FROM studio_items i LEFT JOIN studio_events e ON e.id=i.event_id WHERE i.id=h.item_id
                AND julianday(coalesce(e.event_at, i.published_at, e.created_at)) < julianday(?) - ?)''',
                   (started, *watches, started, started, BACKFILL_DAYS))


def assess_questions(pipeline, execution, advisor, llm):
    """Optional: a question whose inputs changed meanwhile waits for the next round, not the job."""
    pid = execution.job['project_id']
    try:
        pipeline.monitoring_plan.explorations.refresh(pid, pipeline.questions)
        # Codex news is never routed to questions on write; without hits every question stayed open.
        watches = [w['id'] for w in pipeline.questions.monitor.watchpoints(pid)
                   if w.get('status') != 'retired' and w.get('scope_kind') != 'relation']
        started = now()
        routed = pipeline.questions.route_existing_events(pid, watches) if watches else 0
        if routed:
            settle_backfilled_hits(execution.store, pid, watches, started)
        return {'routed': routed,
                'written': pipeline.questions.assess(advisor, llm, pid, execution.store.get_project(pid) or {})}
    except ValueError as exc:
        return {'skipped': str(exc)[:200]}


_REGION = re.compile(r'^(?:北京|上海|天津|重庆|河北|山西|辽宁|吉林|黑龙江|江苏|浙江|安徽|福建|江西|山东|河南|湖北|湖南|广东|'
                     r'海南|四川|贵州|云南|陕西|甘肃|青海|台湾|内蒙古|广西|西藏|宁夏|新疆|香港|澳门|杭州|深圳|广州|苏州|'
                     r'南京|武汉|成都|西安|合肥|宁波|无锡|厦门|青岛|长沙|郑州|济南|珠海|东莞|佛山|常州|嘉兴|绍兴|衢州|'
                     r'温州|湖州|金华|台州|大连|沈阳|长春|哈尔滨|福州|南昌|昆明|贵阳|南宁|太原|石家庄|呼和浩特|兰州|'
                     r'烟台|徐州|南通|扬州|泰州|镇江|中山|惠州|江门)(?:省|市)?')
_SUFFIX = re.compile(r'(?:股份)?有限(?:责任)?公司$|集团$')
_TRADE = re.compile(r'(?:科技|生物|医药|技术|信息|智能|网络|电子|集成电路|设计|健康|制药|新材料|软件|数据|半导体|'
                    r'实业|控股|研发|工程|材料|能源|装备|系统|通信|光电|微电子|医疗|器械|发展)$')
_GENERIC = re.compile(r'(?:机器人|云计算|人工智能|大数据|物联网|芯片|集团|产业|工业|园区|高新|大学|学院|研究院|银行|证券|'
                      r'保险|航空|啤酒|中科|中国|国际|科学|创新|投资|资本|新能源|汽车|电池|光伏|药业|生命|基因|细胞)')


def trade_name(legal_name):
    """'杭州德睿智药科技有限公司' -> '德睿智药'; '奇异摩尔（衢州）集成电路股份有限公司' -> '奇异摩尔'.

    Hybrid background excerpts usually name the company this way; a full-name filter
    dropped eleven of sixteen of them from a live profile.
    """
    name = re.sub(r'[（(][^）)]*[）)]', '', (legal_name or '').strip())
    while _SUFFIX.search(name):
        name = _SUFFIX.sub('', name)
    name = _REGION.sub('', name)
    while True:
        shorter = _TRADE.sub('', name)
        if shorter == name or len(shorter) < 2:
            break
        name = shorter
    # Short or generic words ('银行', '机器人', '工业园区') would admit other companies' excerpts.
    return name if len(name) >= 3 and not _TRADE.fullmatch(name) and not _GENERIC.search(name) else ''


_LATIN = r'([A-Za-z][A-Za-z0-9&.,\- ]{1,40}[A-Za-z0-9.])'
_ENTITY = re.compile(r'(?:[\s,]+(?:co|ltd|inc|limited|corp|corporation|company|group|holdings?|llc|plc|gmbh)\.?)+$', re.I)
# Places, stages and generic words a bracket after a company name also carries.
_NOT_BRAND = re.compile(r'^(?:china|beijing|shanghai|shenzhen|hangzhou|suzhou|guangzhou|nanjing|wuhan|chengdu|hong\s*kong|'
                        r'phase|series|round|pre|angel|seed|ipo|nasdaq|hkex|nyse|star|ai|biotech|pharma|tech|technology|'
                        r'the|and|holdings?)\b', re.I)
BRAND_LIMIT = 2
BRAND_SIGHTINGS = 2  # distinct sources that must pair the brand with the company name


def _brand(raw):
    """'MindRank Inc.' -> 'MindRank'; None for codes, places, stages, URLs and sentence fragments."""
    brand = _ENTITY.sub('', raw.strip(' .-,'))
    words = brand.split()
    if (not 4 <= len(brand) <= 30 or len(words) > 3 or _NOT_BRAND.match(brand) or any(c.isdigit() for c in brand)
            or not any(c.islower() for c in brand) or not any(c.isupper() for c in brand)
            or re.search(r'[.,]', brand) or (len(words) > 1 and any(w[0].islower() for w in words))):
        return None
    return brand


def brand_aliases(store, pid, names):
    """Latin brand names the company's saved sources pair with its Chinese name, in brackets.

    '德睿智药（MindRank）' appears in partner announcements and news; without it the official
    site mindrank.ai and every English-titled source were rejected as another company's.
    Only the bracketed pairing counts, not a co-mention, and only from two or more sources.
    """
    names = [n for n in dict.fromkeys(names) if n and len(n) >= 3 and not n.isascii()]
    if not names:
        return []
    joined = '|'.join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    # The reverse form starts at a word boundary, or it would capture the end of an English sentence.
    pattern = re.compile(rf'(?:{joined})\s*[（(]\s*{_LATIN}\s*[)）]|(?<![A-Za-z0-9&.\-]){_LATIN}\s*[（(]\s*(?:{joined})\s*[)）]')
    found = Counter()
    with closing(store._connect()) as db:
        texts = [row[0] or '' for row in db.execute(
            "SELECT title || ' ' || coalesce(snippet,'') FROM studio_items WHERE project_id=? AND relevant=1", (pid,))]
        for (record,) in db.execute(
                "SELECT v.record FROM studio_evidence_heads h JOIN studio_evidence_versions v ON v.id=h.evidence_version_id "
                "WHERE h.project_id=? AND v.visibility='public'", (pid,)):
            evidence = json.loads(record)
            texts.append('\n'.join(str(part.get('text') or '')[:6000] for part in evidence.get('parts') or ()))
    for text in texts:
        seen = set()
        for match in pattern.finditer(text):
            brand = _brand(match.group(1) or match.group(2) or '')
            if brand:
                seen.add(brand)
        found.update(seen)  # one per source
    return [brand for brand, count in found.most_common() if count >= BRAND_SIGHTINGS][:BRAND_LIMIT]


def official_hosts(store, project):
    """Hosts of the company's own site: the configured website or the adopted official site.

    Platform hosts (WeChat, LinkedIn, site builders, registries) are never the company's own.
    """
    from project_watch.studio import monitor as mon
    from project_watch.studio import sitewatch as sw

    discovery = mon.site_discovery(store, project['id'])
    urls = [project.get('website') or '', discovery.get('url') or '' if discovery.get('status') == 'found' else '']
    hosts = []
    for url in urls:
        host = (urlsplit(url).hostname or '').removeprefix('www.') if url else ''
        if host and not sw._not_official(host) and host not in hosts:
            hosts.append(host)
    return hosts


def profile_hits(store, pid, materials):
    """Company background first, then company news newest first; each cites its admitted version."""
    background, news = [], []
    with closing(store._connect()) as db:
        for material in materials:
            evidence = material['evidence']
            parts = evidence.get('parts') or []
            meta = evidence.get('source_metadata') or {}
            if not parts or not str(parts[0].get('text') or '').strip():
                continue
            hit = {'url': meta.get('url') or '', 'title': meta.get('title') or '', 'body': parts[0]['text'],
                   'published_at': meta.get('published_at'), 'evidence_version_id': material['evidence_version_id']}
            key = evidence['source_key']
            if key.startswith(('agent-background:', 'agent-site:', 'agent-filing:')):
                background.append(hit)  # company basics: background, official site pages, announcements
            elif key.startswith('item:'):
                row = db.execute('SELECT category FROM studio_items WHERE project_id=? AND id=?', (pid, key[5:])).fetchone()
                if row and row[0] == 'company':
                    news.append(hit)
    news.sort(key=lambda hit: str(hit['published_at'] or ''), reverse=True)
    return background + news  # the builder keeps this order and its own 24-source cap


def build_profile(pipeline, execution, llm, context):
    """Company profile (introduction, products, team, financing, history) from this job's excerpts.

    Live hybrid rounds left the whole profile empty: Codex only collects, and analysis wrote pages
    and judgments but never the profile. Every fact keeps a verbatim quote of an admitted excerpt.
    """
    from types import SimpleNamespace

    from project_watch.studio.public_profile import build_public_profile

    saved = execution.read_checkpoint(PROFILE)
    if saved is not None:
        return saved
    pid = execution.job['project_id']
    project = execution.store.get_project(pid)
    hits = profile_hits(execution.store, pid, context['materials'])
    hosts = []
    if project:
        from project_watch.studio.agent_sources import names_for

        short = {trade_name(project.get(key)) for key in ('legal_name', 'name')} - {''}
        brands = brand_aliases(execution.store, pid, names_for(project))
        project = {**project, 'aliases': [*(project.get('aliases') or ()), *sorted(short), *brands]}
        hosts = official_hosts(execution.store, project)
    if not project or not hits:
        return {'status': 'no_sources', 'facts': 0, 'published': False}
    result = build_public_profile(project, SimpleNamespace(has_search=False), llm, hits, evidence=pipeline.evidence,
                                  keep_order=True, own_hosts=hosts)
    current = execution.store.get_public_profile(pid) or {}
    valid = (current.get('dependency') or {}).get('status') == 'current'
    if valid and result['facts']:
        # Kinds this rebuild did not find (financing, team) stay from the current profile: a live
        # rebuild from newer excerpts dropped a company's two financing facts.
        found = {fact['kind'] for fact in result['facts']}
        kept = [fact for fact in current.get('facts') or () if fact.get('kind') not in found]
        if kept:
            result = {**result, 'facts': result['facts'] + kept, 'evidence_ids': sorted(
                set(result.get('evidence_ids') or ())
                | {ref['evidence_version_id'] for fact in kept for ref in fact.get('refs') or ()
                   if ref.get('evidence_version_id')})}
    smaller = valid and len(result['facts']) * 2 < len(current.get('facts') or ())
    # A much thinner rebuild (under half the facts) does not replace a current profile.
    published = bool(result['facts']) and not smaller and pipeline.publish_public_profile(pid, result, enqueue_brief=False)
    outcome = {'status': result['outcome']['status'], 'facts': len(result['facts']), 'published': bool(published),
               **({'kept_current': len(current['facts'])} if smaller else {})}
    execution.checkpoint(PROFILE, outcome)
    return outcome
