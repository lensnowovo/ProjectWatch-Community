"""Portable, bounded Agent output contract; no model implementation or provider I/O."""

import ipaddress
import re
from collections import Counter
from datetime import date
from typing import Annotated, Literal
from urllib.parse import parse_qs, urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    TypeAdapter,
    ValidationError,
    model_serializer,
    model_validator,
)


class Record(BaseModel):
    model_config = ConfigDict(extra='forbid')


class ResultSource(Record):
    id: str = Field(min_length=1, max_length=60)
    kind: Literal['public', 'internal']
    title: str = Field(min_length=1, max_length=300)
    url: str = Field(default='', max_length=2000)
    source_id: str = Field(default='', max_length=100)
    locator: str = Field(default='', max_length=500)
    text: str = Field(default='', max_length=20000)
    read_scope: Literal['summary', 'partial', 'full'] = 'summary'
    published_at: date | None = None

    @model_validator(mode='after')
    def source_boundary(self):
        if self.kind == 'internal':
            if not self.source_id or not self.locator or self.url or self.text:
                raise ValueError('internal sources require stored source_id/locator, not supplied text or URL')
        else:
            parts = urlsplit(self.url)
            host = (parts.hostname or '').lower()
            if parts.scheme not in ('https', 'http') or not host or parts.username or parts.password:
                raise ValueError('public sources require a safe public http(s) URL')
            try:
                private = not ipaddress.ip_address(host).is_global
            except ValueError:
                private = host == 'localhost' or host.endswith(('.localhost', '.local', '.internal'))
            if private or any(k.lower() in ('api_key', 'apikey', 'token', 'access_token', 'key') for k in parse_qs(parts.query)):
                raise ValueError('private hosts or credential-bearing URLs are not public evidence')
            if self.source_id or self.locator:
                raise ValueError('public sources cannot claim private source locators')
        return self


class Claim(Record):
    text: str = Field(min_length=1, max_length=600)
    refs: list[str] = Field(min_length=1, max_length=8)


class CompanySection(Record):
    title: str = Field(min_length=1, max_length=60)
    points: list[Claim] = Field(min_length=1, max_length=12)


class CompanyResult(Record):
    one_liner: Claim
    summary: Claim
    sections: list[CompanySection] = Field(default_factory=list, max_length=12)
    highlights: list[Claim] = Field(default_factory=list, max_length=4)
    questions: list[str] = Field(default_factory=list, max_length=8)


class BriefResult(Record):
    headline: str = Field(min_length=1, max_length=160)
    tone: Literal['positive', 'neutral', 'watch', 'negative'] = 'neutral'
    summary: Claim
    watch: list[Claim] = Field(default_factory=list, max_length=8)


PublicPage = Literal['overview', 'external', 'trials', 'papers', 'patents', 'competition', 'chain',
                     'industry', 'policy', 'technology']


class PageResult(Record):
    sentences: list[Claim] = Field(default_factory=list, max_length=3)
    details: list[Claim] = Field(default_factory=list, max_length=12)

    @model_validator(mode='after')
    def opening(self):
        if not self.sentences or sum(len(s.text) for s in self.sentences) > 260:
            raise ValueError('page opening requires cited sentences up to 260 characters')
        return self


class ChainRelation(Record):
    target: str = Field(min_length=2, max_length=80)
    role: Literal['supplier', 'customer', 'partner', 'pilot_partner']
    basis: Claim


class NewsResult(Record):
    key: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=300)
    summary: str = Field(min_length=1, max_length=600)
    impact: str = Field(default='', max_length=600)
    category: Literal['company', 'competitor', 'industry', 'policy', 'paper', 'trial', 'patent', 'chain']
    importance: Literal['major', 'notable', 'routine'] = 'notable'
    event_at: date | None = None
    refs: list[str] = Field(min_length=1, max_length=8)


FoundationDirection = Literal['company', 'technology', 'competitor', 'chain', 'industry', 'policy']


class BackgroundEvidence(Record):
    direction: FoundationDirection
    refs: list[str] = Field(min_length=1, max_length=8)


class PositionResult(Record):
    verdict: Literal['leading', 'ahead', 'on_par', 'behind', 'lagging', 'unclear'] = 'unclear'
    confidence: Literal['high', 'medium', 'low'] = 'low'
    summary: str = Field(default='', max_length=300)
    supporting: list[Claim] = Field(default_factory=list, max_length=6)
    against: list[Claim] = Field(default_factory=list, max_length=6)
    peers: list[str] = Field(default_factory=list, max_length=8)
    change_if: list[str] = Field(default_factory=list, max_length=4)


class TechnologyResult(Record):
    route: str = Field(default='', max_length=100)
    maturity: Literal['frontier', 'advanced', 'mainstream', 'mature', 'dated', 'unclear'] = 'unclear'
    consensus: Literal['consensus', 'forming', 'contrarian', 'unclear'] = 'unclear'
    confidence: Literal['high', 'medium', 'low'] = 'low'
    summary: str = Field(default='', max_length=300)
    academic: list[Claim] = Field(default_factory=list, max_length=6)
    industry: list[Claim] = Field(default_factory=list, max_length=6)
    risks: list[Claim] = Field(default_factory=list, max_length=6)


class IndustryResult(Record):
    verdict: Literal['expanding', 'growing', 'stable', 'consolidating', 'cooling', 'unclear'] = 'unclear'
    confidence: Literal['high', 'medium', 'low'] = 'low'
    summary: str = Field(default='', max_length=300)
    drivers: list[Claim] = Field(default_factory=list, max_length=6)
    headwinds: list[Claim] = Field(default_factory=list, max_length=6)


class RingResult(Record):
    confidence: Literal['high', 'medium', 'low'] = 'low'
    summary: str = Field(default='', max_length=300)
    supporting: list[Claim] = Field(default_factory=list, max_length=6)
    against: list[Claim] = Field(default_factory=list, max_length=6)
    change_if: list[str] = Field(default_factory=list, max_length=4)


class OperationsResult(RingResult):
    verdict: Literal['improving', 'steady', 'pressured', 'unclear'] = 'unclear'


class ChainResult(RingResult):
    verdict: Literal['favorable', 'steady', 'pressured', 'unclear'] = 'unclear'


class DeepResult(Record):
    headline: str = Field(min_length=1, max_length=160)
    position: PositionResult = Field(default_factory=PositionResult)
    technology: TechnologyResult = Field(default_factory=TechnologyResult)
    industry: IndustryResult = Field(default_factory=IndustryResult)
    gaps: list[str] = Field(default_factory=list, max_length=8)
    # Omit absent extensions to preserve old payload hashes/idempotency receipts.
    operations: OperationsResult | None = None
    chain: ChainResult | None = None

    @model_serializer(mode='wrap')
    def omit_absent_rings(self, handler):
        # Supported across our declared Pydantic >=2.9 range (exclude_if is newer).
        result = handler(self)
        for key in ('operations', 'chain'):
            if result.get(key) is None:
                result.pop(key, None)
        return result


class MonitoringResults(Record):
    expected_version: Annotated[StrictInt, Field(ge=1)]
    idempotency_key: str = Field(min_length=1, max_length=100)
    producer: str = Field(min_length=1, max_length=60)
    sources: list[ResultSource] = Field(min_length=1, max_length=40)
    news: list[NewsResult] = Field(default_factory=list, max_length=40)
    company: CompanyResult | None = None
    brief: BriefResult | None = None
    deep: DeepResult | None = None
    pages: dict[PublicPage, PageResult] = Field(default_factory=dict)
    relations: list[ChainRelation] = Field(default_factory=list, max_length=40)
    background: list[BackgroundEvidence] = Field(default_factory=list, max_length=40)
    research_notes: str = Field(default='', max_length=4000)

    @model_serializer(mode='wrap')
    def omit_empty_extensions(self, handler):
        payload = handler(self)
        # Existing API idempotency hashes must retain the exact legacy shape.
        for key in ('pages', 'relations', 'background', 'research_notes'):
            if not payload.get(key):
                payload.pop(key, None)
        return payload

    @model_validator(mode='after')
    def known_references(self):
        ids = {s.id for s in self.sources}
        if len(ids) != len(self.sources) or len({n.key for n in self.news}) != len(self.news):
            raise ValueError('source IDs and news keys must be unique')
        def walk(value):
            if isinstance(value, dict):
                if 'refs' in value and any(ref not in ids for ref in value['refs']):
                    raise ValueError('unknown source reference')
                for item in value.values():
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
        walk(self.model_dump(exclude={'sources'}))
        public = {s.id for s in self.sources if s.kind == 'public'}
        if any(not set(n.refs) <= public for n in self.news) or any(not set(r.basis.refs) <= public for r in self.relations):
            raise ValueError('news can cite only public sources; internal analysis stays private')
        if (self.pages or self.relations) and ids != public:
            raise ValueError('use a separate public batch for page summaries and supply-chain relations')
        excerpt_ids = {s.id for s in self.sources if s.kind == 'public' and s.read_scope != 'summary' and s.text.strip()}
        if self.background and (ids != public or any(not set(row.refs) <= excerpt_ids for row in self.background)):
            raise ValueError('background evidence requires readable public excerpts in a public batch')
        if not (self.news or self.company or self.brief or self.deep or self.pages or self.relations or self.background):
            raise ValueError('a result bundle must include an output')
        if len(self.model_dump_json().encode()) > 512000:
            raise ValueError('result bundle exceeds 512 KiB')
        return self


def claim_refs(value):
    if isinstance(value, dict):
        yield from value.get('refs', ())
        for item in value.values():
            yield from claim_refs(item)
    elif isinstance(value, list):
        for item in value:
            yield from claim_refs(item)


_RESEARCH_LOG = re.compile(r'^(?:本轮[：:\s]*)?(?:已)?(?:执行|进行了|完成).{0,18}\d+\s*(?:次|条).{0,18}(?:搜索|查询|阅读)')


def research_log(text):
    return bool(_RESEARCH_LOG.search(text.strip()))


def draft_submission(raw):
    """Admit independently valid output. Return field paths and codes, never raw input."""
    rejected = []

    def reject(path, code):
        rejected.append({'field': path, 'code': code})

    if raw.keys() - MonitoringResults.model_fields.keys():
        reject('results', 'unknown_field')

    def parse(model, value, path, allowed=None):
        try:
            parsed = model.model_validate(value)
        except ValidationError as exc:
            for error in exc.errors(include_input=False, include_url=False, include_context=False):
                loc = '.'.join(map(str, error['loc'][:-1] if error['type'] == 'extra_forbidden' else error['loc']))
                reject(f'{path}.{loc}' if loc else path, error['type'])
            return None
        if allowed is not None and not set(claim_refs(parsed.model_dump())) <= allowed:
            reject(path + '.refs', 'unknown_source')
            return None
        return parsed

    def list_rows(key):
        rows = raw.get(key, [])
        if not isinstance(rows, list) or len(rows) > 40:
            reject(key, 'expected_batch_of_at_most_40_rows')
            return []
        return rows

    def unique(rows, model, path, *, identity=None, allowed=None):
        found = set()
        output = []
        for index, value in enumerate(rows):
            key = f'{path}.{index}'
            item = parse(model, value, key, allowed)
            if item is None:
                continue
            if identity is not None:
                ident = getattr(item, identity)
                if ident in found:
                    reject(key + '.' + identity, 'duplicate')
                    continue
                found.add(ident)
            output.append(item)
        return output

    source_rows = list_rows('sources')
    source_ids = Counter(row['id'] for row in source_rows
                         if isinstance(row, dict) and isinstance(row.get('id'), str))
    sources = []
    for index, value in enumerate(source_rows):
        if isinstance(value, dict) and isinstance(value.get('id'), str) and source_ids[value['id']] > 1:
            reject(f'sources.{index}.id', 'duplicate')
        elif source := parse(ResultSource, value, f'sources.{index}'):
            if source.kind == 'internal':
                reject(f'sources.{index}', 'public_evidence_required')
            else:
                sources.append(source)
    allowed = {s.id for s in sources}
    public = {s.id for s in sources if s.kind == 'public'}
    excerpts = {s.id for s in sources if s.id in public and s.read_scope != 'summary' and s.text.strip()}
    background = unique(list_rows('background'), BackgroundEvidence, 'background', allowed=excerpts)
    news = unique(list_rows('news'), NewsResult, 'news', identity='key', allowed=public)
    relation_items = [(index, relation) for index, row in enumerate(list_rows('relations'))
                      if (relation := parse(ChainRelation, row, f'relations.{index}', public))]
    relations = [relation for _, relation in relation_items]
    result = {k: raw[k] for k in ('expected_version', 'idempotency_key', 'producer') if k in raw}
    if 'research_notes' in raw:
        notes = raw['research_notes']
        if isinstance(notes, str) and len(notes) <= 4000:
            result['research_notes'] = notes
        else:
            reject('research_notes', 'expected_text_up_to_4000_characters')
    for key, model in (('company', CompanyResult), ('brief', BriefResult)):
        if raw.get(key) is not None:
            result[key] = parse(model, raw[key], key, allowed)
    if (brief := result.get('brief')) and research_log(brief.summary.text):
        result.setdefault('research_notes', brief.summary.text)
        result.pop('brief')
        reject('brief.summary', 'research_log_belongs_in_details')
    if isinstance(deep := raw.get('deep'), dict):
        if deep.keys() - DeepResult.model_fields.keys():
            reject('deep', 'unknown_field')
        accepted = {}
        for key, model in (('position', PositionResult), ('technology', TechnologyResult),
                           ('industry', IndustryResult), ('chain', ChainResult), ('operations', OperationsResult)):
            if deep.get(key) is not None and (section := parse(model, deep[key], f'deep.{key}', allowed)):
                accepted[key] = section
        if accepted:
            result['deep'] = parse(DeepResult, {
                **{k: deep[k] for k in ('headline', 'gaps') if k in deep}, **accepted,
            }, 'deep')
    elif deep is not None:
        reject('deep', 'expected_object')
    pages = {}
    for key, value in (raw['pages'].items() if isinstance(raw.get('pages'), dict) else ()):
        try:
            TypeAdapter(PublicPage).validate_python(key)
        except ValidationError:
            reject('pages', 'unknown_page')
            continue
        if page := parse(PageResult, value, f'pages.{key}', allowed):
            pages[key] = page
    if 'pages' in raw and not isinstance(raw['pages'], dict):
        reject('pages', 'expected_object')
    if not any((news, pages, relations, background, *(result.get(k) for k in ('company', 'brief', 'deep')))):
        return None, rejected or [{'field': 'results', 'code': 'no_valid_output'}], []
    result.update(news=news, pages=pages, relations=relations, background=background, sources=sources)
    used = set(claim_refs({key: value.model_dump() for key, value in result.items()
                          if isinstance(value, BaseModel)}))
    used.update(ref for item in [*news, *relations, *background, *pages.values()] for ref in claim_refs(item.model_dump()))
    result['sources'] = [source for source in sources if source.id in used]
    return parse(MonitoringResults, result, 'results'), rejected, [index for index, _ in relation_items]
