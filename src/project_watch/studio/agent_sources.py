"""Stable public sources read alongside a Codex round: cninfo announcements and the official website.

Codex rounds relied on open web search only. These two sources are fixed: cninfo full-text search
finds announcements by listed partners or the company itself that name it, and the official
website's home/news/product/team/careers pages carry the basics a profile needs. Every request
goes through the analysis job's journal, so a resumed job replays instead of sending again.
Results are saved as public excerpts and admitted to the same job's analysis snapshot.
"""

import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

from project_watch.studio.monitoring_contracts import EvidenceInput, EvidencePart
from project_watch.studio.provenance import provenance
from project_watch.studio.store import digest

CHECKPOINT = 'agent-stable-sources-v1'
FILING_READS = 6  # new announcement PDFs read per round
FILING_DAYS = 365
SITE_CHARS = 6000


def names_for(project):
    from project_watch.studio.agent_analysis import trade_name
    from project_watch.studio.pipeline import company_names

    names = company_names(project)
    for key in ('legal_name', 'name'):
        short = trade_name(project.get(key))
        if short and short not in names:
            names.append(short)
    return names


def _save(store, pid, source_key, version, *, title, url, published_at, text, website, read_scope='partial'):
    return store.evidence.save(EvidenceInput(
        project_id=pid, source_key=source_key, extraction_version=version,
        source_type='public_page', visibility='public', read_scope=read_scope,
        source_metadata={'title': title[:300], 'url': url, 'published_at': published_at},
        **provenance(url, text, company_website=website or ''),
        parts=[EvidencePart(locator_kind='stored_text', locator='Stable public excerpt', text=text)]))['id']


def _existing(store, pid, source_key):
    with closing(store._connect()) as db:
        row = db.execute('SELECT evidence_version_id FROM studio_evidence_heads WHERE project_id=? AND source_key=?',
                         (pid, source_key)).fetchone()
    return row[0] if row else None


def filings(pipeline, execution, http, project, names):
    """Announcements whose PDF text names the company; each saved once, reused afterwards."""
    from project_watch.studio.collection_pages import cninfo_page
    from project_watch.studio.http import HttpError
    from project_watch.studio.pipeline import FILING_HOST, filing_passages

    pid = project['id']
    end = datetime.now(UTC).date()
    start = (end - timedelta(days=FILING_DAYS)).isoformat()
    queries = list(dict.fromkeys(name for name in names if len(name) >= 3))[:2]
    hits, errors = {}, []
    for query in queries:
        try:
            page = cninfo_page(http, query, start=start, end=end.isoformat())
        except HttpError as exc:
            if exc.code in ('request_outcome_unknown', 'request_budget', 'project_paused'):
                raise
            errors.append(exc.code)
            continue
        for item in page['items']:
            hits.setdefault(item['extra']['source_identity'], item)
    saved, read = [], 0
    for identity, item in sorted(hits.items(), key=lambda kv: str(kv[1].get('published_at') or ''), reverse=True):
        key = 'agent-filing:' + digest([identity])
        known = _existing(execution.store, pid, key)
        if known:
            saved.append(known)
            continue
        if read >= FILING_READS or not item['url'].startswith('https://' + FILING_HOST + '/'):
            continue
        read += 1
        try:
            response = http.get(item['url'], timeout=30)
            if response.status != 200 or not response.body.startswith(b'%PDF'):
                continue
            passages = filing_passages(response.body, names)
        except HttpError as exc:
            if exc.code in ('request_outcome_unknown', 'request_budget', 'project_paused'):
                raise
            errors.append(exc.code)
            continue
        except Exception:  # an unreadable PDF is skipped, not a failed round
            continue
        if passages:
            saved.append(_save(execution.store, pid, key, 'agent-stable-filing-v1', title=item['title'],
                               url=item['url'], published_at=str(item.get('published_at') or '')[:10],
                               text=passages, website=project.get('website')))
    return saved, {'announcements': len(hits), 'read': read, 'errors': errors[:5]}


def candidates(store, pid, names):
    """Homepages named by this project's saved public sources (Codex news and background)."""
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
            hits.append({'url': meta.get('url') or '', 'title': meta.get('title') or '',
                         'snippet': (evidence.get('parts') or [{}])[0].get('text', '')[:300]})
    return sw.official_candidates(hits, names)


def _homepage(url):
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    return f'{parts.scheme}://{parts.netloc}/'


def website(pipeline, execution, project, names):
    """Snapshot the official site's pages; the text of each page becomes a public excerpt."""
    from project_watch.studio import monitor as mon
    from project_watch.studio import sitewatch as sw

    transport = getattr(pipeline.reader(), 'transport', None)
    if transport is None or not hasattr(transport, 'get_response'):
        return [], {'status': 'no_transport'}
    pid = project['id']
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
    saved = []
    for page, blocks in pages:
        text = '\n'.join(blocks)[:SITE_CHARS]
        if text.strip():
            saved.append(_save(execution.store, pid, 'agent-site:' + page['url'][:400], 'agent-stable-site-v1',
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
    names = names_for(project)
    _, http, _, _ = pipeline.tools(settings, execution=execution)
    evidence, outcome = [], {}
    if names:
        ids, outcome['filings'] = filings(pipeline, execution, http, project, names)
        evidence += ids
        ids, outcome['site'] = website(pipeline, execution, project, names)
        evidence += ids
    result = {'evidence': sorted(set(evidence)), **outcome}
    execution.checkpoint(CHECKPOINT, result)
    return result
