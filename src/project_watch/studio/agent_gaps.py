"""What a project still lacks before a Codex round: the official site, profile kinds, unwritten pages.

Later rounds only searched the time window, so a company whose first round missed its founders,
customers or homepage kept those gaps for good, and page repair could only rewrite the same thin
material. Each round now names the gaps and asks Codex to save verbatim background for them; the
analysis that follows admits that background like any other. A gap is asked for a bounded number of
rounds so an unanswerable one does not spend searches forever.
"""

import json
from contextlib import closing

STATE = 'agent_gaps:'
ROUNDS = 3  # rounds a gap is asked for before it is left alone
PROFILE = {  # kind -> (subject, minimum facts, queries)
    'person': ('创始人与管理层', 1, ('{name} 创始人', '{name} CEO 管理团队')),
    'business': ('主要客户与应用场景', 2, ('{name} 客户', '{name} 合作 应用')),
    'financing': ('融资轮次与股东', 1, ('{name} 融资', '{name} 投资方 股东')),
    'product': ('核心产品', 1, ('{name} 产品',)),
    'founded': ('成立时间', 1, ('{legal} 成立',)),
    'location': ('注册地与总部', 1, ('{legal} 注册地址 总部',)),
}
DIRECTION = {  # page or judgment -> background direction that feeds it
    'page-summary:overview': 'company', 'page-summary:external': 'company', 'page-summary:brief': 'company',
    'page-summary:competition': 'competitor', 'page-summary:chain': 'chain', 'page-summary:industry': 'industry',
    'page-summary:policy': 'policy', 'page-summary:technology': 'technology',
    'snapshot-section:position': 'competitor', 'snapshot-section:technology': 'technology',
    'snapshot-section:industry': 'industry', 'snapshot-section:chain': 'chain',
}


def _profile_counts(db, pid):
    row = db.execute('SELECT data FROM studio_public_profile WHERE project_id=?', (pid,)).fetchone()
    counts = {}
    for fact in (json.loads(row[0]).get('facts') or ()) if row else ():
        counts[fact.get('kind')] = counts.get(fact.get('kind'), 0) + 1
    return counts


def _unwritten(db, pid):
    from project_watch.studio.agent_analysis import INPUT

    planned = set()
    for (data,) in db.execute('SELECT c.data FROM studio_job_checkpoints c JOIN studio_jobs j ON j.id=c.job_id '
                              'WHERE j.project_id=? AND c.stage=?', (pid, INPUT)):
        plan = json.loads(data)
        if 'peer_editorial' not in plan:
            planned.update(['page-summary:' + p for p in plan.get('pages', ())]
                           + ['snapshot-section:' + s for s in plan.get('sections', ())])
    published = {row[0] for row in db.execute(
        "SELECT artifact_key FROM studio_insight_heads WHERE project_id=? AND "
        "(artifact_key LIKE 'page-summary:%' OR artifact_key LIKE 'snapshot-section:%')", (pid,))}
    return sorted({DIRECTION[key] for key in planned - published if key in DIRECTION})


def find(store, project, *, foundation=False):
    """(gaps to ask this round, all open gaps); keys 'site', 'profile:<kind>', 'direction:<direction>'."""
    from project_watch.studio import monitor as mon

    pid = project['id']
    found = {}
    discovery = mon.site_discovery(store, pid)
    with closing(store._connect()) as db:
        # Pages the owner added are watched as the site already, like agent_sources.website does.
        pages = db.execute('SELECT 1 FROM studio_site_pages WHERE project_id=? LIMIT 1', (pid,)).fetchone()
    if not project.get('website') and not pages and discovery.get('status') not in ('found', 'dismissed'):
        found['site'] = None
    if not foundation:  # the first round already asks for every background direction
        with closing(store._connect()) as db:
            counts = _profile_counts(db, pid)
            directions = _unwritten(db, pid)
        for kind, (_, least, _) in PROFILE.items():
            if counts.get(kind, 0) < least:
                found['profile:' + kind] = None
        for direction in directions:
            found['direction:' + direction] = None
    asked = json.loads(store.get_state(STATE + pid) or '{}')
    return [key for key in found if asked.get(key, 0) < ROUNDS], list(found)


def mark_asked(store, pid, keys, still_open, *, foundation=False):
    """Count a round against each gap it asked for; resolved gaps drop out of the record.

    An exhausted gap that is still open keeps its count, so it is not asked again from zero.
    A foundation round checks only the site, so the other counts stay as they were.
    """
    asked = json.loads(store.get_state(STATE + pid) or '{}')
    kept = {key: count for key, count in asked.items() if foundation and key != 'site'}
    store.set_state(STATE + pid, json.dumps(
        {**kept, **{key: asked.get(key, 0) + (key in keys) for key in still_open}}, sort_keys=True))


def instructions(keys, project):
    """The prompt step for these gaps; empty when there is nothing to ask."""
    from project_watch.studio.agent_analysis import trade_name
    from project_watch.studio.agent_foundation import DIRECTIONS

    if not keys:
        return ''
    legal = (project.get('legal_name') or project.get('name') or '').strip()
    name = trade_name(legal) or project.get('short_name') or legal
    lines = []
    if 'site' in keys:
        queries = '、'.join(f'“{n} 官网”' for n in dict.fromkeys([legal, name]) if n)
        lines.append(f'官网：搜索{queries}，打开公司自己的官网首页（不是媒体、招聘或企业信息平台页面），'
                     '用 background（direction=company）保存首页逐字原文，URL 写首页根地址；确认没有官网就说明。')
    kinds = [kind for kind in PROFILE if 'profile:' + kind in keys]
    if kinds:
        queries = '、'.join(f'“{q.format(name=name, legal=legal)}”' for kind in kinds for q in PROFILE[kind][2])
        lines.append('公司档案缺少' + '、'.join(PROFILE[kind][0] for kind in kinds) + f'：至少查询 {queries}，'
                     '优先官网、公告、权威媒体的人物介绍与融资报道，用 background（direction=company）保存逐字原文，不限窗口期；'
                     '摘录要连同写出公司名称（中文名或品牌名）的那句一起保存，否则无法确认说的是这家公司。')
    directions = [key.split(':', 1)[1] for key in keys if key.startswith('direction:')]
    if directions:
        lines.append('以下方面的页面一直没有足够材料：' + '；'.join(f'{DIRECTIONS[d]}（direction={d}）' for d in directions) +
                     '。每项至少两组查询，用 background 按括号里的 direction 保存逐字原文，不限窗口期。')
    return ('   g. 本轮补缺（不受时间窗口限制，每项都要查，找不到就在最后说明）：\n'
            + ''.join(f'      - {line}\n' for line in lines))
