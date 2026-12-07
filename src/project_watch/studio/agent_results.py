"""Transactional external Agent reports. No model/search calls; system artifacts stay intact."""

import hashlib
import json
import re
import uuid
from contextlib import closing
from urllib.parse import urlsplit

from project_watch.studio import events
from project_watch.studio.agent_result_contracts import research_log
from project_watch.studio.agent_scope import scope_version
from project_watch.studio.application import AccessDenied, ProjectMissing, VersionConflict
from project_watch.studio.event_revisions import previous_memberships
from project_watch.studio.event_revisions import record as record_event
from project_watch.studio.store import now


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _state(db, key, value):
    db.execute('INSERT INTO studio_state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
               (key, _json(value)))


def _get(db, key, default=None):
    row = db.execute('SELECT value FROM studio_state WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default


_PRODUCT_ID = re.compile(r'(?<![a-z0-9])[a-z]{1,6}[0-9]{2,5}[a-z]?(?![a-z0-9])', re.I)
_LAUNCH = re.compile(r'开售|发售|上市|发布|推出|\b(?:launch(?:ed|es)?|release[ds]?)\b', re.I)
_MARKET = re.compile(r'日本|韩国|中国|美国|欧洲|英国|德国|法国|印度|澳大利亚|加拿大|东南亚|全球')
_QUALIFIER = re.compile(r'未|不|拟|将|否认|核准|取消|延期|初步|首次|再次|预售')
_LOCAL_LAUNCH = re.compile(r'[,，、：:]\s*([^,，、。;；]{2,24}?)(?:地区|区域)?(?:首发|首销|首售|开售)(?:[。！!]|$)')
_CONTRACT_PARTY = re.compile(r'(?:^|[与同和])([^与同和，。；、\s]{2,36}?)(?:签订|签署|签下|订立)')


def _different_assertions(a, summary_a, b, summary_b):
    left, right = a + ' ' + summary_a, b + ' ' + summary_b
    if events.conflicting(a, b) or events.conflicting(left, right):
        return True
    for pattern, first, second in ((_LOCAL_LAUNCH, a, b), (_CONTRACT_PARTY, left, right)):
        first_matches = {events.normalize(s) for s in pattern.findall(first)}
        second_matches = {events.normalize(s) for s in pattern.findall(second)}
        if first_matches and second_matches and first_matches.isdisjoint(second_matches):
            return True
    return False


def _same_event(news, previous, company, shared_url):
    """Require matching assertions or a specific product launch in the same article."""
    a, b = news.title, previous['title']
    if (_different_assertions(a, news.summary, b, previous['summary'])
            or events.event_stages(a) != events.event_stages(b)):
        return False
    if set(_QUALIFIER.findall(a)) != set(_QUALIFIER.findall(b)):
        return False
    if events.identity_supported(a, b):
        return True

    clean_a, clean_b = (events.headline_assertion(events.clean_headline(t)) for t in (a, b))
    if clean_a.replace('建设项目', '项目') == clean_b.replace('建设项目', '项目'):
        return True
    # Cross-language company prefixes are eligible only when tied to the
    # tracked company and the English prefix is part of the publisher host.
    prefix = re.match(r'^([a-z]{3,})(?=[一-鿿])', clean_a)
    latin, other = (clean_a, clean_b) if prefix else (clean_b, clean_a)
    prefix = re.match(r'^([a-z]{3,})(?=[一-鿿])', latin)
    host = urlsplit(shared_url).hostname or ''
    if prefix and any(label.startswith(prefix[1]) for label in host.split('.')):
        tail = latin[prefix.end():]
        if len(tail) >= 12 and other.endswith(tail):
            local = other[:-len(tail)]
            if len(local) >= 2 and any(events.normalize(name).startswith(local) for name in company if name):
                return True

    launch_a, launch_b = _LAUNCH.search(a), _LAUNCH.search(b)
    if not launch_a or not launch_b:
        return False
    prefix_a, prefix_b = a[:launch_a.start()], b[:launch_b.start()]
    markets = [set(_MARKET.findall(t)) for t in (prefix_a, prefix_b)]
    if markets[0] != markets[1] or any(_MARKET.search(t) for t in (a[launch_a.end():], b[launch_b.end():])):
        return False
    if events.normalize(prefix_a) != events.normalize(prefix_b):
        # A brand and its parent may be used as different subjects for the same
        # release. Require the tracked actor, explicit shared market and models.
        actors = [events.normalize(_MARKET.sub('', head)).rstrip('在') for head in (prefix_a, prefix_b)]
        names = {events.normalize(name) for name in company if name}
        if len(markets[0]) != 1 or not all(actor in names for actor in actors):
            return False
    products = [set(_PRODUCT_ID.findall(t.lower())) for t in (a, b)]
    if all(products) and products[0] != products[1]:
        return False
    combined = [set(_PRODUCT_ID.findall(t.lower())) for t in
                (a + ' ' + news.summary, b + ' ' + previous['summary'])]
    return any(products) and len(combined[0]) >= 2 and combined[0] == combined[1]


def _matching_event(db, project_id, producer, news, sources, company):
    if not news.event_at:
        return None
    urls = {sources[ref]['url'] for ref in news.refs}
    # Homepages cannot identify a specific article. Keep query parameters: some
    # publishers identify the document only by its query.
    urls = {url for url in urls if url and (urlsplit(url).path.strip('/') or urlsplit(url).query)}
    if not urls:
        return None
    slots = ','.join('?' for _ in urls)
    rows = db.execute(f"""SELECT DISTINCT e.id,e.title,e.summary,i.url FROM studio_events e
        JOIN studio_items i ON i.event_id=e.id AND i.project_id=e.project_id
        WHERE e.project_id=? AND e.event_at=? AND e.category=?
          AND i.key LIKE 'agent:%' AND i.url IN ({slots})
          AND json_extract(CASE WHEN json_valid(i.extra) THEN i.extra ELSE '{{}}' END,
                           '$.agent_result.producer')=?""",
        (project_id, news.event_at.isoformat(), news.category, *sorted(urls), producer))
    matches = {row['id'] for row in rows if _same_event(news, row, company, row['url'])}
    if not matches:
        # An announcement the stable sources already listed: the same PDF is the same document.
        matches = {row[0] for row in db.execute(
            f"SELECT DISTINCT event_id FROM studio_items WHERE project_id=? AND key LIKE 'filing:%' "
            f"AND url IN ({slots}) AND event_id IS NOT NULL", (project_id, *sorted(urls)))}
    # Existing history is untouched. A shared source can discuss multiple events.
    return next(iter(matches)) if len(matches) == 1 else None


def _merged_target(db, project_id, event_id):
    """Resolve explicit, still-active owner merges without moving the original item keys."""
    if not event_id:
        return None
    receipts = db.execute('SELECT before_state FROM studio_event_merge_receipts '
                          'WHERE project_id=? AND undone=0 ORDER BY rowid', (project_id,))
    for row in receipts:
        before = json.loads(row[0])
        if before.get('kind') != 'attachment' and event_id in before.get('versions', {}):
            event_id = before['target']
    return event_id


def _source_version(entry):
    return hashlib.sha256(_json({k: v for k, v in entry.items() if k != 'id'}).encode()).hexdigest()


def _prior_alias_sources(db, project_id, producer, news_key):
    for batch in reversed(_get(db, f'agent_result_history:{project_id}', [])):
        record = _get(db, f'agent_result_batch:{project_id}:{batch}')
        if not record or record['producer'] != producer:
            continue
        for entry in record['news']:
            if entry['key'] == news_key:
                return {source['url']: _source_version(source)
                        for ref in entry['refs'] if (source := record['sources'].get(ref))}
    return {}


def _save_relations(plan, db, project_id, relations, sources, company):
    saved, rejected = [], []
    names = {name.strip().casefold() for name in company if name and name.strip()}
    existing = {(row['relation_target'].strip().casefold(), row['relation_type']): row['id']
                for row in db.execute("SELECT id,relation_target,relation_type FROM studio_watchpoints WHERE project_id=? "
                                      "AND scope_kind='relation' AND visibility='public' AND status IN ('trial','active')",
                                      (project_id,))}
    for index, relation in relations:
        name = relation.target.strip()
        key = (name.casefold(), relation.role)
        refs = [sources[ref] for ref in relation.basis.refs]
        texts = [(ref['title'] + ' ' + ref['text']).casefold() for ref in refs]
        # Early Agent versions saved source titles and event descriptions but did
        # not retain excerpts. Reuse only the public project events linked to
        # these exact URLs, and keep the result explicitly at trial status.
        urls = [ref['url'] for ref in refs if not ref['text']]
        if urls:
            parameters = ','.join('?' for _ in urls)
            texts.extend((row['title'] + ' ' + row['summary']).casefold() for row in db.execute(
                "SELECT DISTINCT e.title,e.summary FROM studio_items i JOIN studio_events e ON e.id=i.event_id "
                "WHERE i.project_id=? AND e.project_id=i.project_id AND e.status NOT IN ('dismissed','merged') "
                f"AND e.category IN ('company','chain') AND i.url IN ({parameters})", (project_id, *urls),
            ))
        if name.casefold() in names or not any(name.casefold() in value and any(n in value for n in names) for value in texts):
            rejected.append({'field': f'relations.{index}.basis', 'code': 'both_parties_required_in_source'})
            continue
        if key in existing:
            saved.append(existing[key])
            continue
        db.execute('SAVEPOINT agent_relation')
        try:
            item = plan.add(project_id, {'text': name, 'label': name, 'queries': [name],
                'axis': 'customer' if relation.role == 'customer' else 'partners',
                'scope_kind': 'relation', 'relation_type': relation.role, 'relation_target': name,
                'status': 'trial', 'reason': relation.basis.text, 'current_state': relation.basis.text,
                'sources': '、'.join(ref['url'] for ref in refs)}, actor='agent', origin='draft',
                visibility='public', reason=relation.basis.text, db=db)
        except ValueError:
            db.execute('ROLLBACK TO agent_relation')
            rejected.append({'field': f'relations.{index}', 'code': 'relation_not_accepted'})
        else:
            existing[key] = item['id']
            saved.append(item['id'])
        finally:
            db.execute('RELEASE agent_relation')
    return list(dict.fromkeys(saved)), rejected


def submit(service, project_id, body, token, *, plan=None, draft_hash=None, rejected=(), relation_indices=None):
    store = service.store
    payload = draft_hash or hashlib.sha256(body.model_dump_json().encode()).hexdigest()
    with closing(store._connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        grant = service._authorize(db, token, project_id, 'write')
        actor = grant['id']
        old = db.execute('SELECT payload_hash,receipt FROM studio_operations WHERE instance_id=? AND project_id=? '
                         'AND actor=? AND idempotency_key=?',
                         (service.instance_id, project_id, actor, body.idempotency_key)).fetchone()
        if old:
            if old['payload_hash'] != payload:
                raise VersionConflict('idempotency key already used with another payload')
            return json.loads(old['receipt'])
        project = db.execute('SELECT config_version,status,legal_name,short_name,aliases,website,projects.name FROM studio_projects '
                             'JOIN projects ON projects.id=studio_projects.project_id WHERE project_id=?', (project_id,)).fetchone()
        if not project or project['status'] == 'removed':
            raise ProjectMissing('active project identity required')
        if project['config_version'] != body.expected_version:
            raise VersionConflict('project configuration changed; read current version')
        sources = {}
        internal = any(s.kind == 'internal' for s in body.sources)
        if internal and not grant['allow_internal']:
            raise AccessDenied('internal analysis requires explicit internal grant')
        if body.relations and (internal or plan is None):
            raise ValueError('submit public relationship proposals in an independent public batch')
        for source in body.sources:
            entry = source.model_dump(mode='json')
            if source.kind == 'internal':
                row = db.execute('SELECT s.reference,f.text FROM sources s JOIN document_fragments f ON f.source_id=s.id '
                                 'WHERE s.id=? AND s.project_id=? AND f.locator=? LIMIT 1',
                                 (source.source_id, project_id, source.locator)).fetchone()
                if not row:
                    raise ValueError('internal source/locator is not a parsed document in this project')
                entry.update(title=row['reference'], text=row['text'], read_scope='partial')
            sources[source.id] = entry
        company = [project['legal_name'], project['short_name'], *json.loads(project['aliases'] or '[]')]
        ts = now()
        origin = {'kind':'agent', 'producer':body.producer, 'received_at':ts}
        from project_watch.studio.agent_analysis import register_background, register_excerpt

        event_ids = {}
        model_evidence = set()
        # Public events only. Interpretations never become private revenue/funding facts.
        for news in body.news:
            key = 'agent_event:' + project_id + ':' + hashlib.sha256((body.producer + ':' + news.key).encode()).hexdigest()
            existing_id = _get(db, key)
            alias_key = key + ':matched'
            prior_match = None if existing_id else _get(db, alias_key)
            matched_id = prior_match
            if prior_match:
                prior = db.execute('SELECT title,summary,category,event_at FROM studio_events '
                                   'WHERE project_id=? AND id=?', (project_id, prior_match)).fetchone()
                anchor_url = sources[news.refs[0]]['url'] if news.refs else ''
                if prior and (news.category != prior['category']
                              or (news.event_at and prior['event_at'] and news.event_at.isoformat() != prior['event_at'])
                              or not _same_event(news, prior, company, anchor_url)):
                    matched_id = None  # A replay of a previously misjoined assertion can now stand on its own.
            version_key = key + ':source-versions'
            versions = _get(db, version_key)
            if versions is None:
                versions = _prior_alias_sources(db, project_id, body.producer, news.key) if prior_match else {}
            if not existing_id and not prior_match:
                matched_id = _matching_event(db, project_id, body.producer, news, sources, company)
                if matched_id:
                    _state(db, alias_key, matched_id)
            original_id = existing_id or matched_id
            event_id = _merged_target(db, project_id, original_id) or uuid.uuid4().hex
            event_ids[news.key] = event_id
            if matched_id and db.execute(
                    "SELECT 1 FROM studio_events WHERE project_id=? AND id=? AND status='dismissed'",
                    (project_id, event_id)).fetchone():
                continue  # A repeated report must not undo the owner's dismissal.
            if existing_id and existing_id == event_id:
                record_event(db, project_id, event_id)
                rating = db.execute("SELECT after FROM studio_feedback WHERE event_id=? AND kind='importance' "
                                    "ORDER BY created_at DESC,rowid DESC LIMIT 1", (event_id,)).fetchone()
                db.execute('UPDATE studio_events SET title=?,summary=?,impact=?,category=?,importance=?,event_at=?,updated_at=? '
                           'WHERE id=? AND project_id=?',
                           (news.title,news.summary,news.impact,news.category,rating[0] if rating else news.importance,
                            news.event_at.isoformat() if news.event_at else None,ts,event_id,project_id))
            elif not original_id:
                db.execute('INSERT INTO studio_events (id,project_id,title,summary,impact,category,importance,event_at,created_at,updated_at,notified_at) '
                           'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                           (event_id,project_id,news.title,news.summary,news.impact,news.category,news.importance,
                            news.event_at.isoformat() if news.event_at else None,ts,ts,ts))
                _state(db, key, event_id)
            for ref_id in news.refs:
                src = sources[ref_id]
                prior = versions.get(src['url'])
                source_changed = prior is not None and prior != _source_version(src)
                source_scope = 'matched:' + matched_id if matched_id else key
                item_key = 'agent:' + hashlib.sha256((source_scope + ':' + src['url']).encode()).hexdigest()
                existing_items = [row[0] for row in db.execute('SELECT id FROM studio_items WHERE project_id=? AND key=?',
                                                              (project_id, item_key))]
                if matched_id and existing_items and not source_changed:
                    continue
                shared = db.execute(
                        "SELECT id,key FROM studio_items WHERE project_id=? AND event_id=? AND url=? "
                        "ORDER BY id", (project_id, event_id, src['url'])).fetchone()
                if not existing_items and shared:
                    # A new alias must not modify prior evidence. A later correction of a
                    # source it already submitted writes a new immutable revision.
                    if not prior_match or not source_changed or not shared['key'].startswith('agent:'):
                        continue
                    existing_items, item_key = [shared['id']], shared['key']
                previous_events = previous_memberships(db, project_id, existing_items)
                extra = {'agent_result':origin, 'read_scope':src['read_scope'], 'source_published_at':src['published_at'],
                         'assertion':'Agent-submitted source extraction, not server-fetched verification'}
                item_id = db.execute('INSERT INTO studio_items (id,project_id,key,category,title,url,source,snippet,published_at,collected_at,'
                           'triaged,relevant,importance,summary,impact,extra,body,body_status,event_id) '
                           'VALUES (?,?,?,?,?,?,?,?,?,?,1,1,?,?,?,?,?,?,?) ON CONFLICT(project_id,key) DO UPDATE SET '
                           'title=excluded.title,source=excluded.source,snippet=excluded.snippet,category=excluded.category,'
                           'importance=excluded.importance,'
                           'published_at=excluded.published_at,summary=excluded.summary,impact=excluded.impact,'
                           'extra=excluded.extra,body=excluded.body,body_status=excluded.body_status RETURNING id',
                           (uuid.uuid4().hex,project_id,item_key,news.category,src['title'],src['url'],src['title'],src['text'][:600],
                            src['published_at'],ts,news.importance,news.summary,news.impact,_json(extra),src['text'],
                            'search_summary' if src['read_scope']=='summary' else 'agent_excerpt',event_id)).fetchone()[0]
                if not internal:
                    evidence_id = register_excerpt(store, db, project_id, item_id, src, project['website'])
                    if evidence_id:
                        model_evidence.add((evidence_id, news.category))
                for previous_event in previous_events:
                    record_event(db, project_id, previous_event)
            _state(db, version_key, {sources[ref]['url']: _source_version(sources[ref]) for ref in news.refs})
            record_event(db, project_id, event_id)
        relations, relation_rejected = _save_relations(
            plan, db, project_id,
            zip(relation_indices if relation_indices is not None else range(len(body.relations)), body.relations, strict=True),
            sources, [project['name'], *company],
        ) if body.relations else ([], [])
        background = {(register_background(store, db, project_id, row.direction, sources[ref], project['website']),
                       row.direction) for row in body.background for ref in row.refs}
        model_evidence.update(background)
        record = {'id':uuid.uuid4().hex, 'producer':body.producer, 'actor':actor, 'received_at':ts,
                  'visibility':'internal' if internal else 'public', 'sources':sources,
                  'company':body.company.model_dump() if body.company else None,
                  'brief':body.brief.model_dump() if body.brief else None,
                  'deep':body.deep.model_dump() if body.deep else None, 'event_ids':event_ids,
                  'news':[{'key':n.key, 'title':n.title, 'category':n.category,
                           'event_at':n.event_at.isoformat() if n.event_at else None, 'refs':n.refs}
                          for n in body.news]}
        if body.pages:
            record['pages'] = {key: page.model_dump(mode='json') for key, page in body.pages.items()}
        if background:
            record['background'] = sorted(background)
        if model_evidence:
            record['model_evidence'] = sorted(model_evidence)
        if body.research_notes:
            record['research_notes'] = body.research_notes
        if relations:
            record['relation_ids'] = relations
        if not (body.news or body.company or body.brief or body.deep or body.pages or relations or background):
            return {'instance_id':service.instance_id, 'schema_version':1, 'project_id':project_id,
                    'saved': False, 'rejected': [*rejected, *relation_rejected]}
        _state(db, f'agent_result_batch:{project_id}:{record["id"]}', record)
        history = _get(db, f'agent_result_history:{project_id}', [])
        history.append(record['id'])
        _state(db, f'agent_result_history:{project_id}', history)
        _state(db, f'agent_results:{project_id}', record)
        db.execute('UPDATE studio_projects SET config_version=config_version+1 WHERE project_id=?', (project_id,))
        receipt = {'instance_id':service.instance_id, 'schema_version':1,'project_id':project_id,
                   'operation_id':uuid.uuid4().hex,'version':project['config_version']+1,
                   'saved':True,'operation_status':'completed','job_status':'not_requested','job_id':None,
                   'batch_id':record['id'],'news_count':len(event_ids),'actor':actor}
        if draft_hash or body.pages or relations or background:
            receipt.update(pages=list(body.pages), judgment_sections=judgment_sections(record),
                           scope_version=scope_version(db, project_id, grant['allow_internal']),
                           relations_count=len(relations), rejected=[*rejected, *relation_rejected])
        db.execute('INSERT INTO studio_operations VALUES (?,?,?,?,?,?,?,?)',
                   (receipt['operation_id'],project_id,service.instance_id,actor,body.idempotency_key,payload,_json(receipt),ts))
        return receipt


def history(store, project_id, *, include_internal=False):
    with closing(store._connect()) as db:
        ids = _get(db, f'agent_result_history:{project_id}', [])
        out = []
        for batch_id in reversed(ids):
            record = _get(db, f'agent_result_batch:{project_id}:{batch_id}')
            if record and (include_internal or record['visibility']=='public'):
                out.append({k:record[k] for k in ('id','producer','received_at','visibility')})
        return {'items':out[:100], 'truncated':len(out)>100}


def current(store, project_id, *, include_internal=False):
    """Read the newest permitted result, so a conversation can revise its own work."""
    with closing(store._connect()) as db:
        for batch_id in reversed(_get(db, f'agent_result_history:{project_id}', [])):
            record = _get(db, f'agent_result_batch:{project_id}:{batch_id}')
            if record and (include_internal or record['visibility']=='public'):
                return {k:v for k,v in record.items() if k!='actor'}
    return None


def latest(store, project_id, artifact):
    with closing(store._connect()) as db:
        for batch_id in reversed(_get(db, f'agent_result_history:{project_id}', [])):
            record = _get(db, f'agent_result_batch:{project_id}:{batch_id}')
            if record and record.get(artifact):
                return record
    return None


def recent_news_context(store, project_id, *, include_internal=False):
    """Recent identifiers across writebacks, including rounds split into multiple batches."""
    news = {}
    with closing(store._connect()) as db:
        for batch_id in reversed(_get(db, f'agent_result_history:{project_id}', [])):
            record = _get(db, f'agent_result_batch:{project_id}:{batch_id}')
            if not record or not record['news'] or (record['visibility'] != 'public' and not include_internal):
                continue
            for row in record['news']:
                news.setdefault((record['producer'], row['key']), {
                    **{k: row[k] for k in ('key', 'title', 'category', 'event_at')},
                    'urls': [record['sources'][ref]['url'] for ref in row['refs']],
                })
            if len(news) >= 80:
                break
    return sorted(news.values(), key=lambda row: row['event_at'] or '', reverse=True)[:80]


def judgment_sections(record):
    deep = record.get('deep') or {}
    evidence_fields = {'position': ('supporting', 'against'), 'technology': ('academic', 'industry', 'risks'),
                       'industry': ('drivers', 'headwinds'), 'chain': ('supporting', 'against')}
    return [section for section, fields in evidence_fields.items() if (part := deep.get(section))
            and part.get('summary') and any(part.get(field) for field in fields)]


def run_operation(db, project_id, receipt, started_at):
    operation_id = receipt.get('operation_id')
    if not isinstance(operation_id, str) or not operation_id:
        return None
    operation = db.execute('SELECT receipt,created_at FROM studio_operations WHERE operation_id=? AND project_id=?',
                           (operation_id, project_id)).fetchone()
    if not operation or operation['created_at'] < started_at:
        return None
    saved = json.loads(operation['receipt'])
    return saved if saved == receipt else None


def confirmed_result_batch(db, project_id, receipt, started_at):
    saved = run_operation(db, project_id, receipt, started_at)
    if saved and isinstance(saved.get('batch_id'), str):
        return _get(db, f'agent_result_batch:{project_id}:{saved["batch_id"]}')
    return None


def confirmed_public_batches(db, project_id, receipts, started_at):
    """Resolve the collector's receipts to public batches written during this run."""
    seen = set()
    for receipt in receipts:
        batch = confirmed_result_batch(db, project_id, receipt, started_at)
        if batch and batch['visibility'] == 'public' and batch['id'] not in seen:
            seen.add(batch['id'])
            yield batch

def round_delivery(store, project_id, receipts):
    """Associate this process's confirmed writebacks with persisted operation receipts."""
    news, pages, sections, relations, notes = set(), set(), set(), set(), []
    brief = False
    confirmed = 0
    with closing(store._connect()) as db:
        for receipt in receipts:
            batch_id = receipt.get('batch_id')
            if not isinstance(batch_id, str) or not batch_id:
                continue
            op = db.execute('SELECT receipt FROM studio_operations WHERE operation_id=? AND project_id=?',
                            (receipt.get('operation_id'), project_id)).fetchone()
            if not op or json.loads(op[0]).get('batch_id') != batch_id:
                continue
            batch = _get(db, f'agent_result_batch:{project_id}:{batch_id}')
            if not batch:
                continue
            confirmed += 1
            news.update(batch['event_ids'].values())
            pages.update(batch.get('pages', {}))
            sections.update(judgment_sections(batch))
            relations.update(batch.get('relation_ids', ()))
            summary = ((batch.get('brief') or {}).get('summary') or {}).get('text', '')
            brief |= bool(summary and not research_log(summary))
            note = batch.get('research_notes') or (summary if research_log(summary) else '')
            if note and note not in notes:
                notes.append(note)
    expected_pages = {'overview', 'external', 'competition', 'chain', 'industry', 'policy', 'technology'}
    complete = brief and expected_pages <= pages and len(sections) == 4 and bool(relations)
    return {'state': 'complete' if complete else 'partial' if confirmed else 'unverified',
            'news': len(news), 'pages': sorted(pages), 'judgments': sorted(sections),
            'relations': len(relations), 'brief': brief, 'research_notes': notes}


def _origin(record):
    return {'kind':'agent','producer':record['producer'],'received_at':record['received_at'],'batch_id':record['id']}


def _refs(record, ids):
    out = []
    for code in ids:
        src = record['sources'][code]
        ref = {'code':code,'kind':src['kind'],'label':src['title'],'text':src['title'],
               'date':src.get('published_at') or '', 'read_scope':src['read_scope']}
        if src['kind']=='internal':
            ref.update(source_id=src['source_id'],source_name=src['title'],locator=src['locator'])
        else:
            ref.update(url=src['url'],source=src['title'],source_id='',source_name=src['title'],locator='')
        out.append(ref)
    return out


def company_view(record):
    company = record['company']
    def point(claim):
        return {'text':claim['text'], 'refs':_refs(record,claim['refs'])}
    return {'one_liner':company['one_liner']['text'],'summary':company['summary']['text'],
            'sections':[{'title':s['title'],'points':[point(p) for p in s['points']]} for s in company['sections']],
            'highlights':[point(p) for p in company['highlights']], 'risks':[], 'milestones':[],
            'questions':company['questions'],'documents':len({s['source_id'] for s in record['sources'].values() if s['kind']=='internal'}),
            'updated_at':record['received_at'], 'origin':_origin(record)}


def brief_view(record, store=None, project_id=None):
    brief = record['brief']
    summary = brief['summary']['text']
    refs = brief['summary']['refs']
    notes = record.get('research_notes', '')
    details = []
    if research_log(summary):
        notes = notes or summary
        summary = ''
        refs = []
        if store is not None:
            # Legacy process-only briefs get a cited saved company event, never a synthesized new judgment.
            with closing(store._connect()) as db:
                candidates = []
                for news in record['news']:
                    if news['category'] != 'company':
                        continue
                    event = db.execute('SELECT title,summary,impact,importance,event_at FROM studio_events '
                                       "WHERE project_id=? AND id=? AND updated_at=? AND status!='dismissed'",
                                       (project_id, record['event_ids'].get(news['key']), record['received_at'])).fetchone()
                    if event and event['summary']:
                        candidates.append((event, news['refs']))
                candidates.sort(key=lambda pair: (pair[0]['importance'] == 'major', pair[0]['event_at'] or ''), reverse=True)
            if candidates:
                event, refs = candidates[0]
                title = event['title'].strip()
                if title and title[-1] not in '.。!?！？':
                    title += '。' if re.search('[\u3400-\u9fff]', title) else '.'
                summary = ' '.join(text for text in (title, event['impact'].strip()) if text)
                if event['summary'] and event['summary'].strip() != event['title'].strip():
                    details.append({'text': event['summary'], 'refs': _refs(record, refs)})
    return {'headline':brief['headline'],'summary':summary,'tone':brief['tone'],
            'watch':[{'text':p['text'],'refs':_refs(record,p['refs'])} for p in brief['watch']],
            'changes':[],'updated_at':record['received_at'],'origin':_origin(record),
            'summary_refs':_refs(record,refs),'summary_details':details,'research_notes':notes}


def deep_view(record):
    data = record['deep']
    def section(raw, keys, mapping=None):
        out = dict(raw)
        for key in keys:
            out[(mapping or {}).get(key,key)] = [{'text':p['text'],'refs':_refs(record,p['refs'])} for p in raw[key]]
            if mapping and key in mapping:
                out.pop(key)
        evidence = [p for key in keys for p in raw[key]]
        distinct = {(record['sources'][ref]['source_id'] or record['sources'][ref]['url'])
                    for p in evidence for ref in p['refs']}
        if not evidence:
            for field in ('verdict','maturity','consensus'):
                if field in out:
                    out[field] = 'unclear'
        if len(distinct)<2:
            out['confidence']='low'
        elif len(distinct)<3 and out['confidence']=='high':
            out['confidence']='medium'
        return out
    position = section(data['position'], ('supporting','against'), {'supporting':'for'})
    technology = section(data['technology'], ('academic','industry','risks'))
    if not technology['academic'] and not technology['industry']:
        technology['consensus']='unclear'
    industry = section(data['industry'], ('drivers','headwinds'))
    rings = {key: section(data[key], ('supporting','against'), {'supporting':'for'})
             for key in ('operations','chain') if data.get(key) is not None}
    refs = {r['code']:r for s in (position,technology,industry,*rings.values()) for v in s.values() if isinstance(v,list)
            for p in v if isinstance(p,dict) for r in p.get('refs',[])}
    counts = {'D':sum(s['kind']=='internal' for s in record['sources'].values()),
              'E':sum(s['kind']=='public' for s in record['sources'].values())}
    return {'analysis':{'headline':data['headline'],'position':position,'technology':technology,'industry':industry,
                        **rings,'gaps':data['gaps'],'cited':list(refs.values())},
            'generated_at':record['received_at'],'fingerprint':record['id'],'counts':{k:v for k,v in counts.items() if v},
            'total':len(record['sources']),'model':record['producer'],'origin':_origin(record)}


def project_projection(store, project_id, result):
    for name, transform, field in (('company',company_view,'profile'),
                                    ('brief',lambda record: brief_view(record, store, project_id),'brief')):
        record = latest(store, project_id, name)
        current = result.get(field)
        if record and (not current or current.get('updated_at','') <= record['received_at']):
            result[field] = transform(record)
    with closing(store._connect()) as db:
        published = result.setdefault('page_summaries', {})
        brief = result.get('brief') or {}
        if ((brief.get('origin') or {}).get('kind') == 'agent' and brief.get('summary')
                and (published.get('brief') or {}).get('date', '') < brief['updated_at']):
            published['brief'] = {'text': brief['summary'], 'refs': brief['summary_refs'],
                                  'details': brief['summary_details'], 'date': brief['updated_at'],
                                  'origin': brief['origin']}
        for batch in reversed(_get(db, f'agent_result_history:{project_id}', [])):
            record = _get(db, f'agent_result_batch:{project_id}:{batch}')
            if not record or record['visibility'] != 'public':
                continue
            for subject, page in record.get('pages', {}).items():
                if (published.get(subject) or {}).get('date', '') >= record['received_at']:
                    continue
                published[subject] = {'text':' '.join(s['text'] for s in page['sentences']),
                    'refs': _refs(record, list(dict.fromkeys(ref for s in page['sentences'] for ref in s['refs']))),
                    'details': [{'text':s['text'],'refs':_refs(record,s['refs'])} for s in page['details']],
                    'date':record['received_at'], 'origin':_origin(record)}
    return result


def insight_projection(store, project_id, current):
    sections = {'position', 'technology', 'industry', 'chain', 'operations'}
    section_versions = (current or {}).get('section_versions', {})
    selected = None
    with closing(store._connect()) as db:
        for batch_id in reversed(_get(db, f'agent_result_history:{project_id}', [])):
            record = _get(db, f'agent_result_batch:{project_id}:{batch_id}')
            if not record or not record.get('deep'):
                continue
            if current and not section_versions and current.get('generated_at', '') > record['received_at']:
                break
            available = judgment_sections(record)
            operations = record['deep'].get('operations') or {}
            if operations.get('summary') and (operations.get('supporting') or operations.get('against')):
                available.append('operations')
            eligible = [name for name in sections.intersection(available)
                        if (section_versions.get(name, {}).get('generated_at') or '') <= record['received_at']]
            if section_versions and not eligible:
                continue
            view = deep_view(record)
            if selected is None:
                selected = ({**current, 'analysis': dict(current['analysis']), 'section_versions': dict(section_versions)}
                            if section_versions else view)
            for section in eligible:
                selected['analysis'][section] = view['analysis'][section]
                if section_versions:
                    selected['section_versions'][section] = {
                        'generated_at': record['received_at'], 'version_id': record['id'], 'status': 'current',
                    }
                sections.remove(section)
            if not sections:
                break
    if selected is None:
        return current
    if current:
        for section in sections:
            prior = current.get('analysis', {}).get(section) or {}
            if prior.get('summary'):
                selected['analysis'][section] = prior
    refs = [ref for section in ('position', 'technology', 'industry', 'chain', 'operations')
            for items in selected['analysis'].get(section, {}).values() if isinstance(items, list)
            for claim in items if isinstance(claim, dict) for ref in claim.get('refs', [])]
    selected['analysis']['cited'] = list({(ref.get('url'), ref.get('source_id'), ref.get('locator')): ref
                                           for ref in refs}.values())
    if sections != {'position', 'technology', 'industry', 'chain', 'operations'} and refs:
        kinds = ('D' if ref.get('kind') == 'internal' else 'E' for ref in selected['analysis']['cited'])
        selected['counts'] = {}
        for kind in kinds:
            selected['counts'][kind] = selected['counts'].get(kind, 0) + 1
        selected['total'] = len(selected['analysis']['cited'])
    return selected


def insight_history(store, project_id, existing):
    entries = list(existing)
    with closing(store._connect()) as db:
        for batch_id in _get(db, f'agent_result_history:{project_id}', []):
            record = _get(db, f'agent_result_batch:{project_id}:{batch_id}')
            if record and record.get('deep'):
                analysis = deep_view(record)['analysis']
                entries.append({'generated_at':record['received_at'],'headline':analysis['headline'],
                                'position':analysis['position']['verdict'],'maturity':analysis['technology']['maturity'],
                                'consensus':analysis['technology']['consensus'],'industry':analysis['industry']['verdict'],
                                'origin':_origin(record)})
    return sorted(entries,key=lambda e:e['generated_at'],reverse=True)[:10]
