"""Stable public sources read alongside a Codex round: cninfo announcements and the official website.

Codex rounds relied on open web search only. These two sources are fixed: cninfo full-text search
finds announcements by listed partners or the company itself that name it, and the official
website's home/news/product/team/careers pages carry the basics a profile needs. Every request
goes through the analysis job's journal (public read-only requests, admitted before the material
snapshot only), so a resumed job replays instead of sending again. Results are saved as public
excerpts and admitted to the same job's analysis snapshot. A failing source is recorded in the
outcome and never stops the analysis.
"""

import difflib
import json
import re
from contextlib import closing
from urllib.parse import urlsplit

from project_watch.studio.monitoring_contracts import EvidenceInput, EvidencePart
from project_watch.studio.provenance import provenance
from project_watch.studio.store import digest, now

CHECKPOINT = 'agent-stable-sources-v1'
FILING_READS = 6  # new announcement PDFs read per round
SITE_CHARS = 6000
SITE_SAME = 0.9  # a page whose lines are at least this similar keeps its saved version
NO_MENTION = 'agent-filing-no-mention:'
_OFFICIAL = re.compile(r'官网|官方网站|公司官网|公司介绍|关于我们|official\s*(?:site|website)|about\s*us', re.I)
_PASS = ('request_outcome_unknown', 'request_budget', 'project_paused')


def names_for(project, store=None):
    """Trade name first (announcements use it), then registered names; at least three characters.

    With the store, Latin brand names the saved sources pair with the company name come last
    (an official site in English carries only those).
    """
    from project_watch.studio.agent_analysis import brand_aliases, trade_name
    from project_watch.studio.pipeline import company_names

    short = [trade_name(project.get(key)) for key in ('legal_name', 'name')]
    names = [n for n in dict.fromkeys([*short, *company_names(project)]) if n and len(n) >= 3]
    if store is not None and project.get('id'):
        names += [b for b in brand_aliases(store, project['id'], names) if b not in names]
    return names


def _save(store, pid, source_key, version, *, title, url, published_at, text, website):
    return store.evidence.save(EvidenceInput(
        project_id=pid, source_key=source_key, extraction_version=version,
        source_type='public_page', visibility='public', read_scope='partial',
        source_metadata={'title': title[:300], 'url': url, 'published_at': published_at},
        **provenance(url, text, company_website=website or ''),
        parts=[EvidencePart(locator_kind='stored_text', locator='Stable public excerpt', text=text)]))['id']


def _head(store, pid, source_key):
    with closing(store._connect()) as db:
        row = db.execute('SELECT v.id,v.record FROM studio_evidence_heads h JOIN studio_evidence_versions v '
                         'ON v.id=h.evidence_version_id WHERE h.project_id=? AND h.source_key=?',
                         (pid, source_key)).fetchone()
    return (row[0], json.loads(row[1])) if row else (None, None)


def _passes(exc):
    """Errors that must reach the job: an unknown outcome, a spent budget, a pause, a lost lease."""
    from project_watch.studio.http import HttpError

    return (isinstance(exc, HttpError) and exc.code in _PASS) or (
        isinstance(exc, RuntimeError) and not isinstance(exc, HttpError))


def _core_title(title):
    return re.sub(r'\s+', '', title.split('：', 1)[-1])


def _around(text, names, before=80, after=160):
    """The part of a passage around the first mention of the company, for a news card."""
    at = min((i for i in (text.find(name) for name in names) if i >= 0), default=0)
    start = max(0, at - before)
    return ('…' if start else '') + text[start:at + after].strip() + ('…' if at + after < len(text) else '')


def file_news(store, pid, item, evidence_id, names):
    """Show a saved announcement in the company news list, linked to its located passage.

    Importance is a rule, not a model judgment: notable when the title names the company,
    routine when only the text does. An announcement Codex already reported is not repeated.
    """
    import uuid

    from project_watch.studio.event_revisions import record as record_event

    key = 'filing:' + digest([item['extra']['source_identity']])
    title, url = item['title'][:300], item['url']
    core = _core_title(title)
    with closing(store._connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM studio_items WHERE project_id=? AND key=?', (pid, key)).fetchone():
            return None
        if db.execute('SELECT 1 FROM studio_items WHERE project_id=? AND url=?', (pid, url)).fetchone():
            return None
        day = str(item.get('published_at') or '')[:10] or None
        issuer = re.sub(r'\s+', '', str(item['extra'].get('sec_name') or ''))
        # Codex's own report of this announcement: same core title and the same day or issuer.
        # Generic titles ("2025年年度报告") of other issuers stay separate.
        for other_title, other_day in db.execute(
                "SELECT title,substr(coalesce(published_at,''),1,10) FROM studio_items WHERE project_id=? "
                "AND key LIKE 'agent:%' AND category='company' AND relevant=1 AND coalesce(status,'')!='dismissed'",
                (pid,)):
            other = re.sub(r'\s+', '', other_title or '')
            if len(core) >= 8 and core in other and ((day and other_day == day) or (issuer and issuer in other)):
                return None
        _, record = _head(store, pid, 'agent-filing:' + digest([item['extra']['source_identity']]))
        passage = ((record or {}).get('parts') or [{}])[0].get('text', '')
        summary = _around(re.sub(r'\[第\d+页\]\s*…?', '', passage).strip(' …\n'), names)
        # The issuer prefix is not the subject: a listed company's own routine notice names itself.
        importance = 'notable' if any(re.sub(r'\s+', '', name) in core for name in names) else 'routine'
        ts, event_id, item_id = now(), uuid.uuid4().hex, uuid.uuid4().hex
        db.execute('INSERT INTO studio_events (id,project_id,title,summary,impact,category,importance,event_at,'
                   'created_at,updated_at,notified_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                   (event_id, pid, title, summary, '', 'company', importance, day, ts, ts, ts))
        db.execute('INSERT INTO studio_items (id,project_id,key,category,title,url,source,snippet,published_at,'
                   'collected_at,triaged,relevant,importance,summary,impact,extra,body,body_status,event_id) '
                   'VALUES (?,?,?,?,?,?,?,?,?,?,1,1,?,?,?,?,?,?,?)',
                   (item_id, pid, key, 'company', title, url, '巨潮资讯', summary, day, ts, importance,
                    summary, '', json.dumps({'stable_source': 'cninfo',
                                                   'assertion': 'Located passage of the announcement PDF'},
                                                  ensure_ascii=False), passage, 'filing_text', event_id))
        db.execute('INSERT INTO studio_item_evidence VALUES (?,?,?,?,?,?) ON CONFLICT(item_id) DO NOTHING',
                   (item_id, pid, evidence_id, 'own_text', 'agent_excerpt', ts))
        record_event(db, pid, event_id)
    return item_id


def filings(pipeline, execution, http, project, names):
    """Announcements whose PDF text names the company; each saved once and reused afterwards."""
    from project_watch.studio.collection_pages import cninfo_page
    from project_watch.studio.pipeline import FILING_HOST, filing_passages

    pid = project['id']
    hits, errors = {}, []
    # Registered and trade names only: a learned Latin brand is a filter, not another search.
    for query in [n for n in names if n in names_for(project)][:2]:
        try:
            # Full-text search splits the query into words (a name matched hundreds of filings about
            # other companies); relevance order surfaces exact mentions, and only those are kept.
            page = cninfo_page(http, query, per_page=30, sort='nothing')
        except Exception as exc:
            if _passes(exc):
                raise
            errors.append(getattr(exc, 'code', type(exc).__name__))
            continue
        for item in page['items']:
            if any(name in f"{item.get('title') or ''} {item.get('snippet') or ''}" for name in names):
                hits.setdefault(item['extra']['source_identity'], item)
    missed = set(json.loads(execution.store.get_state(NO_MENTION + pid) or '[]'))
    saved, read = [], 0
    for identity, item in sorted(hits.items(), key=lambda kv: str(kv[1].get('published_at') or ''), reverse=True):
        key = 'agent-filing:' + digest([identity])
        known, _ = _head(execution.store, pid, key)
        if known:
            saved.append(known)
            file_news(execution.store, pid, item, known, names)
            continue
        if identity in missed or read >= FILING_READS or not item['url'].startswith('https://' + FILING_HOST + '/'):
            continue
        read += 1
        try:
            response = http.get(item['url'], timeout=30)
        except Exception as exc:
            if _passes(exc):
                raise
            errors.append(getattr(exc, 'code', type(exc).__name__))
            continue
        passages = ''
        if response.status == 200 and response.body.startswith(b'%PDF'):
            try:
                passages = filing_passages(response.body, names)
            except Exception:  # a malformed PDF is an unreadable source, nothing more
                passages = ''
        if passages:
            saved.append(_save(execution.store, pid, key, 'agent-stable-filing-v1', title=item['title'],
                               url=item['url'], published_at=str(item.get('published_at') or '')[:10],
                               text=passages, website=project.get('website')))
            file_news(execution.store, pid, item, saved[-1], names)
        elif response.status == 200:
            missed.add(identity)  # read once; it does not name the company in extractable text
    execution.store.set_state(NO_MENTION + pid, json.dumps(sorted(missed)[-500:]))
    return saved, {'announcements': len(hits), 'read': read, 'errors': errors[:5]}


def candidates(store, pid, names):
    """Homepages of this project's saved sources that present themselves as the official site."""
    from project_watch.studio import sitewatch as sw

    hits = []
    with closing(store._connect()) as db:
        for row in db.execute("SELECT title,snippet,url FROM studio_items WHERE project_id=? AND category='company' "
                              "AND url LIKE 'http%' ORDER BY collected_at DESC LIMIT 60", (pid,)):
            hits.append(dict(row))
        for (record,) in db.execute("SELECT v.record FROM studio_evidence_heads h JOIN studio_evidence_versions v "
                                    "ON v.id=h.evidence_version_id WHERE h.project_id=? AND v.source_key LIKE "
                                    "'agent-background:%'", (pid,)):
            evidence = json.loads(record)
            meta = evidence.get('source_metadata') or {}
            url = meta.get('url') or ''
            # A homepage Codex saved as company background is itself an official-site signal.
            root = urlsplit(url).path in ('', '/') and not urlsplit(url).query
            hits.append({'url': url, 'title': ('官网 ' if root else '') + (meta.get('title') or ''),
                         'snippet': (evidence.get('parts') or [{}])[0].get('text', '')[:300]})
    # A partner's or a newspaper's page names the company too; only a page calling itself the
    # official site may propose its homepage. The homepage must still carry the company name.
    official = [hit for hit in hits if _OFFICIAL.search(str(hit.get('title') or ''))]
    found = sw.official_candidates(official, names)
    # A site titled in its brand ("INFevo官网") need not repeat the Chinese name in the excerpt;
    # its homepage still has to carry the company name before it is adopted.
    for hit in official:
        url = sw.normalise_url(str(hit.get('url') or ''))
        host = urlsplit(url).hostname if url else None
        if host and not sw._not_official(host):
            home = _homepage(url)
            if home not in found:
                found.append(home)
    return found[:3]


def _homepage(url):
    parts = urlsplit(url)
    return f'{parts.scheme}://{parts.netloc}/'


def _same_page(record, blocks):
    old = (record or {}).get('parts', [{}])[0].get('text', '').split('\n')
    return bool(record) and difflib.SequenceMatcher(None, old, blocks).ratio() >= SITE_SAME


def website(pipeline, execution, project, names):
    """Snapshot the official site's pages; the text of each page becomes a public excerpt."""
    from project_watch.studio import monitor as mon
    from project_watch.studio import sitewatch as sw

    transport = getattr(pipeline.reader(), 'transport', None)
    if transport is None or not hasattr(transport, 'get_response'):
        return [], {'status': 'no_transport'}
    pid = project['id']
    discovery = mon.site_discovery(execution.store, pid)
    if discovery.get('status') == 'dismissed':
        return [], {'status': 'dismissed'}
    site_names = sw.site_names(project.get('short_name'), project.get('name'), project.get('legal_name'),
                               project.get('aliases'), names)
    home = project.get('website') or None
    tried = []
    if not home and not pipeline.monitor.pages(pid):
        tried = candidates(execution.store, pid, site_names)
        if not tried:
            return [], {'status': 'no_candidate'}
    pages = []
    report = mon.check_sites(pipeline.monitor, transport, pid, home, execution=execution,
                             candidates=tried or None, names=site_names, record_changes=False, force=True,
                             on_snapshot=lambda page, blocks: pages.append((page, blocks)))
    if report.get('found'):
        # Same record the classic round keeps, so the owner can see and dismiss the adopted site.
        execution.store.set_state(f'site_discovery:{pid}', json.dumps(
            {'checked_at': now(), 'names': site_names[:4], 'status': 'found', 'url': report['found'],
             'matched': report.get('matched', ''), 'tried': report.get('tried', []), 'via': 'agent_sources'},
            ensure_ascii=False))
    saved = []
    for page, blocks in pages:
        key = 'agent-site:' + digest([page['url']])
        known, record = _head(execution.store, pid, key)
        if known and _same_page(record, blocks):
            saved.append(known)  # footer dates and rotating lists do not make the page a new source
            continue
        text = '\n'.join(blocks)[:SITE_CHARS]
        if text.strip():
            saved.append(_save(execution.store, pid, key, 'agent-stable-site-v1',
                               title=f"公司官网 · {page['label']}", url=page['url'], published_at='',
                               text=text, website=_homepage(page['url'])))
    return saved, {'status': 'found' if report.get('found') else 'checked', 'pages': len(pages),
                   'site': report.get('found') or home or '', 'errors': report.get('errors', [])[:5]}


def collect(pipeline, execution, settings):
    """Evidence ids from both sources; the outcome is saved so a resumed job does not read again."""
    saved = execution.read_checkpoint(CHECKPOINT)
    if saved is not None:
        return saved
    pid = execution.job['project_id']
    project = execution.store.get_project(pid) or {}
    names = names_for(project, execution.store)
    evidence, outcome = [], {}
    if names:
        _, http, _, _ = pipeline.tools(settings, execution=execution)
        for name, read in (('filings', lambda: filings(pipeline, execution, http, project, names)),
                           ('site', lambda: website(pipeline, execution, project, names))):
            try:
                ids, outcome[name] = read()
            except Exception as exc:
                if _passes(exc):
                    raise
                ids, outcome[name] = [], {'status': 'failed', 'error': getattr(exc, 'code', type(exc).__name__)}
            evidence += ids
    result = {'evidence': sorted(set(evidence)), **outcome}
    execution.checkpoint(CHECKPOINT, result)
    return result
