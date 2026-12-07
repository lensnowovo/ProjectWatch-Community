"""First Agent or hybrid round: check saved background evidence and request only missing subjects."""

from contextlib import closing, suppress
from json import loads
from typing import get_args

from project_watch.studio import material_snapshot
from project_watch.studio.agent_result_contracts import FoundationDirection
from project_watch.studio.agent_results import confirmed_public_batches

PROJECT = 'agent_foundation:'
RUN = 'agent_foundation_run:'
DIRECTIONS = {
    'company': '公司主体、主营业务、成立时间与所在地、创始人与管理层、融资与股东、主要客户与应用及重要里程碑',
    'technology': '核心产品、技术路线及已公开的验证或交付进度',
    'competitor': '主要同类厂商或替代方案，以及可比较的维度',
    'chain': '上下游、客户或合作方，以及公开可证实的关系',
    'industry': '所属细分行业的供需和发展环境',
    'policy': '与业务直接相关的监管和政策',
}
assert tuple(DIRECTIONS) == get_args(FoundationDirection)


def instructions(directions, *, collect_only):
    subjects = '、'.join(f'{key}（{DIRECTIONS[key]}）' for key in directions)
    return ('建立公开资料底稿，逐项调查以下方向：' + subjects + '。'
            '底稿不限最近 30 天，优先官网、公告、政府文件和合作方原文。注意资料时间和公司主体归属。'
            '用 submit_monitoring_batch 的 background=[{direction:"company",refs:["S1"]}] 保存，'
            '引用实际读到的逐字原文，提供 URL 和真实日期。原文应涵盖事实本身及必要上下文，'
            '不要用标题、搜索摘要或自己的总结冒充原文。无法找到就如实记录缺口。'
            '遇到来源矛盾，保留双方来源和各自的时间口径，不把推测写成事实。'
            '历史基础资料只放 background，不作为近期新闻；只有具有实质内容的新动态才写 news。'
            '上下游发现有原文时可通过 relations 提交。' +
            ('由已授权模型负责摘要和判断。' if collect_only else
             '根据已确认的材料保存各页摘要与判断，缺少可比依据时保留不确定性。'))


def followup(project_id, name, directions, *, collect_only):
    return (f'先调用 select_project，project_id={project_id}，只针对“{name}”。'
            '这是同一轮的定向补查。只补下列缺口，保留先前结果，'
            '不重新搜索已交付方向。调用 monitoring_round_context 获得当前版本，使用新的稳定批次 key，'
            '不要重发已提交或结果不明的写回。不读取内部资料、其他项目或密钥，不运行本机命令。'
            '以 saved=true 回执确认写回。\n' + instructions(directions, collect_only=collect_only))


def covered_background(db, project_id, batch):
    for evidence_id, direction in batch.get('background', ()):
        if not db.execute('SELECT 1 FROM studio_evidence_heads WHERE project_id=? AND evidence_version_id=?',
                          (project_id, evidence_id)).fetchone():
            continue
        with suppress(material_snapshot.NotPermitted):
            material_snapshot._permitted(db, project_id, evidence_id)
            yield direction


def remaining(store, run, receipts):
    pid = run['project_id']
    found = set()
    with closing(store._connect()) as db:
        started = db.execute('SELECT started_at FROM studio_agent_runs WHERE id=?', (run['id'],)).fetchone()[0]
        if started:
            for batch in confirmed_public_batches(db, pid, receipts, started):
                found.update(covered_background(db, pid, batch))
    return [direction for direction in DIRECTIONS if direction not in found]


def review_receipts(store, project_id, operation_ids):
    """A bound external Agent reviews its own confirmed writes while its session is active."""
    found = set()
    with closing(store._connect()) as db:
        for operation_id in dict.fromkeys(operation_ids):
            row = db.execute('SELECT receipt FROM studio_operations WHERE project_id=? AND operation_id=?',
                             (project_id, operation_id)).fetchone()
            if not row:
                return {'status': 'unknown', 'missing': [], 'supplement_allowed': False}
            receipt = loads(row[0])
            for batch in confirmed_public_batches(db, project_id, [receipt], ''):
                found.update(covered_background(db, project_id, batch))
    return {'status': 'complete' if found == set(DIRECTIONS) else 'partial',
            'missing': [direction for direction in DIRECTIONS if direction not in found],
            'supplement_allowed': bool(set(DIRECTIONS) - found)}
