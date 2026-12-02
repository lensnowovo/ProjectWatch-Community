"""Group reports of the same real-world event across outlets.

Deterministic identity first (exact assertions or explicit business keys),
then an optional model check for ambiguous pairs. Reports whose amounts, rounds
or dates disagree are never merged, so a 2亿 and a 5亿 round stay separate.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlsplit

MERGE_SIMILARITY = 0.5
ASK_SIMILARITY = 0.22
WINDOW = timedelta(hours=72)
SALES_WINDOW = timedelta(days=120)
RANK = {"major": 0, "notable": 1, "routine": 2}

_PUNCT = re.compile(r"[\s\W_]+", re.UNICODE)
_AMOUNT = re.compile(r"((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(亿|千万|百万|万|billion|million|bn|m)(?![a-z])", re.I)
_ROUND_CTX = re.compile(r"(pre[-\s]?[a-z]\+{0,2}|天使|种子|[a-z]\+{0,2})\s*轮|series\s*([a-z]\+{0,2})|\bipo\b|战略融资", re.I)
_UNIT = {"亿": 1e8, "千万": 1e7, "百万": 1e6, "万": 1e4, "billion": 1e9, "bn": 1e9,
         "million": 1e6, "m": 1e6}

MARKET_APPROVAL = re.compile(r'获批上市|批准上市|上市获批|获得.{0,8}注册证|'
                            r'上市(?:许可)?申请.{0,12}(?:获批|获(?:得)?(?:NMPA|FDA|EMA)?批准)', re.I)
_QUARTER = re.compile(r'(20\d{2})\s*(?:年\s*第?([一二三四1234])\s*季度?|[-\s年]*Q([1-4]))', re.I)
_HALF = re.compile(r'(20\d{2})\s*(?:年\s*([上下])半年|[-\s年]*H([12]))', re.I)
_QUANTITY = re.compile(r'(\d+(?:,\d{3})*(?:\.\d+)?)\s*(万|百万|千万|亿)?\s*(台|颗|件|支|套)')
_PERIODIC_FILING = re.compile(r'^([一-龥a-zA-Z0-9 ·（）()]{2,80}?)(20\d{2})\s*年\s*'
                              r'(年度|半年度|第[一二三四1234]季度)报告$')
_FILING_REPRINT = re.compile(r'^(?:股市必读[:：])?([^《》:：]{2,36}?)(?:新?发布|首次披露|披露)《([^《》]+)》$')
_QUOTE_TITLE = re.compile(r'^.{1,40}[（(](?:sh|sz|bj|hk)\d{5,6}[）)](?:行情(?:走势)?)?$', re.I)


def periodic_filing(title):
    """Only explicit document titles. Commentary about quarterly earnings remains separate."""
    title = clean_headline(title).strip().replace(' ', '')
    reprint = _FILING_REPRINT.fullmatch(title)
    lead, sep, candidate = title.rpartition('：')
    if not sep:
        lead, sep, candidate = title.rpartition(':')
    if reprint:
        lead, candidate = reprint.groups()
    match = _PERIODIC_FILING.fullmatch(candidate)
    if not match:
        return None
    issuer, year, period = match.groups()
    identity, lead = normalize(issuer), normalize(lead)
    if lead and (len(lead) < 2 or not identity.startswith(lead)):
        # A company short name in an exchange title may be embedded, for
        # example "示例科技：北京示例技术科技股份有限公司…". It still has to
        # be a compact name assembled from the issuer's own characters.
        legal = re.sub(r'(股份)?有限公司$', '', identity)
        if (len(lead) > 8 or not lead.endswith(('科技', '股份', '集团', '电子'))
                or not re.search('.*'.join(map(re.escape, lead)), legal)):
            return None
    return identity, year, period.translate(str.maketrans('一二三四', '1234'))


def quote_page(title, url):
    """Market data landing pages can quote an old filing without reporting a new event."""
    if not _QUOTE_TITLE.fullmatch(clean_headline(title).strip()):
        return False
    try:
        path = urlsplit(url or '').path.lower()
    except ValueError:
        return False
    return path.rstrip('/') == '/stock' or path.startswith('/quotes/')


def scope_dimensions(text: str) -> dict[str, set[str]]:
    """Only explicit recognized dimensions; absence is not a matching business scope.

    This small vocabulary is a conflict guard, not general entity/clinical extraction.
    It never writes normalized values back over source assertions.
    """
    period = {f'{y}Q{n or q}' for y, n, q in _QUARTER.findall(text)
              for n in [str('一二三四'.index(n)+1) if n in '一二三四' and n else n]}
    period |= {f'{y}H{h or (1 if half == "上" else 2)}' for y, half, h in _HALF.findall(text)}
    if not period:
        period = {f'{y}Y' for y in re.findall(r'(20\d{2})\s*年度', text)}
    product = set(re.findall(r'(?<![A-Za-z0-9])[A-Z]{1,10}-?\d{2,7}(?![A-Za-z0-9])', text))
    product |= set(re.findall(r'[“「]([^”」]{2,60})[”」](?:产品|药物|车型)', text))
    indication = set(re.findall(r'非小细胞肺癌|小细胞肺癌|肺癌|肝癌|乳腺癌|胃癌|糖尿病|肥胖症', text))
    region = {name for name, pattern in [('CN',r'中国|国内'), ('US',r'美国'), ('EU',r'欧洲|欧盟'),
              ('GLOBAL',r'全球')] if re.search(pattern, text)}
    metric = {name for name, pattern in [('sales',r'销量|销售量'), ('shipments',r'出货量|交付量'),
              ('revenue',r'销售额|营收|营业收入')] if re.search(pattern, text)}
    segment = {name for name, pattern in [('ADAS',r'ADAS|辅助驾驶'), ('robot',r'机器人'),
               ('total',r'总销量|总出货|总交付|合计销量')] if re.search(pattern, text, re.I)}
    regulatory = set()
    if MARKET_APPROVAL.search(text):
        regulatory.add('market_approved')
    elif re.search(r'上市(?:许可)?申请|NDA|BLA', text):
        regulatory.add('market_application')
    elif re.search(r'IND|临床试验申请|获批开展临床', text):
        regulatory.add('trial_application')
    return {'period':period, 'product':product, 'indication':indication, 'region':region,
            'metric':metric, 'segment':segment, 'regulatory':regulatory,
            'basis':{'forecast' if re.search(r'预计|预期|预测|目标|计划|有望|拟于', text) else 'reported'}}


def _quantities(text):
    scale = {'':1, '万':10000, '百万':1000000, '千万':10000000, '亿':100000000}
    return {(Decimal(n.replace(',', '')) * scale[u], unit) for n, u, unit in _QUANTITY.findall(text)}


def _actor(text):
    head = re.sub(r'^\s*(?:[【\[][^】\]]{0,30}[】\]]|(?:快讯|最新|报道|[\w一-龥]{1,12}首发)[｜|])\s*', '', text)
    actor = re.split(r'20\d{2}|披露|公布|宣布|实现|发布|录得|报告|完成|获得|获批|获', head, maxsplit=1)[0].strip(' ：:「」“”')
    return actor if re.fullmatch(r'[一-龥]{2,30}', actor) else None


def _sales_key(text):
    dims = scope_dimensions(text)
    if len(dims['period']) != 1 or len(dims['metric']) != 1 or dims['metric'] == {'revenue'}:
        return None
    if not re.fullmatch(r'20\d{2}Q[1-4]', next(iter(dims['period']))):
        return None
    if not _quantities(text) or dims['basis'] == {'forecast'}:
        return None
    # Exact headline actor only: no suffix/alias/parent-company guessing.
    actor = _actor(text)
    if not actor:
        return None
    return (actor, *(tuple(sorted(dims[k])) for k in ('period','metric','segment','product','indication','region')),
            tuple(sorted(_quantities(text))))


_FINANCING = re.compile(r'融资|投资|募资|领投|跟投|注资|funding|raises?|financing', re.I)


def financing_key(text: str):
    """(actor, rounds) for one company's named financing round; amounts are checked by `conflicting`."""
    if not _FINANCING.search(text or ''):
        return None
    actor = _actor(text)
    rounds = facts(text)[1] - {'ipo'}
    return (actor, frozenset(rounds)) if actor and rounds else None


def same_financing(a: str, b: str) -> bool:
    ka, kb = financing_key(a), financing_key(b)
    return bool(ka and kb and same_actor(ka[0], kb[0]) and ka[1] == kb[1])


def lookback_days(items: list[dict]) -> int:
    """Load older quarterly reports only when the incoming batch can match them."""
    return SALES_WINDOW.days if any(_sales_key(' '.join([i['title'], i.get('summary') or '']))
                                   for i in items) else 21


def earliest_window(items: list[dict], *, filings=False) -> str | None:
    """Start of the window the oldest dated report can still match (an old story reported again)."""
    dated = [t for t in (parse_time(i.get('published_at')) for i in items) if t]
    if filings:
        dated.extend(datetime(int(f[1]), 1, 1, tzinfo=UTC)
                     for i in items if (f := periodic_filing(i['title'])))
    return (min(dated) - WINDOW).isoformat() if dated else None


def normalize(title: str) -> str:
    return _PUNCT.sub("", (title or "").lower())


def shingles(text: str) -> set[str]:
    text = normalize(text)
    if len(text) < 2:
        return {text} if text else set()
    return {text[i:i + 2] for i in range(len(text) - 1)}


def similarity(a: str, b: str) -> float:
    sa, sb = shingles(a), shingles(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


# "十五亿元", "一百二十亿", "两千万": amounts in Chinese numerals. "数亿" or "上亿" are not amounts.
_CN_AMOUNT = re.compile(r'(?<![零〇一二两三四五六七八九十百千万亿\d.])([零〇一二两三四五六七八九十百千]+)\s*(亿|千万|百万|万)')
_CN_DIGIT = {'零': 0, '〇': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}
_CN_POWER = {'十': 10, '百': 100, '千': 1000}


def chinese_number(text: str) -> int | None:
    """"十五" -> 15, "一百二十" -> 120, "两千零五" -> 2005; None when the characters are not one number."""
    total, digit = 0, None
    for char in text:
        if char in _CN_DIGIT:
            if digit is not None and digit != 0:
                return None  # "五五" is not one number
            digit = _CN_DIGIT[char]
        elif char in _CN_POWER:
            total += (1 if digit is None else digit) * _CN_POWER[char]
            digit = None
        else:
            return None
    return total + (digit or 0)


def facts(text: str) -> tuple[set[float], set[str]]:
    """Amounts (normalised to a base unit) and financing rounds mentioned in the text."""
    text = text or ""
    amounts = {round(float(n.replace(",", "")) * _UNIT[u.lower()], -4) for n, u in _AMOUNT.findall(text)}
    for numeral, unit in _CN_AMOUNT.findall(text):
        value = chinese_number(numeral)
        if value:
            amounts.add(round(float(value) * _UNIT[unit], -4))
    rounds = set()
    for match in _ROUND_CTX.finditer(text):
        token = (match.group(1) or match.group(2) or match.group(0)).lower()
        rounds.add(re.sub(r"[-\s]", "", token.replace("series", "")))
    return amounts, rounds


def same_actor(a: str | None, b: str | None) -> bool:
    """Only an exact extracted actor is an identity key; suffixes are not aliases."""
    return bool(a and b and a == b)


# A trailing segment after " - ", " | ", "｜" or "_" (a hyphen only with spaces around it, so "Loop-9B" stays).
_TAIL = re.compile(r'(?:\s+[-–—|｜]\s+|\s*[_｜|]\s*)([^-–—_|｜]{1,30})$')
_JOINED_TAIL = re.compile(r'-([^-–—_|｜\s]{1,30})$')  # "…-证券之星": a bare hyphen only before an outlet name
# A tail is dropped only when it is, as a whole, a known outlet or page furniture; anything else may say
# what happened ("… - fired by board", "… - 朱雀三号", "… | record trade surplus") and stays.
OUTLETS = frozenset(normalize(n) for n in (
    '今日头条', '头条', '证券之星', '东方财富网', '东方财富网股吧', '东方财富', '财富号', '新浪财经', '新浪网', '新浪科技', '新浪',
    '南方+', '南方plus', '中国消费网', '品玩', '36氪', 'DoNews', '芥末堆', '极客公园', '集邦咨询', '集邦TrendForce',
    'TrendForce', '观点网', '新华网', '人民网', '人民号平台', '学习时报网', '矩阵通', '中安在线', '科学网', '摩熵咨询',
    '上海证券报·中国证券网', '中国证券网', '中国证券报', '证券时报', '证券时报网', '21世纪经济报道', '第一财经', '界面新闻',
    '澎湃新闻', '财联社', '每日经济新闻', '经济网', '中国经济网', '经济观察报', '凤凰网', '凤凰网科技', '搜狐', '网易',
    '腾讯网', '腾讯新闻', '雪球', '同花顺', '金融界', '和讯网', '智通财经', '格隆汇', '钛媒体', '虎嗅', 'IT之家',
    '机器之心', '量子位', '雷峰网', '亿欧', '投资界', '动脉网', '医药魔方', '药智网', '央视新闻', '新京报', '北京商报',
    '中国新闻网', '环球网', '经济新闻滚动 > 正文', '新闻', '首页', 'TechCrunch', 'PCMag', 'Reuters', 'Bloomberg', 'CNBC',
    'Forbes', 'The Verge', 'Engadget', 'Fierce Biotech', 'Endpoints News', 'BioSpace', 'STAT', 'Yahoo Finance',
    'MarketWatch', 'Business Wire', 'PR Newswire', 'GlobeNewswire',
    '页面加载中', '顶部', '切换模式', '绑定手机号', '下载新华网客户端', 'Advertisement', 'Skip to content'))
_SITE = re.compile(r'^(?:[a-z0-9-]+\.)+(?:com|cn|net|org|io)$|^.{1,20}股吧$', re.I)


def _outlet(tail: str) -> bool:
    return normalize(tail) in OUTLETS or bool(_SITE.match(tail.strip()))


def clean_headline(text: str) -> str:
    """The headline without trailing outlet names, page furniture or a repeat of itself."""
    head = text or ''
    for _ in range(4):
        match = _TAIL.search(head)
        joined = None if match else _JOINED_TAIL.search(head)
        if not (match or joined):
            break
        body, tail = head[:(match or joined).start()], (match or joined).group(1).strip()
        if len(normalize(body)) < 10:
            break
        echo = bool(match) and bool(normalize(tail)) and normalize(body).startswith(normalize(tail))  # "X - X" cut short
        if not (echo or _outlet(tail)):
            break
        head = body
    return head


def same_report(a: str, b: str) -> bool:
    """One report under two outlets: word for word the same headline once outlet names are dropped.

    No words may differ, be added or be left out: "拟收购" is not "收购", "iPhone 16 Pro" is not
    "iPhone 16". Being plain equality, it never chains two different reports through a third.
    """
    ca, cb = headline_assertion(clean_headline(a)), headline_assertion(clean_headline(b))
    return bool(ca) and ca == cb and len(re.sub(r'\d', '', ca)) >= 10


def headline_assertion(text: str) -> str:
    """Remove presentation-only prefixes; never strip a causal clause or entity prefix."""
    text = re.sub(r'^\s*(?:快讯|最新|报道|Breaking|Update)\s*[:：]\s*', '', text, flags=re.I)
    return normalize(text)


def event_stages(text: str) -> set[str]:
    """Explicit action/stage conflicts apply to every automatic admission path."""
    patterns = {
        'market_reaction': r'股价|股市|涨停|跌停|share price|stock (?:falls|rises|drops)',
        'denied': r'否认|辟谣|未获|未能|取消|终止|撤回|\b(?:denies|denied|cancelled|withdrawn|not)\b',
        'planned': r'计划|拟于|拟完成|预计|预期|有望|\b(?:plans?|expects?|proposed)\b',
        'contract': r'签订|签约|采购合同|\bcontract\b',
        'delivery': r'交付|供货|\bdeliver(?:y|ed|ies)\b',
        'application': r'提交|申请|\bapplication\b',
        'approval': r'获批|批准|\bapproval\b',
    }
    stages = {name for name, pattern in patterns.items() if re.search(pattern, text, re.I)}
    stages |= {'clinical:' + m.lower() for m in re.findall(r'([一二三四1234ⅠⅡⅢⅣ]+)期|phase\s+(I{1,3}V?|[1-4])', text, re.I)
               for m in [next(v for v in m if v)]}
    return stages


def identity_supported(a: str, b: str, proof: dict | None = None) -> bool:
    """Positive identity, shared by deterministic and model-assisted grouping.

    Similarity is only retrieval. Model evidence must cover each complete headline,
    not quote a common background clause while omitting a different main action.
    """
    if conflicting(a, b) or event_stages(a) != event_stages(b):
        return False
    if headline_assertion(a) and headline_assertion(a) == headline_assertion(b):
        return True
    if same_report(a, b):
        return True
    sales = _sales_key(a)
    if sales and sales == _sales_key(b):
        return True
    if same_financing(a, b):
        return True
    if proof is None:
        return False
    actor, action, qa, qb = (proof.get(k) for k in ('actor', 'action', 'quote_a', 'quote_b'))
    if not all(isinstance(v, str) and v.strip() == v for v in (actor, action, qa, qb)):
        return False
    return bool(len(actor) >= 2 and len(action) >= 4 and actor != action
                and qa in a and qb in b and all(actor in q and action in q for q in (qa, qb))
                and headline_assertion(qa) == headline_assertion(a)
                and headline_assertion(qb) == headline_assertion(b))


class ConfirmedPairs(set):
    """Confirmed indexes plus whether every requested comparison was decided."""

    def __init__(self):
        super().__init__()
        self.complete = True
        self.proofs = {}


def confirmation_supported(result: dict, title_a: str, title_b: str) -> bool:
    """A bare model boolean or a shared background mention cannot authorize a merge.

    This is a conservative evidence gate, not proof of semantic identity. Both headline
    quotes must independently contain the actor and action; summaries are insufficient.
    """
    return identity_supported(title_a, title_b, result)


def conflicting(a: str, b: str, *, actor=True) -> bool:
    actor_a, actor_b = _actor(a), _actor(b)
    if actor and actor_a and actor_b and not same_actor(actor_a, actor_b):
        return True
    da, db = scope_dimensions(a), scope_dimensions(b)
    # Forecast vs reported separates figures; a "计划" in prose about one deal does not.
    keys = [k for k in da if k != 'basis' or (da['metric'] and db['metric'])]
    if any(da[k] and db[k] and not (da[k] <= db[k] or db[k] <= da[k]) for k in keys):
        return True
    qa, qb = _quantities(a), _quantities(b)
    if da['metric'] and db['metric'] and qa and qb and not (qa <= qb or qb <= qa):
        return True
    def patents(text):
        if not re.search(r"专利|\bpatent\b", text or "", re.I):
            return set(), set(), set()
        titles = {normalize(t) for t in re.findall(r'[“"「]([^”"」]{2,200})[”"」]', text)}
        kinds = set(re.findall(r"发明专利|实用新型|外观设计", text))
        numbers = {re.sub(r"\s", "", n).upper() for n in re.findall(
            r"\b(?:CN|US|WO|EP)\s*\d{6,}(?:[A-Z]\d?)?\b", text, re.I)}
        return titles, kinds, numbers

    for pa, pb in zip(patents(a), patents(b), strict=True):
        if pa and pb and not (pa & pb):
            return True  # Boilerplate patent headlines are not the same invention.

    def currencies(text):
        return {code for code, pattern in (("USD", r"美元|美金|\bUSD\b|\$"),
                ("CNY", r"人民币|\b(?:RMB|CNY)\b|[¥￥]"), ("EUR", r"欧元|\bEUR\b|€"))
                if re.search(pattern, text or "", re.I)}

    ca, cb = currencies(a), currencies(b)
    if ca and cb and not (ca & cb):
        return True  # No exchange-rate assumptions can turn conflicting units into facts.
    amounts_a, rounds_a = facts(a)
    amounts_b, rounds_b = facts(b)
    if amounts_a and amounts_b and not (amounts_a <= amounts_b or amounts_b <= amounts_a):
        return True
    return bool(rounds_a and rounds_b and rounds_a != rounds_b)


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (ValueError, TypeError, AttributeError):
        return None


def close_in_time(a: str | None, b: str | None) -> bool:
    ta, tb = parse_time(a), parse_time(b)
    if ta is None or tb is None:
        return True  # undated reports rely on title similarity alone
    return abs(ta - tb) <= WINDOW


class Group:
    """A candidate event: either an existing stored event or a new one being built."""

    def __init__(self, *, category: str, titles: list[str], when: str | None,
                 event_id: str | None = None, evidence: list[str] | None = None, filings=True) -> None:
        self.category = category
        self.titles = titles
        self.when = when
        self.event_id = event_id
        self.items: list[dict] = []
        self.evidence = list(evidence if evidence is not None else titles)
        self.filings = filings

    def score(self, item: dict) -> float:
        filing = periodic_filing(item['title']) if self.filings else None
        if filing and any(periodic_filing(title) == filing for title in self.titles):
            return 1.0
        text = ' '.join([item['title'], item.get('summary') or ''])
        incoming = _sales_key(text)
        if incoming and any(_sales_key(t) == incoming for t in self.evidence):
            return 1.0
        if any(same_financing(text, t) for t in self.evidence):
            return 1.0  # one company's same named round; `accepts` already rules out other amounts
        return max((similarity(item["title"], t) for t in self.titles), default=0.0)

    def ask_score(self, item: dict) -> float:
        """Headlines differ by outlet; the screening summaries of one event read alike, so they may ask."""
        summary = item.get('summary') or ''
        return max([self.score(item), *(similarity(summary, t) for t in self.evidence if summary)])

    def accepts(self, item: dict) -> bool:
        text = " ".join([item["title"], item.get("summary") or ""])
        incoming = _sales_key(text)
        same_sales = incoming and any(_sales_key(t) == incoming for t in self.evidence)
        ta, tb = parse_time(item_time(item)), parse_time(self.when)
        filing = periodic_filing(item['title']) if self.filings else None
        same_filing = filing and all(periodic_filing(title) == filing for title in self.titles)
        timely = same_filing or close_in_time(item_time(item), self.when) or (
            same_sales and ta and tb and abs(ta-tb) <= SALES_WINDOW)
        return (item["category"] == self.category and timely
                and not any(conflicting(text, t, actor=not same_filing) for t in self.evidence))

    def admits(self, item: dict, proofs=()) -> bool:
        """Every target member needs its own identity support; no transitive guesses.

        Except one report under another outlet's name: `same_report` is plain equality of the
        cleaned headline, so matching any member matches the report that member already is;
        `accepts` has checked it against every member's figures and actor.
        """
        if not self.accepts(item):
            return False
        filing = periodic_filing(item['title']) if self.filings else None
        if filing and all(periodic_filing(title) == filing for title in self.titles):
            return True
        stages = event_stages(item['title'])
        if (any(same_report(item['title'], title) for title in self.titles)
                and all(event_stages(title) == stages for title in self.titles)):
            return True
        return all(identity_supported(item['title'], title)
                   or any(a == item['title'] and b == title and identity_supported(a, b, proof)
                          for a, b, proof in proofs) for title in self.titles)

    def add(self, item: dict) -> None:
        self.items.append(item)
        self.titles.append(item["title"])
        self.evidence.append(" ".join([item["title"], item.get("summary") or ""]))
        incoming, current = parse_time(item_time(item)), parse_time(self.when)
        if incoming is not None and (current is None or incoming < current):
            self.when = item_time(item) or self.when


def item_time(item: dict) -> str | None:
    return item.get("published_at") or item.get("collected_at")


def plan_groups(new_items: list[dict], existing: list[dict], *, filings=True) -> tuple[list[Group], list[tuple[dict, Group]]]:
    """Return groups (existing ones carry event_id) and ambiguous (item, group) pairs."""
    groups = [Group(category=e["category"], when=e.get("event_at") or e.get("created_at"),
                    titles=[e["title"], *[t for t in (e.get("item_titles") or "").split("\x1f") if t]],
                    event_id=e["id"], filings=filings, evidence=[e["title"] + " " + (e.get("summary") or ""),
                    *[t for t in (e.get("item_evidence") or e.get("item_titles") or "").split("\x1f") if t]])
              for e in existing]
    ambiguous: list[tuple[dict, Group]] = []
    for item in sorted(new_items, key=lambda i: item_time(i) or ""):
        accepted = [g for g in groups if g.accepts(item)]
        _best_score, best = max(((g.score(item), g) for g in accepted), key=lambda c: c[0], default=(0.0, None))
        if best is not None and best.admits(item):
            best.add(item)
            continue
        group = Group(category=item["category"], titles=[], when=item_time(item), filings=filings)
        group.add(item)
        groups.append(group)
        ask_score, asked = max(((g.ask_score(item), g) for g in accepted), key=lambda c: c[0], default=(0.0, None))
        if asked is not None and ask_score >= ASK_SIMILARITY:
            ambiguous.append((item, asked))
    return groups, ambiguous


def summarise(group: Group) -> dict:
    lead = sorted(group.items, key=lambda i: (RANK.get(i.get("importance"), 2), item_time(i) or ""))[0]
    importance = min((i.get("importance") or "routine" for i in group.items), key=lambda v: RANK.get(v, 2))
    impact = next((i["impact"] for i in sorted(group.items, key=lambda i: RANK.get(i.get("importance"), 2))
                   if i.get("impact")), "")
    # Collected time may bound clustering, but is never evidence of occurrence.
    dated = [i['published_at'] for i in group.items if parse_time(i.get('published_at'))]
    when = min(dated, key=parse_time) if dated else None
    return {"title": lead["title"], "summary": lead.get("summary") or "", "impact": impact,
            "importance": importance, "category": lead["category"], "event_at": when}


def news_date_sql(alias: str = '') -> str:
    """Explicit event/report date only, never ingestion time. Alias is code-owned."""
    if alias and not re.fullmatch(r'[a-zA-Z_][a-zA-Z_0-9]*', alias):
        raise ValueError('invalid SQL alias')
    prefix = alias + '.' if alias else ''
    owner = prefix + 'id' if alias else 'studio_events.id'
    raw = f"COALESCE(NULLIF({prefix}event_at,''), (SELECT max(ai.published_at) FROM studio_items ai WHERE ai.event_id={owner} AND ai.key LIKE 'agent:%'))"
    quote_only = (f"EXISTS (SELECT 1 FROM studio_items qi WHERE qi.event_id={owner}"
                  " AND studio_quote_page(qi.title,qi.url)) AND NOT EXISTS"
                  f" (SELECT 1 FROM studio_items qi WHERE qi.event_id={owner}"
                  " AND NOT studio_quote_page(qi.title,qi.url))")
    parent = alias or 'studio_events'
    filing = f'studio_periodic_filing({parent}.title)'
    duplicate = (f"CASE WHEN {filing} IS NOT NULL THEN EXISTS (SELECT 1 FROM studio_events old_filing "
                 f"WHERE old_filing.project_id={parent}.project_id AND old_filing.status!='dismissed' "
                 f"AND studio_periodic_filing(old_filing.title)={filing} "
                 f"AND (julianday(old_filing.event_at)<julianday({parent}.event_at) OR "
                 f"(julianday(old_filing.event_at)=julianday({parent}.event_at) AND old_filing.id<{owner}))) "
                 "ELSE 0 END")
    return (f"CASE WHEN NOT ({quote_only}) AND NOT ({duplicate}) AND length(substr({raw},1,10))=10 "
            f"AND date(substr({raw},1,10),'+0 days')=substr({raw},1,10) "
            f"AND julianday({raw}) IS NOT NULL THEN {raw} END")


def recent_news_sql(alias: str = '') -> str:
    """One bound parameter (inclusive lower instant), with a shared current upper bound."""
    return f"julianday({news_date_sql(alias)}) BETWEEN julianday(?) AND julianday('now')"
