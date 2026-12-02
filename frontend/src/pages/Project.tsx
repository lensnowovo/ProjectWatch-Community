import { INTERNAL_INFORMATION_VISIBLE, visibleProjectTab } from "../internalInformation";
import { AnimatePresence, motion } from "motion/react";
import { collectionChannelExecution, collectionExecutionLabel } from "../externalCollection";
import { DiscoveredSources } from "../DiscoveredSources";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Link, useLocation, useParams, useSearchParams } from "react-router-dom";
import { AGENT_NAMES, api, type AgentClient, type Category, type BodyCoverage, type ProjectDetail } from "../api";
import { CompetitionView, IndustryView, NewsView } from "../landscape";
import { MetricsView } from "../metrics";
import { Figure, Skeleton, TabSkeleton, VerdictBand } from "../frame";
import { RulesCard, SiteWatchCard } from "../monitor";
import { CadenceCard } from "../signals";
import { UploadDialog } from "../upload";
import { EASE, Page, Reveal, useToast } from "../motion";
import { CompanyOverview, CurrentBrief, KeyFigures, type Tab } from "../overview";
import { PlanView } from "../plan";
import { Drawer, ErrorNote, Spinner, errorMessage, locatorLabel, relTime, useAsync } from "../ui";
import ProjectHeader from "../ProjectHeader";
import CommercialSources from "../CommercialSources";
import { RaceBoard } from "../race";
import { raceRevision } from '../raceData';
import { TrackBoard } from "../track";
import { TechRoutes } from "../tech";
import { projectWork, needsAttention, isMoving } from "../workState";
import { ProjectActivity, useVisiblePoll } from "../Operational";
import { RoundProgress } from '../roundView';
import { CodexAutoStatus, CodexUpdateButton, useCodexAuto } from "../codexAuto";
import { IndustryJudgment, TechnologyJudgment } from "../judgment";
import { insightRevision, workRevision } from "../workState";
import { ClinicalView, PapersView, PatentsView } from "../researchPages";
import { BusinessView, OperationsView, RisksView, internalCounts } from "../internalPages";
import { FinanceAnalysisView } from "../financeAnalysis";
import { useDossierMotion } from '../DossierMotion';
import { ScopeReading, scopeRelations, scopeReports } from '../ScopeReading';
import { externalCollection } from '../externalCollection';
import { PageSummary, type SummarySubject } from "../pageSummary";
import { hasClinicalScope } from '../externalNavigation';

/** Five sections (8945); each holds one or more of the original pages, which stay the URL's ?tab= values so every
 * existing link keeps working. */
type Section = "home" | "internal" | "external" | "scope" | "analysis";
const SECTIONS: { id: Section; label: string; pages: { id: Tab; label: string }[] }[] = [
  { id: "analysis", label: "当前判断", pages: [{ id: "brief", label: "按问题看判断" }] },
  { id: "home", label: "项目总览", pages: [{ id: "overview", label: "公司概览" }] },
  { id: "external", label: "外部信息", pages: [{ id: "external", label: "公司进展" }, { id: "tech-progress", label: "技术进展" }, { id: "trials", label: "临床" }, { id: "papers", label: "论文" },
    { id: "patents", label: "专利与注册" }, { id: "competition", label: "竞争对手" }, { id: "chain", label: "产业链动态" }, { id: "industry", label: "宏观环境" }] },
  { id: "internal", label: "内部信息", pages: [{ id: "ops", label: "经营概览" }, { id: "business", label: "业务与研发" }, { id: "numbers", label: "财务报表" },
    { id: "fin", label: "财务分析" }, { id: "risks", label: "风险与核对" }, { id: "documents", label: "资料与版本" }] },
  { id: "scope", label: "监控范围", pages: [{ id: "plan", label: "监控方案" }] },
];
const VISIBLE_SECTIONS = SECTIONS.filter(s => s.id !== "internal" || INTERNAL_INFORMATION_VISIBLE);
const sectionOf = (t: Tab) => SECTIONS.find((s) => s.pages.some((p) => p.id === t)) ?? SECTIONS[0];


export default function ProjectPage({ onChanged }: { onChanged: () => void }) {
  const { id = "" } = useParams();
  const { state } = useLocation();
  const [params, setParams] = useSearchParams();
  // Core opens the company overview; explicit saved-judgment links remain readable.
  const raw = params.get("tab") as Tab | null;
  const { data: loaded, error, loading, reload } = useAsync(() => api.project(id), [id]);
  const data = useMemo(() => loaded?.project.id === id ? { ...loaded, status_stale: !!error } : null, [loaded, error, id]);
  const defaultTab = data?.capabilities?.insight_generation === true ? "brief" : "overview";
  const tab: Tab = raw && VISIBLE_SECTIONS.some((s) => s.pages.some((p) => p.id === raw)) ? raw : defaultTab;
  const dossierMotion = useDossierMotion(data, tab === 'overview');
  const busy = data?.jobs.some((j) => j.status === "queued" || j.status === "running")
    || data?.documents.some((d) => d.status === "queued" || d.status === "processing")
    || (data?.model_ready && (data?.pending_documents ?? 0) > 0);

  useEffect(()=>{
    window.addEventListener('project-summary-requested',reload);
    return ()=>window.removeEventListener('project-summary-requested',reload);
  },[reload]);
  const stopped = data?.execution?.analysis === "stopped" && data?.execution?.parsing === "stopped";
  // While work runs, a small revision is checked every 4 s and the full page (often 1-2 MB) is
  // fetched only when it changed; the full page is still refreshed every 30 s.
  const revision = useRef<{ id: string; value: string } | null>(null);
  const checkRevision = useCallback(async () => {
    const { revision: value } = await api.projectRevision(id);
    const previous = revision.current;
    revision.current = { id, value };
    if (previous?.id === id && previous.value !== value) await reload();
  }, [id, reload]);
  useVisiblePoll(checkRevision, 4000, Boolean(busy && !stopped));
  useVisiblePoll(reload, 30000);

  if (loading && !data) return <Page className="page-wide page-project"><div className="project-head-skel"><Skeleton lines={2} /></div><TabSkeleton label="加载项目" /></Page>;
  if (error && !data) return <Page><ErrorNote error={error} /></Page>;
  if (!data) return null;

  const { project } = data;
  const externalCount = Object.values(data.counts).reduce((total, count) => total + (count ?? 0), 0);
  const commercialRevision = data.jobs.map(j => `${j.id}:${j.status}`).join("|");
  const setTab = (t: Tab) => setParams(previous => {
    const next = new URLSearchParams(previous);
    const target = visibleProjectTab(t, defaultTab);
    if (target === defaultTab) next.delete('tab'); else next.set('tab', target);
    return next;
  });
  const section = sectionOf(tab);
  const scopeMoving = !data.status_stale && data.jobs.some(j => ['collect', 'analyze', 'external', 'external_followup', 'public_profile'].includes(j.kind) && j.status === 'running'
    && isMoving(j.runtime?.state ?? 'unknown'));

  return (
    <Page className="page-wide page-project">
      {!!error && <ErrorNote error="状态暂时无法刷新，以下保留上次读取的结果。" />}
      <Header detail={data} goto={setTab} onReload={() => { reload(); onChanged(); }} onRemoved={onChanged} status={<Progress detail={data} onReload={reload} />} />
      {state?.agentStart?.id === project.id && project.execution_mode === "agent" &&
        <AgentStartNotice client={state.agentStart.client} prompt={state.agentStart.prompt} startFailed={state.agentStart.startFailed} />}
      <div className="tabs-row">
      <nav className="tabs" aria-label="项目内容">
        {VISIBLE_SECTIONS.map((sec, i) => (
          <button key={sec.id} className={section.id === sec.id ? "on" : ""} aria-current={section.id === sec.id ? "page" : undefined}
            onClick={() => section.id !== sec.id && setTab(sec.pages[0].id)}>
            {section.id === sec.id && <motion.span layoutId="tab-underline" className="tab-underline" transition={{ type: "spring", stiffness: 500, damping: 40 }} />}
            <span className="tab-no">0{i + 1}</span>{sec.label}
            {sec.id === 'scope' && scopeMoving && <span className="scope-running" role="status" aria-label="监控范围正在运行" />}
            {sec.id === "external" && externalCount > 0 && <span className="count">{externalCount}</span>}
            {sec.id === "internal" && data.documents.length > 0 && <span className="count">{data.documents.length}</span>}
          </button>
        ))}
      </nav>
      </div>
      {section.id === "external" && <CategoryStrip key={`categories:${data.project.id}`} detail={data} page={tab} go={setTab} />}
      {section.id === "external" && isTechnicalPage(tab) && <TechnologyNavigation detail={data} page={tab} go={setTab} />}
      {section.id === "external" && <DiscoveredSources key={`sources:${data.project.id}`} projectId={data.project.id}
        revision={data.collection_report?.observed_at ?? commercialRevision} />}
      {section.id === "internal" && <PageStrip label="内部信息分区" page={tab} go={setTab} cells={internalCounts(data)} />}
      {section.pages.length > 1 && section.id !== "external" && section.id !== "internal" && <nav className="subtabs" aria-label={`${section.label}分区`}>
        {section.pages.map((p) => <button key={p.id} className={tab === p.id ? "on" : ""} aria-current={tab === p.id ? "page" : undefined} onClick={() => setTab(p.id)}>
          {p.label}{p.id === "documents" && data.documents.length > 0 && <span className="count">{data.documents.length}</span>}</button>)}
      </nav>}
      <AnimatePresence mode="wait" initial={false}>
        <motion.div key={tab} className="tab-panel" initial={{ opacity: 0, y: 4 }} animate={{ opacity: 1, y: 0, transition: { duration: 0.22, ease: EASE } }}
          exit={{ opacity: 0, transition: { duration: 0.1 } }}>
          {["overview","external","trials","papers","patents","competition","chain","ops","business","numbers","fin","risks"].includes(tab) && <PageSummary key={`${id}:${tab}`} detail={data} subject={tab as SummarySubject} />}
          {tab === "overview" && <CompanyOverview detail={data} onReload={reload} dossierMotion={dossierMotion} />}
          {tab === "plan" && <PlanView projectId={id} company={data.project.short_name || data.project.name} detail={data}
            reference={monitoringReference(data)} />}
          {tab === "brief" && <CurrentBrief detail={data} goto={setTab} onReload={reload}
            aside={<Note projectId={project.id} initial={project.note ?? ""} onSaved={reload} />} />}
          {tab === "ops" && <OperationsView detail={data} go={setTab} />}
          {tab === "business" && <BusinessView detail={data} go={setTab} />}
          {tab === "risks" && <RisksView detail={data} go={setTab} />}
          {tab === "fin" && <FinanceAnalysisView detail={data} go={setTab} />}
          {tab === "numbers" && <MetricsView metrics={data.metrics} issues={data.issues ?? []} finance={data.finance} risks={data.profile?.risks}
            figures={<KeyFigures numbers={data.finance?.key_numbers} />} />}
          {tab === "external" && <NewsView detail={data} financing={<CommercialSources projectId={id} revision={commercialRevision} onChanged={reload} />} />}
          {tab === "tech-progress" && <TechnologyProgress detail={data} />}
          {tab === "trials" && <ClinicalView detail={data} />}
          {tab === "papers" && <PapersView detail={data} />}
          {tab === "patents" && <PatentsView detail={data} />}
          {tab === "competition" && <CompetitionView detail={data} onReload={reload}
            race={data.capabilities?.insight_projections === true && <RaceBoard projectId={id} revision={raceRevision(data)} />}
            financing={<CommercialSources projectId={id} revision={commercialRevision} peers onChanged={reload} />} />}
          {tab === "chain" && <ScopeReading key={id} detail={data} />}
          {tab === "industry" && <MacroEnvironment key={id} detail={data} />}
          {tab === "documents" && <DocumentsTab detail={data} onUploaded={reload} />}
        </motion.div>
      </AnimatePresence>
      {!project.activated && project.status !== 'paused' && (
        <div className="note">尚未启动自动监控。
          <button className="link" onClick={() => api.activate(id).then(() => reload())}>立即启动</button>
        </div>
      )}
    </Page>
  );
}

function AgentStartNotice({ client, prompt, startFailed }: { client: AgentClient; prompt?: string; startFailed: boolean }) {
  const [status, setStatus] = useState("");
  if (startFailed) return <p role="status" className="small muted">项目已创建，启动状态待确认。可在任务页查看。</p>;
  if (!prompt) return null;
  return <div className="actions">
    <span className="small">{`把研究指令发给 ${AGENT_NAMES[client]} 即可开始。`}</span>
    <button className="btn btn-sm" type="button" onClick={async () => {
      try { await navigator.clipboard.writeText(prompt); setStatus("已复制"); }
      catch { setStatus("无法复制"); }
    }}>复制研究指令</button>
    <span className="small" role="status">{status}</span>
  </div>;
}

function Header({ detail, goto, onReload, status, onRemoved }: { detail: ProjectDetail; goto: (tab: Tab) => void; onReload: () => void; status: React.ReactNode; onRemoved: () => void }) {
  const { project } = detail;
  const [adding, setAdding] = useState(false);
  const removed = project.status === "removed";
  // One source for the header button and the status line under it.
  const codex = useCodexAuto(project.id, project.execution_mode === "agent", onReload);
  const restore = async () => {
    setError(null);
    try { await api.restoreProject(project.id); toast("已恢复关注"); onRemoved(); onReload(); }
    catch (e) { setError(e); }
  };
  const [error, setError] = useState<unknown>(null);
  const toast = useToast();
  const [refreshing, setRefreshing] = useState(false);
  const refresh = async () => {
    if (refreshing) return;
    setError(null); setRefreshing(true);
    try {
      await api.refresh(project.id, "external");
      toast("已加入更新队列");
      onReload();
    } catch (e) {
      setError(e);
    } finally { setRefreshing(false); }
  };
  const toggle = async () => {
    const next = project.status === "paused" ? "active" : "paused";
    await api.patchProject(project.id, { status: next });
    toast(next === "paused" ? "已暂停自动监控" : "已恢复自动监控", "info");
    onReload();
  };

  return (
    <>
      {removed && <div className="removed-banner" role="status">
        <span><strong>已移出关注</strong>：不再自动更新，也不出现在列表中；资料与历史记录仍保留在本机。</span>
        <button className="btn btn-sm" onClick={restore}>恢复关注</button>
      </div>}
      <ProjectHeader detail={detail} goto={goto} actions={removed ? null : <>
        {INTERNAL_INFORMATION_VISIBLE && <button className="btn project-upload" onClick={() => setAdding(true)}>＋ 上传资料</button>}
        {project.execution_mode === "agent" ? <CodexUpdateButton projectId={project.id} codex={codex} /> : <>
          <button className="btn" onClick={refresh} disabled={!project.activated || refreshing}>{refreshing ? '正在检查…' : '立即更新'}</button>
          <button className="btn btn-ghost" onClick={toggle}>{project.status === "paused" ? "恢复监控" : "暂停监控"}</button>
        </>}
      </>} status={status} notice={project.execution_mode === "agent" && !removed
        ? <CodexAutoStatus projectId={project.id} codex={codex} /> : null} />
      {INTERNAL_INFORMATION_VISIBLE && <UploadDialog projectId={project.id} open={adding} onClose={() => setAdding(false)} onAdded={onReload} />}
      <ErrorNote error={error} />
    </>
  );
}

export function Progress({ detail, onReload }: { detail: ProjectDetail; onReload: () => void }) {
  const work = projectWork(detail);
  const failed = work.failures.find(j => j.status === "failed");
  const reason = work.stop ? errorMessage(work.stop.error) : failed?.error ? errorMessage(failed.error) : "";
  return <div className="progress op-project-progress">
    <ProjectActivity detail={detail} />
    {(needsAttention(work.state) || work.stop) && <div className="op-help muted small">
      {/* Most reasons already end with it; it was shown twice. */}
      {!reason.includes("已有结果保留") && "已有结果保留。"}
      {reason && <span>{reason}</span>}
    </div>}
    {/* Stage by stage: collected material is visible before analysis; a failed analysis can be redone from it. */}
    <RoundProgress projectId={detail.project.id} onReload={onReload} />
    {work.state === "agent" && <Link to={`/agents?project=${detail.project.id}`}>连接 Agent →</Link>}
    {detail.brief?.origin && <span className="muted small">{detail.brief.origin.producer} · 本批由外部 Agent 写回</span>}
    {detail.detail_summary?.status === "partial" && !work.moving && <span className="muted small">
      本次整理保留 {detail.detail_summary.fact_count} 条结果 · {detail.detail_summary.rejected} 条线索未采纳 · {detail.detail_summary.unquantified} 条金额未明确
    </span>}
    {detail.project.last_external_at && !work.moving && <span className="muted small">外部信息更新于 {relTime(detail.project.last_external_at)}</span>}
  </div>;
}
function Note({ projectId, initial, onSaved }: { projectId: string; initial: string; onSaved: () => void }) {
  const [value, setValue] = useState(initial);
  const [state, setState] = useState<"" | "saving" | "saved">("");
  const toast = useToast();
  useEffect(() => setValue(initial), [initial]);
  const save = async () => {
    setState("saving");
    await api.patchProject(projectId, { note: value });
    setState("saved");
    toast("已保存你的判断");
    onSaved();
  };
  return (
    <Reveal as="section" className="card card-pad">
      <div className="card-head"><h3>我的判断</h3>{state === "saved" && <span className="muted small">已保存</span>}</div>
      <textarea rows={5} value={value} placeholder="项目看法与跟进要点（本机保存，AI 不改写）"
        onChange={(e) => { setValue(e.target.value); setState(""); }} />
      <div className="actions">
        <button className="btn btn-sm" disabled={value === initial || state === "saving"} onClick={save}>保存</button>
      </div>
    </Reveal>
  );
}

type CoverageKey = Category | "chain" | "technology" | "filing" | "registry" | "cn_trial" | "site" | "watch" | "thread" | "tender" | "license";
const COVERAGE_ROWS: { key: CoverageKey; label: string; free: boolean }[] = [
  { key: "company", label: "公司新闻", free: true },
  { key: "site", label: "公司官网页面", free: true },
  { key: "watch", label: "我的关注点", free: true },
  { key: "thread", label: "事件线索后续", free: true },
  { key: "tender", label: "招投标（政府采购平台）", free: false },
  { key: "license", label: "资质与许可（监管部门网站）", free: false },
  { key: "competitor", label: "竞品动态", free: true },
  { key: "chain", label: "产业链动态", free: true },
  { key: "industry", label: "赛道动态", free: true },
  { key: "policy", label: "政策监管", free: true },
  { key: "technology", label: "技术动态", free: true },
  { key: "paper", label: "论文（OpenAlex）", free: true },
  { key: "trial", label: "临床试验（ClinicalTrials.gov）", free: true },
  { key: "patent", label: "专利", free: false },
  { key: "filing", label: "上市公司公告（巨潮资讯）", free: true },
  { key: "cn_trial", label: "国内临床登记与审评", free: false },
  { key: "registry", label: "工商变更", free: false },
];

export function Coverage({ detail }: { detail: ProjectDetail }) {
  const current = detail.collection_report;
  if (current?.schema_version === 1) return <section className="coverage-block">
    <p className="muted small">{current.job_status === 'running' || current.job_status === 'queued' ? '本轮采集' : '最近一轮采集'}</p>
    <table className="coverage"><tbody>{COVERAGE_ROWS.map(row => <tr key={row.key}>
      <td>{row.label}</td><td>{collectionExecutionLabel(collectionChannelExecution(current, row.key), current.active)}
        {(current.channels[row.key]?.added ?? 0) > 0 ? ` · 新收录 ${current.channels[row.key].added} 条来源` : null}
      </td></tr>)}</tbody></table></section>;
  const plan = detail.plan;
  const report = plan?.last_report ?? {};
  // Judge “needs configuring” by today's settings; the round's own flags only say what that round could use.
  const hasSearch = detail.search_ready ?? plan?.has_search;
  const hasRegistry = detail.registry_ready ?? plan?.has_registry;
  return (
    <>
      <section className="coverage-block">
        {!plan && <p className="muted small">第一次检索完成后显示。</p>}
        {plan && (
          <table className="coverage">
            <tbody>
              {COVERAGE_ROWS.map((row) => {
                const r = report[row.key];
                let status: React.ReactNode;
                if (r?.execution) status = <span>{collectionExecutionLabel(r.execution)}
                  {r.added > 0 ? ` · 新收录 ${r.added} 条来源` : null}</span>;
                else if (plan.collection_report?.schema_version === 1 && plan.collection_report.job_id === plan.round_id)
                  status = <span className="muted">本轮未纳入</span>;
                else if (row.key === "trial" && !plan.is_biomed) status = <span className="muted">不适用</span>;
                else if (row.key === "cn_trial" && !plan.is_biomed) status = <span className="muted">不适用</span>;
                else if ((row.key === "patent" || row.key === "cn_trial" || row.key === "tender" || row.key === "license") && !hasSearch) status = <Link to="/settings" className="muted">需配置搜索服务</Link>;
                else if (row.key === "registry" && !hasRegistry) status = <Link to="/settings" className="muted">需配置工商数据服务</Link>;
                else if (!r && !plan.has_search && hasSearch) status = <span className="muted">下次更新时检索</span>;
                else if (!r && (row.key === "watch" || row.key === "thread")) status = <span className="muted">暂无</span>;
                else if (!r && row.key === "site") status = <span className="muted">见“官网监测”</span>;
                else if (!r) status = <span className="muted">未检索</span>;
                else if (r.errors.length && !r.checked) status = <span className="text-warn" title={r.errors.join("\n")}>检索失败</span>;
                else status = <span>{row.key === "site" ? "变化" : "新增"} {r.added}{r.errors.length ? <span className="text-warn" title={r.errors.join("\n")}> · 部分失败</span> : null}</span>;
                return <tr key={row.key}><td>{row.label}</td><td className="num">{status}</td></tr>;
              })}
            </tbody>
          </table>
        )}
      </section>
    </>
  );
}

/** The search terms the system generated for this company (the plan itself lives on 监控方案). */
function QueryTerms({ detail }: { detail: ProjectDetail }) {
  const plan = detail.plan;
  return (
    <>
      {plan && (
        <section>
          <dl className="plan">
            <dt>公司检索词</dt><dd>{plan.company_queries.join("、") || "—"}</dd>
            {plan.people.length > 0 && <><dt>核心人物</dt><dd>{plan.people.join("、")}</dd></>}
            <dt>赛道</dt><dd>{plan.industry_queries.join("、") || "—"}</dd>
            {plan.policy_queries.length > 0 && <><dt>政策</dt><dd>{plan.policy_queries.join("、")}</dd></>}
            {plan.affiliation_names.length + plan.paper_queries.length > 0 && <><dt>论文</dt><dd>{[...plan.affiliation_names, ...plan.paper_queries].join("、")}</dd></>}
            {plan.is_biomed && <><dt>临床申办方</dt><dd>{plan.trial_sponsors.join("、") || "—"}</dd></>}
          </dl>
          <p className="muted small">AI 生成，随资料更新；关注点与检索方向在本页上方调整。</p>
        </section>
      )}
    </>
  );
}

function Documents({ detail, onUploaded }: { detail: ProjectDetail; onUploaded: () => void }) {
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const [adding, setAdding] = useState(false);
  const [dragging, setDragging] = useState(false);
  const upload = async (files: FileList) => {
    setBusy(true);
    setError(null);
    try {
      for (const f of Array.from(files)) await api.uploadFile(detail.project.id, f);
      onUploaded();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  const retry = async (sourceId: string) => {
    setError(null);
    try { await api.retryFile(detail.project.id, sourceId); onUploaded(); }
    catch (e) { setError(e); }
  };
  const STATUS: Record<string, string> = { queued: "等待识别", processing: "正在识别文字", completed: "已识别", needs_ocr: "部分页面未识别", failed: "识别失败" };
  return (
    <div className="documents">
      <div className={`dropzone ${dragging ? "drag" : ""}`} role="button" tabIndex={0}
        onDragOver={(e) => { e.preventDefault(); setDragging(true); }}
        onDragLeave={() => setDragging(false)}
        onDrop={(e) => { e.preventDefault(); setDragging(false); upload(e.dataTransfer.files); }}
        onClick={() => setAdding(true)}>
        {busy ? <Spinner label="上传中" /> : <><strong>拖入文件，或点击添加资料</strong><span className="muted">文件 / 公开链接 · 自动解析</span></>}
      </div>
      <UploadDialog projectId={detail.project.id} open={adding} onClose={() => setAdding(false)} onAdded={onUploaded} />
      <ErrorNote error={error} />
      {detail.documents.some((d) => d.status === "needs_ocr") && <div className="note">
        {detail.ocr?.available ? "部分页面未识别，可重试；已识别内容仍可分析。" : "缺少中文 OCR，请安装 OCR 版本后重试；已识别内容保留。"}
      </div>}
      {detail.documents.length > 0 && (
        <div className="card">
          <table className="table">
            <thead><tr><th>文件</th><th>收到时间</th><th>状态</th><th /></tr></thead>
            <tbody>
              {detail.documents.map((d) => (
                <tr key={d.id}>
                  <td className="cell-title">{d.name}</td>
                  <td className="muted">{new Date(d.created_at).toLocaleString("zh-CN")}</td>
                  <td><span className={`tag ${d.status === "completed" ? "tag-ok" : d.status === "failed" || d.status === "needs_ocr" ? "tag-warn" : ""}`}>{d.status === "needs_ocr" && !d.fragments ? "未读到文字" : STATUS[d.status] ?? d.status}</span>{d.error && <span className="muted small"> {d.error}</span>}{!!d.fragments && <span className="muted small"> · 已读 {d.fragments} 段</span>}</td>
                  <td><DocOpen id={d.id} name={d.name} disabled={!d.fragments && d.status !== "completed"} />
                    {(d.status === "failed" || d.status === "needs_ocr") && <button className="link" onClick={() => retry(d.id)}>重新识别</button>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p className="muted small">原件本机保存。</p>
    </div>
  );
}

/** 资料库: the owner's own files. Public collection receipts and controls live on 监控范围. */
function DocumentsTab({ detail, onUploaded }: { detail: ProjectDetail; onUploaded: () => void }) {
  const docs = detail.documents;
  const pending = docs.filter((d) => d.status === "needs_ocr" || d.status === "failed").length;
  const read = docs.filter((d) => d.status === "completed" || d.fragments).length;
  return (
    <div className="tab-frame documents-frame">
      <VerdictBand eyebrow="资料库" meta="原件本机保存"
        title={docs.length ? `${read} 份内部资料已读入${pending ? `，${pending} 份需要处理` : ""}` : "还没有内部资料：上传 BP、年报或经营月报"}
        figures={<>
          <Figure label="内部资料" value={docs.length} unit="份" note={docs.length ? `已读入 ${read} 份` : "拖入或点击上传"} />
          <Figure label="需要处理" value={pending} unit="份" note="未识别或识别失败" tone={pending ? "warn" : undefined} />
        </>} />
      <Documents detail={detail} onUploaded={onUploaded} />
    </div>
  );
}

/** Public collection: last round per source, article bodies, search terms, filters, site pages, cadence. */
export function monitoringReference(detail: ProjectDetail) {
  const c = detail.body_coverage;
  const rate = c && c.total ? Math.round(((c.article + c.twin) / Math.max(1, c.total - (c.declined ?? 0))) * 100) : null;
  // The fold title already names each card, so its own heading is hidden (styles.css .ref-card).
  const card = (body: ReactNode) => <div className="ref-card">{body}</div>;
  return [
    { key: "coverage", title: "上一轮结果", note: "每类来源的新增与失败", body: <Coverage detail={detail} /> },
    { key: "body", title: "报道正文", note: rate !== null ? `读取率 ${rate}%` : undefined, body: c && c.total > 0 ? card(<BodyCoverageCard c={c} />) : null },
    { key: "terms", title: "检索词", note: "系统生成", body: detail.plan ? <QueryTerms detail={detail} /> : null },
    { key: "rules", title: "过滤规则", body: card(<MonitorRules detail={detail} />) },
    { key: "site", title: "官网监测", body: card(<MonitorSources detail={detail} />) },
    { key: "cadence", title: "监控节奏", body: card(<MonitorCadence detail={detail} />) },
  ];
}

function DocOpen({ id, name, disabled }: { id: string; name: string; disabled: boolean }) {
  const [open, setOpen] = useState(false);
  const { data } = useAsync(() => (open ? api.fragments(id) : Promise.resolve(null)), [open, id]);
  return (
    <>
      <button className="link" disabled={disabled} onClick={() => setOpen(true)}>阅读</button>
      <Drawer open={open} onClose={() => setOpen(false)} eyebrow="资料" title={name}>
        {!data && <Spinner />}
        {data?.map((f) => <p key={f.id} className="frag"><span className="frag-loc">{locatorLabel(f.locator)}</span>{f.text}</p>)}
      </Drawer>
    </>
  );
}

function BodyCoverageCard({ c }: { c: BodyCoverage }) {
  const parts = [
    { key: "article", label: "原文／部分正文", n: c.article },
    { key: "twin", label: "其他来源转载", n: c.twin },
    { key: "summary", label: "搜索引擎摘要", n: c.summary },
    { key: "none", label: "仅标题／短摘要", n: c.none },
    { key: "declined", label: "判断为同名或无关，未读取", n: c.declined ?? 0 },
  ];
  const judged = c.article + c.twin;
  const considered = Math.max(1, c.total - (c.declined ?? 0));
  return (
    <section className="card card-pad body-coverage">
      <div className="card-head">
        <h3>报道正文</h3>
        <span className="muted small">近 30 天收集 · AI 依据正文判断的比例 {Math.round((judged / considered) * 100)}%</span>
      </div>
      <div className="cov-bar" role="img" aria-label={parts.map((p) => `${p.label} ${p.n}`).join("，")}>
        {parts.filter((p) => p.n).map((p) => <span key={p.key} className={`cov-${p.key}`} ref={(el) => el?.style.setProperty("flex-grow", String(p.n))} />)}
      </div>
      <ul className="cov-legend">
        {parts.map((p) => <li key={p.key}><i className={`cov-${p.key}`} />{p.label}<b className="num">{p.n}</b></li>)}
      </ul>
      {c.outlets.some((o) => o.read < o.total) && (
        <>
          <h4>读取困难的网站</h4>
          <ul className="cov-outlets">
            {c.outlets.filter((o) => o.read < o.total).slice(0, 5).map((o) => (
              <li key={o.host}><span>{o.host}</span><span className="num muted">{o.read}/{o.total}</span></li>
            ))}
          </ul>
        </>
      )}
      <p className="muted small">原文不可读时采用转载或搜索摘要；仅有标题时保守判断。</p>
    </section>
  );
}

function MonitorSources({ detail }: { detail: ProjectDetail }) {
  const { data, reload } = useAsync(() => api.monitor(detail.project.id), [detail.project.id, detail.project.last_external_at]);
  if (!data) return null;
  return <SiteWatchCard projectId={detail.project.id} website={detail.project.website} state={data} onChanged={reload} />;
}

function MonitorRules({ detail }: { detail: ProjectDetail }) {
  const { data, reload } = useAsync(() => api.monitor(detail.project.id), [detail.project.id, detail.project.last_external_at]);
  if (!data) return null;
  return <RulesCard projectId={detail.project.id} rules={data.rules} onChanged={reload} />;
}

function MonitorCadence({ detail }: { detail: ProjectDetail }) {
  const { data } = useAsync(() => api.signals(detail.project.id), [detail.project.id, detail.project.last_external_at]);
  return <CadenceCard data={data ?? null} />;
}

/** 行业环境 reads the same AI cross-analysis as the cover; each part renders nothing until it exists. */
function IndustryInsight({ projectId, revision, part, onSettled }: { projectId: string; revision: string; part: "industry" | "technology"; onSettled?: () => void }) {
  const { data, loading, error, reload } = useAsync(() => api.insight(projectId), [projectId, revision]);
  const settled = !loading || !!data;
  useEffect(() => { if (settled) onSettled?.(); }, [settled]); // eslint-disable-line react-hooks/exhaustive-deps
  if (!settled) return null; // Analysis sections settle in order; the independent news list stays available.
  if(error)return <div><ErrorNote error={error}/><button className="link small" onClick={reload}>重新读取已保存判断</button></div>;
  if(!data?.record)return <p className="scope-quiet">暂无分析判断。</p>;
  return part === "industry" ? <IndustryJudgment view={data} compact /> : <TechnologyJudgment view={data} compact />;
}

/** 外部信息 at a glance (8945) and its navigation: one cell per page with the count of what was collected for it. */
const STRIP: { page: Tab; label: string; cats: Category[]; always: true }[] = [
  { page: "external", label: "公司进展", cats: ["company"], always: true },
  { page: "tech-progress", label: "技术进展", cats: ["paper", "patent", "trial"], always: true },
  { page: "competition", label: "竞品动态", cats: ["competitor"], always: true },
  { page: "chain", label: "产业链动态", cats: [], always: true },
  { page: "industry", label: "宏观环境", cats: ["industry", "policy"], always: true },
];

export function CategoryStrip({ detail, page, go }: { detail: ProjectDetail; page: Tab; go: (page: Tab) => void }) {
  const {data:plan,error,loading}=useAsync(()=>api.monitoringPlan(detail.project.id),[detail.project.id,workRevision(detail)]);
  const chainCount=plan?scopeReports(plan,scopeRelations(plan,detail.project.id,'chain')).length:null;
  const cells = STRIP.map((s) => {
    const collection=externalCollection(detail, s.page==='chain'?['chain']:s.page==='industry'?['industry','policy','technology']:s.cats);
    const counts = {...detail.counts, ...detail.research_source_counts};
    const empty = s.cats.every(c => !(counts[c] ?? 0));
    return ({ ...s,
    n: s.page==='chain'?chainCount:s.cats.reduce((a, c) => a + (counts[c] ?? 0), 0),
    note: s.page==='tech-progress'?(empty?collection.label:'研究来源'):s.page==='chain'?(chainCount!==null?'近期匹配':error?'读取失败':loading?'读取中':collection.label):empty?collection.label:undefined,
    hint: s.page==='tech-progress'?'已收录的论文、专利与临床来源总数；不包含摘要和技术关联报道，不代表技术突破数量。':s.page==='chain'?'已纳入产业链关联的近期匹配报道，按事件去重；每个关联最多读取 3 条，不是全部产业链新闻数。':empty?`本栏目暂无收录。${collection.description}`:undefined,
  }); });
  return <PageStrip label="外部信息分区" page={isTechnicalPage(page)?"tech-progress":page} go={go} cells={cells} />;
}

/** One strip for every multi-page section: each cell is a page and the count of what it reads. */
export function PageStrip({ label, page, go, cells }: { label: string; page: Tab; go: (page: Tab) => void; cells: { page: Tab; label: string; n: number|null; note?:string; hint?:string }[] }) {
  return <nav className="cat-strip" aria-label={label}>
    {cells.map((c) => <button key={c.page} className={page === c.page ? "on" : ""} aria-current={page === c.page ? "page" : undefined}
      title={c.hint} onClick={() => go(c.page)}><span>{c.label}</span><b>{c.n??'—'}{c.note && <small className="cat-count-note">{c.note}</small>}</b></button>)}
  </nav>;
}

export const MACRO_TABS = [{id:'industry',label:'行业监控'},{id:'policy',label:'政策监控'},{id:'technology',label:'技术监控'}] as const;
export type MacroTab = typeof MACRO_TABS[number]['id'];
export const macroTab = (value:string|null):MacroTab => MACRO_TABS.find(t=>t.id===value)?.id??'industry';
export function MacroEnvironment({detail}: {detail:ProjectDetail}) {
  const [params,setParams]=useSearchParams();
  const selected=macroTab(params.get('macro'));
  const select=(id:MacroTab)=>setParams(previous=>{const next=new URLSearchParams(previous);next.set('tab','industry');next.set('macro',id);return next;});
  const projections=detail.capabilities?.insight_projections===true;
  const details=selected==='technology'?<ScopeReading key={detail.project.id} detail={detail} scope="science"/>:<IndustryView key={`${detail.project.id}-${selected}`} detail={detail} part={selected} compact={projections}/>;
  return <section aria-label="宏观环境">
    <nav className="macro-navigation" role="tablist" aria-label="宏观环境分区">{MACRO_TABS.map((t,i)=><button key={t.id} id={`macro-${t.id}`} role="tab" aria-selected={t.id===selected} aria-controls="macro-panel" tabIndex={t.id===selected?0:-1} onClick={()=>select(t.id)} onKeyDown={e=>{
      const index=e.key==='Home'?0:e.key==='End'?2:e.key==='ArrowRight'?(i+1)%3:e.key==='ArrowLeft'?(i+2)%3:-1;
      if(index<0)return;e.preventDefault();select(MACRO_TABS[index].id);document.getElementById(`macro-${MACRO_TABS[index].id}`)?.focus();
    }}>{t.label}</button>)}</nav>
    <div id="macro-panel" role="tabpanel" aria-labelledby={`macro-${selected}`} key={selected}>
      <PageSummary detail={detail} subject={selected} />
      <header className="scope-reading-head macro-reading-head"><h2>{MACRO_TABS.find(t=>t.id===selected)?.label}</h2></header>
      {projections?<IndustryFrame projectId={detail.project.id} revision={`${detail.project.last_external_at??''}|${detail.jobs.map(j=>`${j.id}:${j.status}`).join('|')}`} insightRevision={insightRevision(detail)} part={selected} details={details}/>:<div className="macro-reading">{selected==='technology' && <p className="muted small">当前版本尚无技术路线分析；以下保留已纳入的技术关联报道。</p>}{details}</div>}
    </div>
  </section>;
}

/** Only the selected subject mounts. Stored news never waits for analysis to finish. */
export function IndustryFrame({ projectId, revision, insightRevision, details, part='industry' }: { projectId: string; revision: string; insightRevision: string; details: ReactNode; part?:MacroTab }) {
  return <div className="tab-frame industry-frame macro-reading">
    {part==='industry' && <><IndustryInsight projectId={projectId} revision={insightRevision} part="industry"/><TrackBoard projectId={projectId} revision={revision} keys={['demand','capital','price']}/></>}
    {part==='policy' && <TrackBoard projectId={projectId} revision={revision} keys={['policy']}/>}
    {part==='technology' && <><IndustryInsight projectId={projectId} revision={insightRevision} part="technology"/><TechRoutes projectId={projectId} revision={insightRevision}/></>}
    {details}
  </div>;
}


const isTechnicalPage = (page: Tab) => ['tech-progress','trials','papers','patents'].includes(page);
export function TechnologyNavigation({detail,page,go}: {detail:ProjectDetail;page:Tab;go:(page:Tab)=>void}) {
  const tabs: {id:Tab;label:string}[] = [{id:'tech-progress',label:'研发进展'},
    ...(hasClinicalScope(detail)||page==='trials'?[{id:'trials' as Tab,label:'临床进展'}]:[]),
    {id:'papers',label:'论文'},{id:'patents',label:'专利与注册'}];
  return <nav className="macro-navigation" aria-label="技术进展分类">{tabs.map(t=><button key={t.id} aria-current={page===t.id?'page':undefined} className={page===t.id?'on':''} onClick={()=>go(t.id)}>{t.label}</button>)}</nav>;
}
function TechnologyProgress({detail}: {detail:ProjectDetail}) {
  return <section className="tab-frame macro-reading" aria-label="技术进展">
    <PageSummary detail={detail} subject="technology" />
    <IndustryInsight projectId={detail.project.id} revision={insightRevision(detail)} part="technology" />
    <ScopeReading detail={detail} scope="science" />
  </section>;
}
