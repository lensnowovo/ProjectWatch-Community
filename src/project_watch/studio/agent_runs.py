"""ProjectWatch starts the user's local Codex for an authorized Agent project.

Codex runs without the user's own configuration: only this ProjectWatch's MCP bridge
is loaded, scoped by the project grant already saved in the connection file, plus
Codex's own web search. One run at a time. A run that is interrupted or times out is
recorded as unknown and never resent; the next scheduled round is a new run.
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from project_watch.studio import agent_foundation, agent_gaps
from project_watch.studio.settings import SettingsUnavailable
from project_watch.studio.store import now

TIMEOUT_SECONDS = 45 * 60
# Codex features that could reach this computer or other services. The read-only sandbox only stops writes; with
# these off the run has web search and the bridge, which the project grant bounds. Code mode stays on: this Codex
# routes MCP calls through it, and without a shell its scripts cannot read files (checked with a canary file).
LOCAL_TOOLS = ('shell_tool', 'unified_exec', 'view_image', 'image_generation', 'multi_agent', 'plugins', 'apps', 'hooks')
RESULT_TOOLS = ('submit_monitoring_results', 'submit_monitoring_batch')
WRITE_TOOLS = (*RESULT_TOOLS, 'update_monitoring_scope')
RENEW_BEFORE_SECONDS = 3 * 24 * 3600
ACTIVE = ('queued', 'running')
SCHEMA = '''CREATE TABLE IF NOT EXISTS studio_agent_runs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    connection_id TEXT NOT NULL,
    trigger TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    exit_code INTEGER,
    summary TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER,
    output_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS studio_agent_runs_project ON studio_agent_runs(project_id, created_at);'''


class AutoSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: StrictBool
    connection_id: str | None = None
    cadence_days: int = Field(default=7, ge=1, le=30)
    run_now: StrictBool = False
    analyze_with_model: StrictBool | None = None
    expected_analysis_binding: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')
    analyze_with_glm: StrictBool | None = None


def _utc(value):
    return datetime.fromisoformat(value).astimezone(UTC) if value else None


def is_legacy_glm(model):
    """The old client explicitly offered GLM, so its authorization stays GLM-only."""
    return model.model.lower().startswith('glm-') and urlsplit(model.base_url).hostname == 'open.bigmodel.cn'


def _windows_registered_paths():
    import winreg

    # Desktop launchers can inherit a PATH from before the user installed the CLI.
    for hive, key in ((winreg.HKEY_CURRENT_USER, 'Environment'),
                      (winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment')):
        with suppress(OSError):
            with winreg.OpenKey(hive, key) as environment:
                value, _ = winreg.QueryValueEx(environment, 'Path')
            if isinstance(value, str):
                yield os.path.expandvars(value)


def _windows_codex_commands(paths):
    if os.name == 'nt':
        from ctypes import windll

        drive_type = lru_cache(maxsize=32)(windll.kernel32.GetDriveTypeW)
    else:
        drive_type = None
    seen = set()
    for value in paths:
        for item in value.split(os.pathsep):
            directory = Path(item.strip().strip('"'))
            key = os.path.normcase(directory)
            if not directory.is_absolute() or directory.drive.startswith('\\\\') or key in seen:
                continue
            if drive_type and drive_type(directory.anchor) == 4:  # DRIVE_REMOTE
                continue
            seen.add(key)
            with suppress(OSError):
                native = directory / 'codex.exe'
                if native.is_file():
                    yield [str(native)]
                package = directory / 'node_modules' / '@openai' / 'codex'
                for pattern in ('node_modules/@openai/codex-win32-*/vendor/*/bin/codex.exe', 'vendor/*/bin/codex.exe'):
                    for candidate in sorted(package.glob(pattern)):
                        if candidate.is_file():
                            yield [str(candidate)]


def _codex_commands():
    """Yield native executables without running npm's Windows command shim."""
    override = os.environ.get('PROJECT_WATCH_CODEX_COMMAND')
    if override:
        yield json.loads(override)
    elif os.name == 'nt':
        yield from _windows_codex_commands((os.environ.get('PATH', ''), *_windows_registered_paths()))
    elif found := shutil.which('codex'):
        yield [found]


def _child_env(command):
    env = dict(os.environ)
    for name in ('CODEX_MANAGED_BY_NPM', 'CODEX_MANAGED_BY_BUN', 'CODEX_MANAGED_BY_PNPM', 'CODEX_MANAGED_BY_VITE_PLUS'):
        env.pop(name, None)
    marker = os.sep + os.path.join('node_modules', '@openai', 'codex') + os.sep
    if marker in command[0]:
        # As the npm launcher does: lets Codex find its bundled helpers.
        env['CODEX_MANAGED_BY_NPM'] = '1'
        env['CODEX_MANAGED_PACKAGE_ROOT'] = command[0][:command[0].index(marker) + len(marker) - 1]
    # Nothing of this instance's configuration or secrets reaches Codex; the bridge reads its connection file.
    for name in [n for n in env if n.upper().startswith('PROJECT_WATCH_')]:
        env.pop(name)
    return env


def _quiet_run(command, timeout):
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          timeout=timeout, creationflags=flags, env=_child_env(command))


def locate_codex():
    """Return a usable command and its version for both setup and the runner."""
    for command in _codex_commands():
        with suppress(OSError, subprocess.SubprocessError):
            result = _quiet_run([*command, '--version'], 20)
            lines = result.stdout.decode('utf-8', 'replace').strip().splitlines()
            if result.returncode == 0 and lines and lines[-1].startswith('codex-cli '):
                return command, lines[-1][:60]
    return None


_STATUS_CACHE: dict = {}


def codex_status():
    """Whether a local, logged-in Codex can be started. Cached briefly; never sends a model request."""
    cached = _STATUS_CACHE.get('value')
    if cached and time.monotonic() - _STATUS_CACHE['at'] < 300:
        return cached
    result = {'available': False, 'logged_in': False, 'version': ''}
    located = locate_codex()
    if located:
        command, version = located
        result.update(available=True, version=version)
        with suppress(OSError, subprocess.SubprocessError):
            result['logged_in'] = _quiet_run([*command, 'login', 'status'], 20).returncode == 0
    _STATUS_CACHE.update(value=result, at=time.monotonic())
    return result


def bridge_command():
    executable = Path(sys.executable)
    if executable.name.lower() == 'pythonw.exe':
        executable = executable.with_name('python.exe')
    return str(executable), ['-I', '-B', '-m', 'project_watch.studio.agent_bridge']


def auto_prompt(project_id, project_name, server_name, *, collect_only=False, foundation=False, gaps=''):
    analysis = ('4. 写回新闻与来源；留给已授权的模型生成摘要和分项判断。每条重要动态至少附一条已实际阅读的公开原文、'
                '逐字摘录、URL、发布日期和真实 read_scope。text 只写摘录，不能写你自己的总结。'
                '搜索摘要标为 summary，只能搜索到摘要就不要标成正文。保留事件日期与报道日期的区别。'
                '只补有出处的产业链关系，不提交 brief、company、pages 或 deep。'
                '公司档案的基础资料（成立时间与所在地、创始人与管理层、融资与股东、主要客户与应用）如在已读原文中出现且未保存过，'
                '用 background（direction=company）补存逐字原文，不限窗口期。\n'
                if collect_only else
                '4. 用同批已读资料提交 brief、company、pages、deep 和 relations。'
                'brief.summary.text 只写两三句公司结论与意义。搜索次数、打开尝试、失败、过程描述和覆盖说明只写 research_notes。'
                'pages 按 overview、external、competition、chain、industry、policy、technology 分页给可引用结论；有临床、论文、专利材料时补相应页。'
                'deep 包含 headline 和 position（supporting/against）、technology（academic/industry/risks）、'
                'industry（drivers/headwinds）、chain（supporting/against），每项写 summary 和带 refs 的观点。证据不足就明确缺口，不能编造。'
                'relations 只写有明确证据的上下游、客户、合作对象，并给 basis；以试关注保存。\n')
    return (f'先调用 select_project，project_id={project_id}。\n'
            f'这是 ProjectWatch 按计划自动发起的一轮研究，使用 {server_name} 为“{project_name}”研究并写回。'
            '无人值守：不要向用户提问或等待确认；无法完成的步骤写明缺口后继续。\n'
            '目标是交付有依据的公司变化和判断，优先公告、官网、直接客户与可比较竞品。\n'
            '1. 只调一次 monitoring_round_context 读取版本、监控范围和新闻标识。版本冲突时再读。'
            '时间窗口：有上轮动态时，从上轮最新动态日期前 7 天到今天。首轮是基线，取最近 12 个月：'
            '融资、合作与授权、产品和临床里程碑、监管、管理层变动等重要事件都要写；日常报道只写最近 30 天的。\n'
            '2. 核对公司主体、官网和日期，然后逐项搜索。每项至少 3 组不同查询（中文为主，必要时英文），整轮不少于 25 次搜索；'
            '同一事件已有可核对原文时不再为它重复搜索，把次数用在没查过的方面。\n'
            '   a. 公司本身：交易所公告与定期报告、投资者互动平台与业绩说明会、订单与中标、产品与技术发布及延期、'
            '融资与股权变动、控股子公司、高管言论与政府往来、海外业务、监管与诉讼；\n'
            '   b. 竞争对手：优先查监控范围内可比的主要对手，聚焦窗口内的重要动态；\n'
            '   c. 行业与政策：市场数据、政策法规、技术路线进展；\n'
            '   d. 上下游与主要客户；\n'
            '   e. 若公司做药物、生物技术或医疗器械：临床试验登记（ClinicalTrials.gov、药物临床试验登记与信息公示平台、ChiCTR）、'
            '药监受理与审批（NMPA/CDE、FDA、EMA）、学术会议摘要与海报、论文（PubMed 等）和专利；'
            '这些写成 news 时 category 分别用 trial、paper、patent；\n'
            '   f. monitoring_scope 里每个关注点的 queries 都执行一遍。\n'
            + gaps +
            '   重要事件尽量读原文（公告、官网、权威媒体）。跳过导航页、行情页、聚合首页和与公司无实质关系的泛泛评论。'
            'search_project 只查本机项目，不是网络搜索；没有联网工具时明确报告缺口，不编造结果。\n'
            '3. 用 submit_monitoring_batch 分批写已核验的 news 和所引 sources，不等所有栏目。'
            '写回需要 expected_version、idempotency_key 和稳定 producer；idempotency_key 本轮内唯一，含时分或序号，不沿用以前轮次的 key。窗口内每个有实质内容的事件写一条 news，'
            '同一事件的多篇报道合并成一条并引用多个来源；根据上轮 news 的标题、日期和来源比对，确为同一事件才沿用旧 key。'
            '首轮通常应有 15 到 40 条，后续轮次按窗口内实际变化写；确实不足时在最后说明查了哪些方面、哪里没有结果。'
            '超过 40 条时分批写入。每条 news 必须填 event_at（事件发生日期，不确定时用最早报道日期）；'
            'summary 只写事实，判断和对投资的含义写在 impact。'
            'importance：major 给可能改变投资判断的事件（定期报告、重大订单或中标、产品路线变化或延期、资本运作、监管处罚、'
            '对手且能说清如何影响本公司），notable 给值得知道的进展，routine 给例行信息。'
            '来源附 URL、日期及实际 read_scope，区分事实和判断。保留人的笔记，不将商业数据冒充公开来源。\n'
            + analysis +
            (agent_foundation.instructions(agent_foundation.DIRECTIONS, collect_only=collect_only) + '\n' if foundation else '') +
            '5. 根据本轮发现，仅在需要时用 update_monitoring_scope 增减关注点，写明 queries、reason、exit_rule；'
            '退出条件满足可标 retired。范围保存不代表已执行搜索。\n'
            '6. 保存成功以工具回执 saved=true 为准，直接用回执的 version 和 scope_version 继续。'
            '若明确拒绝，只补正被拒条目；若结果不明，核对历史与回执，不重发或另起 key。\n'
            '内部材料仅在授权允许时读取；不访问其他项目，不读取密钥，不直接编辑数据库，不运行本机命令。\n'
            '最后用两三句说明交付了什么和剩余缺口，重复引用上面已提交的摘要没有必要。')


def _tool_receipt(item):
    result = item.get('result') or {}
    if not isinstance(result, dict):
        return {}
    value = result.get('structured_content') or result.get('structuredContent')
    if isinstance(value, dict):
        return value
    for row in result.get('content') or ():
        if isinstance(row, dict) and row.get('type') == 'text':
            with suppress(ValueError, TypeError):
                value = json.loads(row.get('text', ''))
                if isinstance(value, dict):
                    return value
    return {}


@lru_cache(maxsize=48)
def _finished_trace(path, stamp):
    counts = Counter()
    receipts = []
    cached = None
    with path.open(encoding='utf-8', errors='replace') as stream:
        for line in stream:
            with suppress(ValueError, TypeError, AttributeError):
                event = json.loads(line)
                item = event.get('item') or {}
                if event.get('type') == 'turn.completed':
                    tokens = (event.get('usage') or {}).get('cached_input_tokens')
                    if tokens is not None:
                        cached = (cached or 0) + tokens
                if event.get('type') != 'item.completed':
                    continue
                if item.get('type') == 'web_search':
                    counts['web_searches'] += 1
                if item.get('type') == 'mcp_tool_call' and item.get('tool') in RESULT_TOOLS:
                    receipt = _tool_receipt(item)
                    if item.get('status') == 'completed' and receipt.get('saved') is True:
                        receipts.append(receipt)
                    elif item.get('status') == 'failed' or receipt.get('saved') is False:
                        counts['rejected_writes'] += 1
    return receipts, {'web_searches': counts['web_searches'], 'rejected_writes': counts['rejected_writes'],
                      'cached_input_tokens': cached}


@dataclass
class CollectionPass:
    status: str
    code: int | None
    error: str
    summary: str
    usage: dict
    receipts: list


class Child:
    """Codex in its own process tree, without a console window; killed with the tree."""

    def __init__(self, command, env, log):
        if os.name == 'nt':
            from project_watch.studio.windows_child import WindowsChild
            self.inner = WindowsChild(command, env=env, log=log)
        else:
            self.inner = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                          env=env, start_new_session=True)

    def wait(self, timeout):
        return self.inner.wait(timeout)

    def terminate(self):
        try:
            if os.name == 'nt':
                self.inner.terminate()
            else:
                import signal
                os.killpg(self.inner.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass

    def close(self):
        if os.name == 'nt':
            self.inner.close()


class AgentRunner:
    def __init__(self, service, home, settings_store=None, *, hybrid_available=False):
        self.service = service
        self.store = service.store
        self.home = Path(home)
        self.settings_store = settings_store
        self.hybrid_available = hybrid_available
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._child = None
        self._current = None
        self._thread = None
        self._closing = threading.Event()
        # run id -> why it was stopped; checked before and right after Codex starts.
        self._stopping: dict[str, str] = {}
        with closing(self.store._connect()) as db, db:
            db.executescript(SCHEMA)

    # ---- settings and records -------------------------------------------------
    def settings(self, project_id):
        raw = self.store.get_state('agent_auto:' + project_id)
        try:
            value = json.loads(raw) if raw else {}
        except ValueError:
            value = {}
        return {'enabled': bool(value.get('enabled')), 'connection_id': value.get('connection_id'),
                'cadence_days': int(value.get('cadence_days') or 7), 'enabled_at': value.get('enabled_at'),
                'analysis_binding': value.get('analysis_binding') or ''}

    def _save_settings(self, project_id, value):
        self.store.set_state('agent_auto:' + project_id, json.dumps(value))

    def runs(self, project_id, limit=5):
        with closing(self.store._connect()) as db:
            rows = [dict(r) for r in db.execute(
                'SELECT id,trigger,status,created_at,started_at,finished_at,summary,error,input_tokens,output_tokens '
                'FROM studio_agent_runs WHERE project_id=? ORDER BY created_at DESC, rowid DESC LIMIT ?', (project_id, limit))]
            from project_watch.studio.agent_analysis import PREFIX
            from project_watch.studio.analyze_job import RESULT
            from project_watch.studio.execution import JobExecution

            for row in rows:
                job = db.execute('SELECT id,status FROM studio_jobs WHERE project_id=? AND input_version=?',
                                 (project_id, PREFIX + row['id'])).fetchone()
                row['analysis'] = None
                if job:
                    result = JobExecution(self.store, {'id': job['id']}).read_checkpoint(RESULT, db=db) or {}
                    row['analysis'] = {'status': job['status'], 'outcome': result.get('status'),
                                       'pages': result.get('pages', []), 'judgments': result.get('published', [])}
                foundation = db.execute('SELECT value FROM studio_state WHERE key=?',
                                        (agent_foundation.RUN + row['id'],)).fetchone()
                if foundation:
                    row['foundation'] = json.loads(foundation[0])
        from project_watch.studio.agent_results import round_delivery

        for row in rows:
            path = self.home/'agent-runs'/row['id']/'events.jsonl'
            receipts, trace = [], None
            if row['status'] not in ACTIVE:
                with suppress(OSError):
                    receipts, trace = _finished_trace(path, path.stat().st_mtime_ns)
            row['delivery'] = round_delivery(self.store, project_id, receipts) if row['status'] not in ACTIVE else None
            row['trace'] = trace
        return rows

    def view(self, project_id):
        settings = self.settings(project_id)
        binding = settings.pop('analysis_binding')
        settings['analyze_with_model'] = bool(binding)
        target = model = None
        if self.hybrid_available and self.settings_store:
            with suppress(SettingsUnavailable):
                model = self.settings_store.load().model
                target = self.analysis_target(model)
        settings['analyze_with_glm'] = bool(target and target['binding'] == binding and is_legacy_glm(model))
        runs = self.runs(project_id)
        last = next((r for r in runs if r['status'] not in ACTIVE), None)
        next_at = None
        if settings['enabled'] and not any(r['status'] in ACTIVE for r in runs):
            # From the latest run or from switching on, whichever is later: switching on never starts a run by itself.
            starts = [_utc(t) for t in (runs[0]['created_at'] if runs else None, settings['enabled_at']) if t]
            next_at = (max(starts) + timedelta(days=settings['cadence_days'])).isoformat() if starts else None
        return {**settings, 'hybrid_available': self.hybrid_available, 'analysis_target': target,
                'analysis_needs_authorization': bool(binding and (not target or target['binding'] != binding)),
                'runs': runs, 'active': next((r for r in runs if r['status'] in ACTIVE), None),
                'last': last, 'next_at': next_at}

    def connection(self, connection_id):
        from project_watch.studio.agent_connections import connection_path

        path = connection_path(self.home, connection_id)
        try:
            config = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            raise HTTPException(409, '连接不存在，请重新连接 Codex') from None
        if (not isinstance(config, dict) or config.get('mode') != 'instance'
                or config.get('instance_id') != self.service.instance_id or config.get('client') != 'codex'):
            raise HTTPException(409, '这个连接不是本机 ProjectWatch 的 Codex 连接')
        return path, config

    def analysis_target(self, model):
        from project_watch.studio.agent_analysis import approved_binding

        binding = approved_binding(model) if self.hybrid_available else ''
        return {'binding': binding, 'name': model.model, 'host': urlsplit(model.base_url).netloc} if binding else None

    def configure(self, project_id, body: AutoSettings):
        # A concurrent schedule change must not write back a revoked analysis binding.
        with self._lock:
            self._configure(project_id, body)
        if body.enabled and body.run_now:
            self.enqueue(project_id, 'created')
        return self.view(project_id)

    def _configure(self, project_id, body: AutoSettings):
        project = self.service.project(project_id)
        if project.get('execution_mode') != 'agent':
            raise HTTPException(409, '只有 Agent 项目可以由 Codex 自动研究')
        if body.enabled and project.get('status') == 'removed':
            raise HTTPException(409, '项目已移出关注')
        current = self.settings(project_id)
        connection_id = body.connection_id or current['connection_id']
        if body.enabled:
            if not connection_id:
                raise HTTPException(409, '先把项目授权给已连接的 Codex')
            _path, config = self.connection(connection_id)
            if project_id not in (config.get('projects') or {}):
                raise HTTPException(409, '先把项目授权给已连接的 Codex')
        enabled_at = (current['enabled_at'] or now() if current['enabled'] else now()) if body.enabled else None
        binding = current['analysis_binding']
        if body.analyze_with_model is not None and body.analyze_with_glm is not None:
            raise HTTPException(422, '分析开关只能提交一个')
        analyze = body.analyze_with_model if body.analyze_with_model is not None else body.analyze_with_glm
        if analyze is False:
            binding = ''
        elif analyze:
            if not self.hybrid_available:
                raise HTTPException(409, '当前版本缺少模型分析组件')
            model = self.settings_store.load().model if self.settings_store else None
            target = self.analysis_target(model) if model else None
            if not target:
                raise HTTPException(409, '请先在设置配置可用的分析模型')
            if body.analyze_with_model:
                if body.expected_analysis_binding != target['binding']:
                    raise HTTPException(409, '模型配置已变更，请重新确认授权')
            elif not is_legacy_glm(model):
                raise HTTPException(409, '请在新版页面确认分析模型')
            binding = target['binding']
        self._save_settings(project_id, {'enabled': body.enabled, 'connection_id': connection_id,
                                         'cadence_days': body.cadence_days, 'enabled_at': enabled_at,
                                         'analysis_binding': binding})

    def enqueue(self, project_id, trigger):
        settings = self.settings(project_id)
        if not settings['connection_id']:
            raise HTTPException(409, '先开启 Codex 自动研究')
        if self.service.project(project_id).get('status') == 'removed':
            raise HTTPException(409, '项目已移出关注')
        with self._lock, closing(self.store._connect()) as db, db:
            if db.execute("SELECT 1 FROM studio_jobs WHERE project_id=? AND input_version LIKE 'agent-analysis:%' "
                          "AND status IN ('queued','running')", (project_id,)).fetchone():
                raise HTTPException(409, '分析模型正在整理本轮资料')
            if db.execute(f"SELECT 1 FROM studio_agent_runs WHERE project_id=? AND status IN {ACTIVE}",
                          (project_id,)).fetchone():
                raise HTTPException(409, 'Codex 正在研究这个项目')
            run_id = uuid.uuid4().hex
            db.execute('INSERT INTO studio_agent_runs (id,project_id,connection_id,trigger,status,created_at) '
                       "VALUES (?,?,?,?,'queued',?)", (run_id, project_id, settings['connection_id'], trigger, now()))
        self._wake.set()
        return run_id

    def cancel(self, project_id, run_id):
        with self._lock, closing(self.store._connect()) as db, db:
            row = db.execute('SELECT status FROM studio_agent_runs WHERE id=? AND project_id=?', (run_id, project_id)).fetchone()
            if not row:
                raise HTTPException(404, '运行记录不存在')
            if row['status'] == 'queued':
                db.execute("UPDATE studio_agent_runs SET status='cancelled',finished_at=? WHERE id=?", (now(), run_id))
                return
            if row['status'] != 'running':
                return
            # Results written before the stop stay; the outcome of the rest is unknown.
            self._interrupt(run_id, '已停止；停止前可能已写回部分结果')

    def _finish(self, run_id, status, *, review_binding='', receipts=(), foundation=None, **fields):
        columns = ['status=?', 'finished_at=?'] + [f'{k}=?' for k in fields]
        with self._lock, closing(self.store._connect()) as db, db:
            changed = db.execute(f"UPDATE studio_agent_runs SET {','.join(columns)} WHERE id=? AND status='running'",
                                 (status, now(), *fields.values(), run_id)).rowcount
            if changed and foundation is not None:
                project_id = db.execute('SELECT project_id FROM studio_agent_runs WHERE id=?', (run_id,)).fetchone()[0]
                db.executemany('INSERT INTO studio_state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                               [(key, json.dumps(foundation)) for key in
                                (agent_foundation.RUN + run_id, agent_foundation.PROJECT + project_id)])
            if changed and status == 'done' and any(r.get('batch_id') for r in receipts):
                # The round's instructions run every scope item's queries; a saved round counts as run.
                # Without this every object read "never run" although Codex searched it each week.
                project_id, started = db.execute('SELECT project_id,started_at FROM studio_agent_runs WHERE id=?',
                                                 (run_id,)).fetchone()
                # Only items Codex was shown (public), with queries, active and unchanged since the run began.
                db.execute("UPDATE studio_watchpoints SET last_run_at=?, last_attempt_at=? WHERE project_id=? "
                           "AND status IN ('active','trial') AND visibility='public' AND queries NOT IN ('','[]') "
                           "AND created_at<=? AND coalesce(nullif(updated_at,''),created_at)<=?",
                           (now(), now(), project_id, started or now(), started or now()))
            if changed and status == 'done' and review_binding and run_id not in self._stopping and not self._closing.is_set():
                from project_watch.studio.agent_analysis import schedule

                schedule(self.store, db, run_id, receipts, review_binding)

    # ---- scheduling -------------------------------------------------------------
    def schedule_due(self):
        with closing(self.store._connect()) as db:
            keys = [r['key'] for r in db.execute("SELECT key FROM studio_state WHERE key LIKE 'agent_auto:%'")]
        for key in keys:
            project_id = key.split(':', 1)[1]
            settings = self.settings(project_id)
            if not settings['enabled']:
                continue
            try:
                if self.service.project(project_id).get('status') == 'removed':
                    continue
            except Exception:  # the project no longer exists
                continue
            view = self.view(project_id)
            if view['next_at'] and _utc(view['next_at']) <= datetime.now(UTC):
                with suppress(HTTPException):
                    self.enqueue(project_id, 'schedule')

    def recover(self):
        """A run still marked running belongs to a process that no longer exists."""
        with closing(self.store._connect()) as db, db:
            db.execute("UPDATE studio_agent_runs SET status='unknown',finished_at=?,"
                       "error='ProjectWatch 在运行中退出；可能已写回部分结果' WHERE status='running'", (now(),))

    # ---- execution ----------------------------------------------------------------
    def _claim(self):
        with self._lock, closing(self.store._connect()) as db, db:
            row = db.execute("SELECT * FROM studio_agent_runs WHERE status='queued' ORDER BY created_at, rowid LIMIT 1").fetchone()
            if not row:
                return None
            db.execute("UPDATE studio_agent_runs SET status='running',started_at=? WHERE id=?", (now(), row['id']))
            return dict(row)

    def _grant(self, run, path, config, renew):
        """The saved project grant, renewed while auto research stays on. A revoked grant stops the project."""
        from project_watch.studio.agent_connections import generate

        project_id = run['project_id']
        entry = (config.get('projects') or {}).get(project_id)
        if not isinstance(entry, dict):
            raise RuntimeError('项目没有授权给这个 Codex 连接')
        grants = {g['id']: g for g in self.service.list_grants(project_id)}
        grant = grants.get(entry.get('grant_id'))
        if not grant or grant['revoked_at']:
            with self._lock:
                self._save_settings(project_id, {**self.settings(project_id), 'enabled': False})
            raise RuntimeError('授权已撤销，已关闭自动研究')
        if grant['expires_at'] <= time.time() and not renew:
            raise RuntimeError('授权已过期，请重新授权')
        if renew and grant['expires_at'] - time.time() < RENEW_BEFORE_SECONDS:
            generate(self.service, project_id, 'codex', bool(grant['allow_internal']), self.home, config['url'],
                     run['connection_id'])

    def execute(self, run):
        try:
            self._execute(run)
        except Exception as exc:  # never leave a run marked running
            launched = self._current == run['id']
            self._finish(run['id'], 'unknown' if launched else 'failed', error=(str(exc) or type(exc).__name__)[:300])
            raise
        finally:
            with self._lock:
                self._current = None
                self._child = None
                self._stopping.pop(run['id'], None)

    def _execute(self, run):
        run_id, project_id = run['id'], run['project_id']
        from project_watch.studio.agent_analysis import approved_binding

        settings = self.settings(project_id)
        binding = settings['analysis_binding']
        if binding and (not self.settings_store or binding != approved_binding(self.settings_store.load().model)):
            return self._finish(run_id, 'failed', error='分析模型已变更，请重新授权')
        located = locate_codex()
        if not located:
            return self._finish(run_id, 'failed', error='未找到本机 Codex CLI')
        command, _ = located
        try:
            project = self.service.project(project_id)
            if project.get('status') == 'removed':
                return self._finish(run_id, 'failed', error='项目已移出关注')
            path, config = self.connection(run['connection_id'])
            self._grant(run, path, config, renew=self.settings(project_id)['enabled'])
        except HTTPException as exc:
            return self._finish(run_id, 'failed', error=str(exc.detail))
        except Exception as exc:  # the project, grant or connection changed underneath
            return self._finish(run_id, 'failed', error=str(exc)[:300] or type(exc).__name__)
        if run_id in self._stopping or self._closing.is_set():
            return self._finish(run_id, 'cancelled', error='已停止，Codex 未启动')
        folder = self.home / 'agent-runs' / run_id
        work = folder / 'work'
        work.mkdir(parents=True, exist_ok=True)
        name = 'projectwatch_' + run['connection_id'][:12]
        python, args = bridge_command()
        prefix = f'mcp_servers.{name}'
        foundation = self._needs_foundation(run)
        try:
            gaps, still_open = agent_gaps.find(self.store, project, foundation=foundation)
            gap_text = agent_gaps.instructions(gaps, project)
        except Exception:  # a gap check never stops the round
            gaps, still_open, gap_text = [], None, ''
        argv = [*command, 'exec', '--ignore-user-config', '--skip-git-repo-check', '--sandbox', 'read-only',
                '--ephemeral', '--json', '--color', 'never', '-C', str(work),
                *[arg for tool in LOCAL_TOOLS for arg in ('--disable', tool)],
                '-c', 'web_search="live"',
                '-c', f'{prefix}.command={json.dumps(python)}',
                '-c', f'{prefix}.args={json.dumps(args)}',
                '-c', f'{prefix}.env={{PROJECT_WATCH_AGENT_CONFIG={json.dumps(str(path.resolve()))}}}',
                # Only this server's tools, which the project grant already limits, run without a prompt.
                '-c', f'{prefix}.default_tools_approval_mode="approve"']
        deadline = time.monotonic() + TIMEOUT_SECONDS
        initial = self._collect(run_id, argv, folder, deadline,
                                auto_prompt(project_id, project['name'], name, collect_only=bool(binding),
                                            foundation=foundation, gaps=gap_text))
        # Only a round Codex actually worked through counts; a failed start or login asked nothing.
        if still_open is not None and initial.code == 0 and initial.status in ('done', 'unknown'):
            agent_gaps.mark_asked(self.store, project_id, gaps, still_open, foundation=foundation)
        passes = [initial]
        coverage = None
        result = initial
        if foundation:
            initial = self._confirm_writes(run, initial)
            passes[0] = result = initial
        if foundation and initial.code == 0 and initial.status in ('done', 'failed'):
            # A completed turn that saved nothing can still fill its gaps in the focused pass.
            missing = agent_foundation.remaining(self.store, run, initial.receipts)
            coverage = {'remaining': missing, 'supplement': 'not_needed'}
            if missing:
                coverage['supplement'] = 'skipped'
                try:
                    current = self.settings(project_id)
                    eligible = (settings == current and self.service.project(project_id)['status'] != 'removed'
                                and (not binding or approved_binding(self.settings_store.load().model) == binding))
                    if eligible:
                        path, config = self.connection(run['connection_id'])
                        self._grant(run, path, config, renew=False)
                except (HTTPException, RuntimeError, SettingsUnavailable):
                    eligible = False
                if eligible and run_id not in self._stopping and not self._closing.is_set() and time.monotonic() < deadline:
                    self.store.set_state(agent_foundation.RUN + run_id,
                                         json.dumps({'remaining': missing, 'supplement': 'running'}))
                    extra = self._collect(run_id, argv, folder, deadline,
                                          agent_foundation.followup(project_id, project['name'], missing, collect_only=bool(binding)),
                                          supplement_settings=settings)
                    extra = self._confirm_writes(run, extra)
                    if extra.status not in ('skipped', 'cancelled'):
                        passes.append(extra)
                    coverage = {'remaining': agent_foundation.remaining(self.store, run, initial.receipts + extra.receipts),
                                'supplement': extra.status}
                    if extra.error:
                        coverage['error'] = extra.error
                    if extra.status == 'unknown' or (initial.status == 'failed' and extra.status == 'done'):
                        result = extra
        receipts = [receipt for part in passes for receipt in part.receipts]
        totals = {}
        for key in ('input_tokens', 'output_tokens'):
            tokens = [part.usage.get(key) for part in passes]
            totals[key] = sum(tokens) if all(isinstance(n, int) for n in tokens) else None
        summary = '\n'.join(part.summary for part in passes if part.summary)[:4000]
        self._finish(run_id, result.status, exit_code=result.code, summary=summary, error=result.error,
                     review_binding=binding, receipts=receipts, foundation=coverage, **totals)

    def _confirm_writes(self, run, result):
        from project_watch.studio.agent_results import confirmed_result_batch

        with closing(self.store._connect()) as db:
            started_at = db.execute('SELECT started_at FROM studio_agent_runs WHERE id=?', (run['id'],)).fetchone()[0]
            if any(not confirmed_result_batch(db, run['project_id'], receipt, started_at) for receipt in result.receipts):
                result.status, result.error = 'unknown', '写回回执无法与本轮项目记录对应'
        return result

    def _needs_foundation(self, run):
        project_id = run['project_id']
        if self.store.get_state(agent_foundation.PROJECT + project_id):
            return False
        if run['trigger'] != 'schedule':
            return True
        # A project can elect to wait for its first scheduled update.
        with closing(self.store._connect()) as db:
            return not db.execute("SELECT 1 FROM studio_agent_runs WHERE project_id=? AND status='done' AND id<>?",
                                  (project_id, run['id'])).fetchone()

    def _supplement_settings_match(self, run_id, settings):
        from project_watch.studio.agent_analysis import approved_binding

        with closing(self.store._connect()) as db:
            pid = db.execute('SELECT project_id FROM studio_agent_runs WHERE id=?', (run_id,)).fetchone()[0]
        try:
            return (self.settings(pid) == settings and self.service.project(pid)['status'] != 'removed'
                    and (not settings['analysis_binding'] or approved_binding(self.settings_store.load().model)
                         == settings['analysis_binding']))
        except (HTTPException, SettingsUnavailable):
            return False

    def _collect(self, run_id, argv, folder, deadline, prompt, *, supplement_settings=None):
        supplement = supplement_settings is not None
        output = folder / ('supplement.txt' if supplement else 'last.txt')
        trace_path = folder / 'events.jsonl'
        status, code, error = 'unknown', None, ''
        with trace_path.open('ab' if supplement else 'wb') as log:
            offset = log.tell()
            if offset:
                log.write(b'\n')
                log.flush()
            with self._lock:
                if run_id in self._stopping or self._closing.is_set():
                    return CollectionPass('cancelled', None, '已停止，Codex 未启动', '', {}, [])
                if supplement and not self._supplement_settings_match(run_id, supplement_settings):
                    return CollectionPass('skipped', None, '', '', {}, [])
                try:
                    child = Child([*argv, '-o', str(output), prompt], _child_env(argv), log)
                except OSError as exc:
                    return CollectionPass('failed', None, f'Codex 无法启动：{exc}'[:300], '',
                                          {'input_tokens': 0, 'output_tokens': 0}, [])
                self._child, self._current = child, run_id
            try:
                code = child.wait(max(0, deadline - time.monotonic()))
                status = 'done' if code == 0 else 'failed'
            except subprocess.TimeoutExpired:
                child.terminate()
                error = f'超过 {TIMEOUT_SECONDS // 60} 分钟未结束，已停止；可能已写回部分结果'
            finally:
                with self._lock:
                    self._child = None
                child.close()
        summary, usage, lines, receipts = '', {}, [], []
        completed = False
        pending = Counter()
        with suppress(OSError):
            summary = output.read_text(encoding='utf-8')[:4000].strip()
        with trace_path.open('rb') as trace:
            trace.seek(offset)
            for line in trace.read().decode('utf-8', errors='replace').splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    lines.append(line)
                    continue
                item = event.get('item') or {}
                if item.get('type') == 'mcp_tool_call' and item.get('tool') in WRITE_TOOLS:
                    key = item.get('id') or item['tool']
                    if event.get('type') == 'item.started':
                        pending[key] += 1
                    if event.get('type') == 'item.completed':
                        receipt = _tool_receipt(item)
                        if (item.get('status') == 'completed' and isinstance(receipt.get('saved'), bool)
                                and receipt.get('status') != 'unknown' and receipt.get('operation_status') != 'unknown'):
                            if pending[key]:
                                pending[key] -= 1
                            if receipt['saved'] and item['tool'] in RESULT_TOOLS:
                                receipts.append(receipt)
                if event.get('type') == 'turn.completed':
                    completed = True
                    usage = event.get('usage') or {}
                elif event.get('type') in ('error', 'turn.failed'):
                    lines.append(str(event.get('message') or event.get('error') or ''))
        reason = self._stopping.get(run_id) or ('ProjectWatch 退出时停止；可能已写回部分结果' if self._closing.is_set() else '')
        if reason and status != 'done':
            status, error = 'unknown', reason
        if any(pending.values()):
            status, error = 'unknown', error or '写回结果未确认，请查看项目记录'
        if status == 'done' and not receipts:
            status, error = ('failed' if completed else 'unknown'), 'Codex 结束了，但没有写回结果'
        if status == 'failed' and not error:
            error = (next((line for line in reversed(lines) if line.strip()), '') or f'Codex 退出码 {code}')[-300:]
        return CollectionPass(status, code, error, summary, usage, receipts)

    # ---- lifecycle --------------------------------------------------------------------
    def _interrupt(self, run_id, reason):
        """Caller holds the lock. Stops this run now, or as soon as it starts."""
        self._stopping[run_id] = reason
        if self._current == run_id and self._child is not None:
            self._child.terminate()

    def step(self):
        """One scheduling pass and at most one run. Used by the thread and by tests."""
        if self._closing.is_set():
            return None
        self.schedule_due()
        run = None if self._closing.is_set() else self._claim()
        if run:
            self.execute(run)
        return run

    def _loop(self):
        self.recover()
        while not self._closing.is_set():
            try:
                self.step()
            except Exception:  # keep the runner alive; the run is already recorded
                import logging
                logging.getLogger('project_watch.agent_runs').exception('agent run failed')
            self._wake.wait(60)
            self._wake.clear()

    def start(self):
        self._thread = threading.Thread(target=self._loop, name='agent-runs', daemon=True)
        self._thread.start()

    def request_stop(self):
        with self._lock:
            self._closing.set()
            if self._current:
                self._interrupt(self._current, 'ProjectWatch 退出时停止；可能已写回部分结果')
        self._wake.set()

    def join(self, timeout=15):
        if self._thread is not None:
            self._thread.join(timeout)


def attach(app, service, runner):
    from fastapi import Response

    @app.get('/api/studio/agent/codex')
    def codex(response: Response, refresh: bool = False):
        response.headers['Cache-Control'] = 'no-store'
        if refresh:
            _STATUS_CACHE.clear()
        return codex_status()

    @app.get('/api/studio/projects/{project_id}/agent-auto')
    def auto_view(project_id: str):
        service.project(project_id)
        return runner.view(project_id)

    @app.put('/api/studio/projects/{project_id}/agent-auto')
    def auto_update(project_id: str, body: AutoSettings):
        return runner.configure(project_id, body)

    @app.post('/api/studio/projects/{project_id}/agent-runs', status_code=202)
    def run_now(project_id: str):
        service.project(project_id)
        runner.enqueue(project_id, 'manual')
        return runner.view(project_id)

    @app.post('/api/studio/projects/{project_id}/agent-runs/{run_id}/cancel')
    def cancel(project_id: str, run_id: str):
        runner.cancel(project_id, run_id)
        return runner.view(project_id)
