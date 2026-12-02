import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { AnimatePresence, MotionConfig, motion, useReducedMotion } from "motion/react";
import { AGENT_NAMES as LABEL, api, type AgentClient as Client, type AnalysisTarget, type CodexStatus, type Project, type ResolveResult } from "../api";
import { entityIssue } from "../entityValidation";
import { Page } from "../motion";
import { useVisiblePoll } from "../Operational";
import { ErrorNote, relTime } from "../ui";
import ProjectEntryHeading from "./ProjectEntryHeading";
import ProjectEntryForm from "./ProjectEntryForm";
import ProjectEntryMatches, { companyChoices, projectEntryEntity, type MatchSelection } from "./ProjectEntryMatches";
import "./agents.css";

type Instance = Awaited<ReturnType<typeof api.instanceAgentConnections>>[number];
type Connection = Awaited<ReturnType<typeof api.agentConnection>>;
type LinkState = "idle" | "waiting" | "stale" | "live";
type Made = { project: Project; connection: Connection; auto?: boolean; hybrid?: boolean; startFailed?: boolean };

const HINT: Record<Client, string> = { codex: "本机 Codex CLI 或桌面版", workbuddy: "WorkBuddy 的 MCP 连接器" };

/** Connect the client first and confirm it really reached ProjectWatch; then create projects. */
export default function AgentsPage() {
  return <Page className="page-workspace setup-page agents-page">
    <header className="settings-heading"><h1>连接 Agent</h1><p>在 Codex 或 WorkBuddy 对话，在这里查看项目与结果。</p></header>
    <AgentConnection />
    <p className="small"><Link to="/setup?mode=api">配置模型与搜索 API →</Link></p>
  </Page>;
}

export function AddAgentProjectPage({ modelReady, hybrid, analysisTarget, hybridCollector, onCreated }: {
  modelReady: boolean; hybrid: boolean; analysisTarget: AnalysisTarget | null; hybridCollector: Client | null; onCreated: () => void;
}) {
  return <Page className="page-narrow setup-page agents-page project-entry-scene">
    <ProjectEntryHeading mode={hybrid ? "hybrid" : "agent"} />
    {hybrid && !hybridCollector
      ? <div className="card card-pad actions"><span>当前安装版缺少混合模式所需的分析组件。</span>
          <Link to="/settings">返回设置</Link></div>
      : <AgentConnection projectOnly hybridCollector={hybrid ? hybridCollector : null} analysisTarget={analysisTarget} onCreated={onCreated}
          apiAlternative={modelReady} />}
    {modelReady && hybrid && !hybridCollector &&
      <div className="project-entry-fallback"><Link className="btn btn-sm" to="/new?mode=api">用 API 建项</Link></div>}
  </Page>;
}

export function AgentConnection({ projectOnly = false, hybridCollector = null, analysisTarget = null, onCreated, apiAlternative }: {
  projectOnly?: boolean; hybridCollector?: Client | null; analysisTarget?: AnalysisTarget | null; onCreated?: () => void;
  apiAlternative?: boolean;
} = {}) {
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const hybrid = !!hybridCollector;
  const collectorName = hybridCollector ? LABEL[hybridCollector] : "";
  const returningToHybrid = !projectOnly && params.get("next") === "hybrid";
  const [pickedClient, setClient] = useState<Client | null>(null);
  const [instances, setInstances] = useState<Instance[] | null>(null);
  const [generated, setGenerated] = useState<Instance | null>(null);
  const [projects, setProjects] = useState<Project[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [copied, setCopied] = useState("");
  const [creating, setCreating] = useState(false);
  const [result, setResult] = useState<Made | null>(null);
  const [projectConnection, setProjectConnection] = useState<Instance | null>(null);
  const [projectGrantPending, setProjectGrantPending] = useState(false);
  const apiLink = apiAlternative ? <Link className="project-entry-secondary" to="/new?mode=api">用 API 建项</Link> : null;
  const nameField = useRef<HTMLInputElement>(null);
  const reduce = useReducedMotion();

  // A failed list load is shown until a later poll succeeds; errors from actions stay until the next action.
  const [loadError, setLoadError] = useState<unknown>(null);
  const reload = async () => {
    try { setInstances(await api.instanceAgentConnections()); setLoadError(null); }
    catch (e) { setLoadError(e); throw e; }
  };
  // After a panel replaces the control that was used, focus moves into the new panel instead of the page.
  const [moveFocus, setMoveFocus] = useState(false);
  useEffect(() => {
    reload().catch(() => undefined);
    if (!projectOnly) api.projects().then(setProjects).catch(setError);
  }, [projectOnly]);

  // A configuration just generated waits for its own first contact; otherwise the newest connection
  // of this client that has reached ProjectWatch counts as connected.
  const connected = (instances ?? []).filter(i => i.last_seen_at && (!hybridCollector || i.client === hybridCollector))
    .sort((a, b) => (b.last_seen_at ?? "").localeCompare(a.last_seen_at ?? ""));
  const readyClients = [...new Set(connected.map(i => i.client))];
  const initialConnection = projectOnly ? connected[0] : undefined;
  useEffect(() => {
    if (initialConnection) setProjectConnection(current => current ?? initialConnection);
  }, [initialConnection]);
  const pinned = projectOnly ? projectConnection ?? initialConnection : undefined;
  const client = returningToHybrid ? "codex" : pinned?.client ?? pickedClient ?? "codex";
  const mine = (instances ?? []).filter(i => i.client === client);
  const latestSeen = pinned ?? connected.find(i => i.client === client);
  const fresh = generated && generated.client === client
    ? (instances ?? []).find(i => i.connection_id === generated.connection_id) ?? generated : null;
  // A saved connection that never reported (set up before this page could tell) is reused, not duplicated.
  const waiting = fresh ? (fresh.last_seen_at ? null : fresh) : latestSeen ? null : mine[mine.length - 1] ?? null;
  const seen = waiting ? undefined : (fresh?.last_seen_at ? fresh : latestSeen);
  // Every tool call from a connected client reports in; an old record only says it connected once.
  const live = !!seen?.last_seen_at && Date.now() - Date.parse(seen.last_seen_at) < 30 * 60 * 1000;
  // Fast while waiting for a first contact (or the first load); a quiet client is only checked now and then.
  useVisiblePoll(reload, !instances || waiting ? 3000 : seen && !live ? 10000 : 30000);
  const state: LinkState = waiting ? "waiting" : seen ? (live ? "live" : "stale") : "idle";
  // Whether ProjectWatch can start this machine's Codex by itself (installed and logged in).
  const [codex, setCodex] = useState<CodexStatus | null>(null);
  const [codexError, setCodexError] = useState(false);
  const codexSeen = client === "codex" && !!seen;
  const checkCodex = (refresh = false) => {
    setCodexError(false);
    api.codexStatus(refresh).then(setCodex).catch(() => { setCodex(null); setCodexError(true); });
  };
  useEffect(() => { if (codexSeen) checkCodex(); }, [codexSeen]);
  const canAuto = codexSeen && !!codex?.available && codex.logged_in;

  const generate = async () => {
    setBusy(true); setError(null); setCopied(""); setCreating(false); setResult(null);
    try {
      const made = await api.instanceAgentConnection(client);
      setGenerated({ ...made, client, last_seen_at: null }); setMoveFocus(true);
      await reload();
    } catch (e) { setError(e); } finally { setBusy(false); }
  };
  const copy = async (text: string, label: string) => {
    try { await navigator.clipboard.writeText(text); setCopied(label); }
    catch { setError(new Error("无法复制，请手动选择文本。")); }
  };
  const startProject = () => { setCreating(true); setResult(null); setProjectGrantPending(false); setTimeout(() => nameField.current?.focus(), 80); };
  const step = state === "idle" ? 0 : result ? 3 : state === "live" ? 2 : 1;
  // Apple-like motion: soft springs that settle without bounce on panels, a little bounce on the check.
  const spring = { type: "spring" as const, stiffness: 340, damping: 32, mass: 0.9 };
  const panel = reduce
    ? { initial: false as const, animate: { opacity: 1 }, exit: { opacity: 1 }, transition: { duration: 0 } }
    : { initial: { opacity: 0, y: 14, filter: "blur(6px)" }, animate: { opacity: 1, y: 0, filter: "blur(0px)", transitionEnd: { filter: "none" } },
        exit: { opacity: 0, y: -8, filter: "blur(4px)" }, transition: spring };
  const pick = (c: Client) => { setClient(c); setCopied(""); setCreating(false); setResult(null); setMoveFocus(false); };
  const projectForm = seen && (result ? <ProjectReady client={client} result={result} copied={copied} copy={copy} onAnother={startProject} />
    : <NewAgentProject key={projectOnly ? seen.connection_id : client} client={client} connectionId={seen.connection_id} nameField={nameField}
        quick={projectOnly} hybrid={hybrid} analysisTarget={analysisTarget} canAuto={canAuto} codex={codexSeen ? codex : null} onError={setError}
        secondary={apiLink} checkingAuto={codexSeen && !codex && !codexError}
        onGrantPending={projectOnly ? setProjectGrantPending : undefined} onDone={value => {
          if (projectOnly) {
            onCreated?.();
            navigate(`/projects/${value.project.id}`, {
              state: value.auto ? undefined : {
                agentStart: { id: value.project.id, client, prompt: value.startFailed ? undefined : value.connection.prompt,
                  startFailed: !!value.startFailed },
              },
            });
          } else {
            setResult(value); setCreating(false); setMoveFocus(true);
            api.projects().then(setProjects).catch(setError);
          }
        }} />);

  if (projectOnly) return <>
    {!instances && !loadError && <p role="status">正在读取 Agent 连接…</p>}
    {instances && !seen && <div className="card card-pad actions">
      <span>{hybrid ? `本版混合模式由本机 ${collectorName} 自动采集。` : "连接 Agent 后即可建立项目。"}</span>
      <Link className="btn btn-primary" to={hybrid ? "/agents?next=hybrid" : "/agents"}>{hybrid ? `连接 ${collectorName}` : "连接 Agent"}</Link>
      {hybrid && <Link className="btn btn-sm" to="/new?mode=agent">用其他已连接的 Agent 建项</Link>}
      {apiLink}
    </div>}
    {seen && <motion.section className="project-entry-quick-shell" aria-label="使用 Agent 建立项目"
      initial={reduce ? false : { opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: reduce ? 0 : .22 }}>
      {readyClients.length > 1 && !result && <label className="project-entry-tool">运行工具<select value={client} disabled={projectGrantPending} onChange={e => {
        const chosen = connected.find(i => i.client === e.target.value);
        if (chosen) { setProjectConnection(chosen); setError(null); }
      }}>
        {readyClients.map(c => <option key={c} value={c}>{LABEL[c]}</option>)}
      </select></label>}
      {hybrid && !result && (!analysisTarget || !canAuto) ? <>
        {!analysisTarget && <p>请先在设置配置分析模型。<Link to="/settings#settings-model">配置模型</Link></p>}
        {codex && !canAuto && <p>{codex.available ? "请先登录本机 Codex CLI。" : "ProjectWatch 暂时无法启动本机 Codex CLI。"}{" "}
          <button className="btn btn-sm" onClick={() => checkCodex(true)}>重新检查</button></p>}
        {((codex && !canAuto) || codexError) && <Link className="btn btn-sm" to="/new?mode=agent">用已连接的 Agent 建项</Link>}
        {!codex && !codexError && <p role="status">正在检查本机 Codex…</p>}
        {codexError && <p>暂时无法检查本机 Codex。 <button className="btn btn-sm" onClick={() => checkCodex(true)}>重新检查</button></p>}
        {apiLink}
      </> : projectForm}
    </motion.section>}
    <ErrorNote error={error ?? loadError} />
  </>;

  return <>
    {/* Nothing until the saved connections are known, so a connected client never flashes as unconnected. */}
    {instances && <MotionConfig reducedMotion="user">
      <section className="card agent-stage" aria-labelledby="agent-connect">
        <h2 id="agent-connect" className="sr-only">连接工具</h2>
        {!returningToHybrid && <div className="agent-seg" role="radiogroup" aria-label="客户端">
          {(Object.keys(LABEL) as Client[]).map(c => <label key={c} className={client === c ? "on" : ""}>
            <input type="radio" name="agent-client" checked={client === c} disabled={busy} onChange={() => pick(c)} />
            {client === c && <motion.span layoutId="agent-seg-thumb" className="thumb" transition={spring} />}
            <span className="seg-label">{LABEL[c]}</span>
          </label>)}
        </div>}

        <Pairing client={client} state={state} reduce={!!reduce} />
        <div className="agent-headline">
          <AnimatePresence mode="wait" initial={false}>
            <motion.div key={client + state} {...panel}>
              <strong>{TITLE[state](LABEL[client])}</strong>
              <span>{state === "idle" ? HINT[client] : state === "waiting" ? "完成下面两步，这里会自动确认"
                : state === "live" ? `最近确认 ${sinceSeen(seen?.last_seen_at ?? null)}` : `上次连接 ${relTime(seen?.last_seen_at)}`}</span>
            </motion.div>
          </AnimatePresence>
        </div>

        <AnimatePresence mode="wait" initial={false}>
          <motion.div key={client + state} className="agent-panel" {...panel} onAnimationComplete={() => setMoveFocus(false)}>
            {seen ? <Connected seen={seen} live={live} onNew={startProject} hasProjects={projects.length > 0}
                onReconnect={generate} busy={busy} copy={copy} copied={copied} focus={moveFocus} returnHybrid={returningToHybrid} />
              : waiting ? <>
                <ol className="agent-group">
                  <li><span className="n" aria-hidden="true">1</span>
                    <span className="t"><b>放入配置</b><small>写入 {waiting.destination}，保存后重新载入 MCP</small></span>
                    <CopyButton autoFocus={moveFocus} done={copied === "配置"} onClick={() => copy(waiting.configuration, "配置")}>复制配置</CopyButton></li>
                  <li><span className="n" aria-hidden="true">2</span>
                    <span className="t"><b>发送连接检查</b><small>在 {LABEL[client]} 里发送</small></span>
                    <CopyButton done={copied === "检查"} onClick={() => copy(waiting.prompt, "检查")}>复制检查指令</CopyButton></li>
                </ol>
                <details className="agent-more"><summary>查看配置</summary><pre className="agent-config">{waiting.configuration}</pre></details>
                <p className="agent-note">ProjectWatch 需保持打开。配置含授权信息，请勿分享配置或数据目录。</p>
                {generated && latestSeen && <button className="btn btn-ghost btn-sm" onClick={() => { setGenerated(null); setMoveFocus(true); }}>取消，继续用原连接</button>}
              </>
              : <button className="btn btn-primary agent-cta" disabled={busy} onClick={generate}>{busy ? "正在准备…" : `生成 ${LABEL[client]} 连接配置`}</button>}
          </motion.div>
        </AnimatePresence>
        <PageDots step={step} />
      </section>
    </MotionConfig>}

    <AnimatePresence initial={false}>
      {seen && (creating || result) && <motion.section key="project" className="card card-pad setup-service agent-project" aria-labelledby="agent-project"
        {...panel}>
        <h2 id="agent-project">新建项目</h2>
        {projectForm}
      </motion.section>}
    </AnimatePresence>

    {!returningToHybrid && seen && projects.length > 0 && <ExistingProjects key={client + seen.connection_id} client={client} connectionId={seen.connection_id} projects={projects} canAuto={canAuto}
      initial={params.get("project") ?? ""} copy={copy} copied={copied} onError={setError} />}

    <p className="sr-only" role="status" aria-live="polite">{seen && live ? `${LABEL[client]} 已连接` : waiting ? `等待 ${LABEL[client]} 连接` : ""}</p>
    <ErrorNote error={error ?? loadError} />
  </>;
}

const STEPS = ["选择工具", "放入配置并检查", "新建项目"];
/** iOS-style page dots: the current step stretches into a pill. */
function PageDots({ step }: { step: number }) {
  const current = Math.min(step, 2);
  return <div className="agent-dots">
    <span className="sr-only">第 {current + 1} 步，共 3 步：{STEPS[current]}</span>
    {STEPS.map((label, i) => <motion.span key={label} aria-hidden="true" className={i <= current ? "on" : ""}
      animate={{ width: i === current ? 22 : 7 }} transition={{ type: "spring", stiffness: 420, damping: 34 }} />)}
  </div>;
}

const TITLE: Record<LinkState, (c: string) => string> = {
  idle: c => `连接 ${c}`,
  waiting: c => `正在等待 ${c}`,
  stale: c => `${c} 有一段时间没连接`,
  live: c => `${c} 已连接`,
};

/** The client's icon in the middle: rings ripple out while waiting, a check springs on when connected.
 *  Decorative; the headline and the live region carry the state. */
function Pairing({ client, state, reduce }: { client: Client; state: LinkState; reduce: boolean }) {
  return <div className={`agent-pairing is-${state}`} aria-hidden="true">
    {state === "waiting" && !reduce && [0, 1, 2].map(i => <span key={i} className="ring" style={{ animationDelay: `${i * 0.9}s` }} />)}
    {state === "live" && !reduce && <motion.span key="glow" className="glow" initial={{ scale: 0.9, opacity: 0.55 }}
      animate={{ scale: 2.2, opacity: 0 }} transition={{ duration: 1.2, ease: [0.16, 1, 0.3, 1] }} />}
    <div className={`icon icon-${client}`}>
      <AnimatePresence initial={false}>
        <motion.svg key={client} viewBox="0 0 48 48" initial={{ opacity: 0, scale: 0.6, filter: "blur(6px)" }}
          animate={{ opacity: 1, scale: 1, filter: "blur(0px)", transitionEnd: { filter: "none" } }} exit={{ opacity: 0, scale: 0.6, filter: "blur(6px)" }}
          transition={{ type: "spring", stiffness: 380, damping: 30 }}>
          {client === "codex"
            ? <><path d="M13 17 l8 7 l-8 7" /><path d="M25 32 h10" /></>
            : <><path d="M11 15 h26 a3 3 0 0 1 3 3 v12 a3 3 0 0 1 -3 3 h-15 l-7 6 v-6 h-4 a3 3 0 0 1 -3 -3 v-12 a3 3 0 0 1 3 -3 z" />
              <circle cx="18" cy="24" r="1.6" className="fill" /><circle cx="24" cy="24" r="1.6" className="fill" /><circle cx="30" cy="24" r="1.6" className="fill" /></>}
        </motion.svg>
      </AnimatePresence>
    </div>
    <AnimatePresence>
      {state === "live" && <motion.span key="badge" className="badge" initial={{ scale: 0, opacity: 0 }}
        animate={{ scale: 1, opacity: 1 }} exit={{ scale: 0, opacity: 0 }}
        transition={{ type: "spring", stiffness: 520, damping: 18, delay: reduce ? 0 : 0.15 }}>
        <svg viewBox="0 0 24 24"><motion.path d="M6.5 12.5 l3.8 3.8 l7.5 -8.3" initial={{ pathLength: reduce ? 1 : 0 }}
          animate={{ pathLength: 1 }} transition={{ duration: 0.35, delay: reduce ? 0 : 0.3, ease: "easeOut" }} /></svg>
      </motion.span>}
    </AnimatePresence>
  </div>;
}

function CopyButton({ done, onClick, children, primary, autoFocus }: {
  done: boolean; onClick: () => void; children: React.ReactNode; primary?: boolean; autoFocus?: boolean;
}) {
  return <button autoFocus={autoFocus} className={`btn ${primary ? "btn-primary" : "btn-sm"} agent-copy${done ? " is-done" : ""}`} onClick={onClick}>
    {done && <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3.5 8.5 l3 3 l6 -7" /></svg>}
    {done ? "已复制" : children}</button>;
}

const sinceSeen = (iso: string | null) => iso && Date.now() - Date.parse(iso) < 60_000 ? "刚刚" : relTime(iso);

function Connected({ seen, live, onNew, hasProjects, onReconnect, busy, copy, copied, focus, returnHybrid }: {
  seen: Instance; live: boolean; onNew: () => void; hasProjects: boolean; onReconnect: () => void; busy: boolean;
  copy: (text: string, label: string) => void; copied: string; focus: boolean; returnHybrid: boolean;
}) {
  const create = hasProjects ? "新建项目" : "新建第一个项目";
  if (!live) return <div className="agent-actions">
    <CopyButton primary autoFocus={focus} done={copied === "复查"} onClick={() => copy(seen.prompt, "复查")}>复制检查指令</CopyButton>
    {returnHybrid ? <Link className="btn" to="/new?mode=hybrid">继续建立混合项目</Link>
      : <button className="btn" onClick={onNew}>{create}</button>}
    <button className="btn btn-ghost btn-sm" disabled={busy} onClick={onReconnect}>重新生成配置</button>
  </div>;
  return <div className="agent-actions">
    {returnHybrid ? <Link className="btn btn-primary agent-cta" to="/new?mode=hybrid">继续建立混合项目</Link>
      : <button className="btn btn-primary agent-cta" autoFocus={focus} onClick={onNew}>{create}</button>}
    <button className="btn btn-ghost btn-sm" disabled={busy} onClick={onReconnect}>重新生成配置</button>
  </div>;
}

function NewAgentProject({ client, connectionId, nameField, quick, hybrid, analysisTarget, canAuto, codex, onDone, onError, onGrantPending, secondary, checkingAuto }: {
  client: Client; connectionId: string; nameField: React.RefObject<HTMLInputElement>; canAuto: boolean;
  codex: CodexStatus | null; onDone: (value: Made) => void; onError: (e: unknown) => void;
  quick: boolean; hybrid: boolean; analysisTarget: AnalysisTarget | null;
  onGrantPending?: (locked: boolean) => void;
  secondary?: React.ReactNode;
  checkingAuto: boolean;
}) {
  const [auto, setAuto] = useState(true);
  const [name, setName] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [matches, setMatches] = useState<ResolveResult | null>(null);
  const [review, setReview] = useState(false);
  const [selected, setSelected] = useState<MatchSelection>(null);
  const [internal, setInternal] = useState(false);
  const [consent, setConsent] = useState(false);
  const [refreshedTarget, setRefreshedTarget] = useState<AnalysisTarget | null | undefined>(undefined);
  const target = refreshedTarget === undefined ? analysisTarget : refreshedTarget;
  const [authorizedTarget, setAuthorizedTarget] = useState<string | null>(null);
  const modelConsent = !!target && authorizedTarget === target.binding;
  const [busy, setBusy] = useState(false);
  const submitting = useRef(false);
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  // Kept when authorization fails, so a retry authorizes it instead of creating a second project.
  const [made, setMade] = useState<Project | null>(null);
  const [grant, setGrant] = useState<Connection | null>(null);
  const changeName = (value: string) => {
    setName(value);
    setMatches(null);
    onError(null);
  };
  const create = async () => {
    const binding = quick ? target?.binding : authorizedTarget ?? undefined;
    if (submitting.current || (hybrid && !binding)) return;
    const input = name.trim();
    if (quick && hybrid && !made) {
      const issue = entityIssue({ legal_name: input });
      if (issue) { onError(issue); return; }
      if (review && selected === null) return;
    }
    submitting.current = true;
    setBusy(true); onError(null); onGrantPending?.(true);
    let project = made;
    try {
      if (!project) {
        if (quick && hybrid && !review) {
          const result = matches ?? await api.resolve(input);
          if (!mounted.current) return;
          setMatches(result);
          setReview(true);
          return;
        }
        const candidate = typeof selected === "number" ? companyChoices(matches)[selected] : undefined;
        const drafts = new Set<string>();
        for (const file of files) {
          drafts.add((await api.draft(file)).draft_id);
          if (quick && !mounted.current) return;
        }
        project = await api.createAgentProject(projectEntryEntity(input, candidate, true), [...drafts], quick);
        if (quick && !mounted.current) return;
        setMade(project);
      }
      const connection = grant ?? await api.agentConnection(project.id, client, !quick && internal && files.length > 0, connectionId);
      if (quick && !mounted.current) return;
      let started = false;
      let startFailed = false;
      if (hybrid) {
        setGrant(connection);
        // Configure separately from starting a run so saving or retrying cannot enqueue it twice.
        try {
          await api.setAgentAuto(project.id, { enabled: true, connection_id: connectionId, analyze_with_model: true,
            expected_analysis_binding: binding });
        } catch (e) {
          const latest = await api.settings().catch(() => null);
          if (latest && (!quick || mounted.current)) setRefreshedTarget(latest.hybrid_model_target ?? null);
          throw e;
        }
        if (quick && mounted.current) {
          try { await api.runAgent(project.id); started = true; }
          catch { started = !!(await api.agentAuto(project.id).catch(() => null))?.active; startFailed = !started; }
        }
      } else if (canAuto && auto) {
        try { await api.setAgentAuto(project.id, { enabled: true, connection_id: connectionId, run_now: true }); started = true; }
        catch (e) {
          if (quick) { started = !!(await api.agentAuto(project.id).catch(() => null))?.active; startFailed = !started; }
          else onError(e);
        }
      }
      if (!quick || mounted.current) onDone({ project, connection, auto: started, hybrid, startFailed });
    } catch (e) {
      if (!quick || mounted.current) onError(e);
    } finally {
      submitting.current = false;
      if (!quick || mounted.current) {
        setBusy(false);
        if (!project) onGrantPending?.(false);
      }
    }
  };
  if (quick && review && matches && !made) return <ProjectEntryMatches result={matches} name={name} selected={selected}
    onSelect={setSelected} onBack={() => { setReview(false); setSelected(null); onError(null); }}
    onConfirm={create} busy={busy} />;
  if (quick) return <>
    <ProjectEntryForm name={name} files={files} onName={changeName} onFiles={setFiles} onCreate={create} busy={busy} locked={!!made}
      unavailable={checkingAuto || (hybrid && !target)}
      action={made ? "继续设置" : canAuto ? "开始监控" : "创建项目"} secondary={secondary}
      busyLabel={hybrid && !made ? "正在核对公司…" : undefined}
      notice={made && hybrid
        ? target ? `继续将使用 ${target.name}（${target.host}）分析。`
          : <>分析服务暂不可用。<Link to={`/projects/${made.id}`}>查看项目</Link></>
        : undefined} />
  </>;
  return <>
    {made && <p className="muted small">{made.name} 已建立。{grant ? "可以继续启用混合模式。" : "可以继续完成授权。"}</p>}
    <div className="project-entry-fields">
      <label><span>公司名称</span><input autoFocus ref={nameField} value={name} disabled={busy || !!made} onChange={e => setName(e.target.value)}
        placeholder="输入公司全称或常用名称" /></label>
      <label><span>内部材料<small>可选</small></span>
        <span className="project-entry-upload">
          <input type="file" aria-label="内部材料" multiple disabled={busy || !!made} accept=".pdf,.docx,.pptx,.xlsx,.txt"
            onChange={e => { setFiles(Array.from(e.target.files ?? [])); setInternal(false); }} />
          <strong aria-hidden="true">选择文件</strong>
          <span className="project-entry-file" aria-live="polite" title={files.length === 1 ? files[0].name : undefined}>
            {files.length > 1 ? `已选 ${files.length} 份材料` : files[0]?.name ?? "PDF、Word、PPT、Excel 或 TXT"}
          </span>
        </span>
      </label>
    </div>
    <fieldset className="project-entry-consents">
      <legend>运行授权</legend>
      <label className="setup-consent"><input type="checkbox" checked={consent} disabled={busy}
        onChange={e => setConsent(e.target.checked)} /><span><strong>授权给 {LABEL[client]}</strong><small>{hybrid
          ? `允许读取本项目、写回结果并调整监控范围。每 7 天自动更新，使用 ${LABEL[client]} 额度，授权随之续期，可撤销。`
          : "允许读取本项目、写回结果并调整监控范围。授权 30 天，可撤销。"}</small></span></label>
      {hybrid && target && <label className="setup-consent"><input type="checkbox" checked={modelConsent} disabled={busy}
        onChange={e => setAuthorizedTarget(e.target.checked ? target.binding : null)} /><span><strong>使用 {target.name} 分析</strong>
          <small>将采集到的公开资料发往 {target.host}，使用该模型的 API 额度。</small></span></label>}
      {hybrid && !target && made && <p className="small">分析模型暂不可用。<Link to={`/projects/${made.id}`}>查看已建立的项目</Link></p>}
      {files.length > 0 && <label className="setup-consent"><input type="checkbox" checked={internal} disabled={busy || !!grant}
        onChange={e => setInternal(e.target.checked)} /><span><strong>允许读取已选内部材料</strong>
          <small>{LABEL[client]} 可能会将这些材料发送给其模型服务。</small></span></label>}
      {!hybrid && canAuto && <label className="setup-consent"><input type="checkbox" checked={auto} disabled={busy}
        onChange={e => setAuto(e.target.checked)} /><span><strong>建好后自动开始研究</strong>
          <small>之后每 7 天更新，使用 Codex 额度，授权随之续期，可在项目页关闭。</small></span></label>}
    </fieldset>
    {client === "codex" && codex && !canAuto && <p className="muted small">{codex.available
      ? "本机 Codex 未登录（在终端运行 codex login），建好后需要把研究指令发给 Codex。"
      : "未检测到本机 Codex CLI，建好后需要把研究指令发给 Codex。"}</p>}
    <div className="project-entry-submit">
      <button className="btn btn-primary" onClick={create} disabled={busy || !name.trim() || !consent || (hybrid && !modelConsent)}>
        {busy ? "正在建立…" : grant ? "完成混合设置" : made ? "补授权" : hybrid ? "建立混合项目" : "建立项目并授权"}</button>
    </div>
  </>;
}

function ProjectReady({ client, result, copied, copy, onAnother }: {
  client: Client; result: Made; copied: string;
  copy: (text: string, label: string) => void; onAnother: () => void;
}) {
  if (result.auto || result.hybrid) return <div className="agent-ready">
    <p><strong>{result.project.name}</strong>{result.hybrid
      ? " 已启用混合模式。可在项目页点「现在更新」，也可等待 7 天后的首次自动更新。"
      : " 已建好，Codex 已开始研究。通常几分钟，结果会写入项目页。"}</p>
    <div className="actions">
      <Link className="btn btn-primary" autoFocus to={`/projects/${result.project.id}`}>查看项目</Link>
      <button className="btn btn-ghost" onClick={onAnother}>再建一个</button>
    </div>
    {result.auto && <details><summary>手动研究指令</summary><pre className="agent-config">{result.connection.prompt}</pre>
      <CopyButton done={copied === "研究"} onClick={() => copy(result.connection.prompt, "研究")}>复制研究指令</CopyButton></details>}
  </div>;
  return <div className="agent-ready">
    <p><strong>{result.project.name}</strong> 已建好并授权给 {LABEL[client]}。把研究指令发给它即可开始。</p>
    <div className="actions">
      <CopyButton primary autoFocus done={copied === "研究"} onClick={() => copy(result.connection.prompt, "研究")}>复制研究指令</CopyButton>
      <Link className="btn" to={`/projects/${result.project.id}`}>查看项目</Link>
      <button className="btn btn-ghost" onClick={onAnother}>再建一个</button>
    </div>
    <details><summary>研究指令</summary><pre className="agent-config">{result.connection.prompt}</pre></details>
  </div>;
}

function ExistingProjects({ client, connectionId, projects, initial, copy, copied, onError, canAuto }: {
  client: Client; connectionId: string; projects: Project[]; initial: string; canAuto: boolean;
  copy: (text: string, label: string) => void; copied: string; onError: (e: unknown) => void;
}) {
  const [projectId, setProjectId] = useState(projects.some(p => p.id === initial) ? initial : "");
  const [internal, setInternal] = useState(false);
  const [consent, setConsent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [connection, setConnection] = useState<Connection | null>(null);
  const [autoOn, setAutoOn] = useState(false);
  const agentProject = canAuto && projects.find(p => p.id === projectId)?.execution_mode === "agent";
  const [grants, setGrants] = useState<Awaited<ReturnType<typeof api.agentGrants>>>([]);
  useEffect(() => {
    setConnection(null); setConsent(false); setInternal(false); setGrants([]); setAutoOn(false);
    let live = true;
    if (projectId) api.agentGrants(projectId).then(v => { if (live) setGrants(v); }).catch(e => { if (live) onError(e); });
    return () => { live = false; };
  }, [projectId, onError]);
  const authorize = async () => {
    setBusy(true); onError(null);
    try { setConnection(await api.agentConnection(projectId, client, internal, connectionId)); setGrants(await api.agentGrants(projectId)); }
    catch (e) { onError(e); } finally { setBusy(false); }
  };
  return <details className="provider-editor" open={!!initial || undefined}>
    <summary>授权已有项目 <span className="muted small">仅开放你选中的项目</span></summary>
    <section className="card card-pad setup-service">
      <label>项目<select disabled={busy} value={projectId} onChange={e => setProjectId(e.target.value)}>
        <option value="">选择项目</option>{projects.map(p => <option value={p.id} key={p.id}>{p.name}</option>)}</select></label>
      {projectId && <>
        <label className="setup-consent"><input type="checkbox" checked={internal} disabled={busy} onChange={e => { setInternal(e.target.checked); setConnection(null); }} />
          允许读取本项目内部材料（可能发送至 {LABEL[client]} 的模型服务）</label>
        <label className="setup-consent"><input type="checkbox" checked={consent} disabled={busy} onChange={e => setConsent(e.target.checked)} />
          允许 {LABEL[client]} 读取本项目、写回结果并调整监控范围，30 天，可撤销</label>
        <button className="btn btn-primary" disabled={busy || !consent || !!connection} onClick={authorize}>{busy ? "正在授权…" : "授权给已连接的工具"}</button>
      </>}
      {connection && <div className="agent-ready">{autoOn
        ? <p>已授权，Codex 已开始研究，之后每 7 天更新一次。</p>
        : <><p>已授权。{agentProject ? "可让 ProjectWatch 启动 Codex，也可以自己发研究指令。" : `把研究指令发给 ${LABEL[client]}。`}</p>
          <div className="actions">
            {agentProject && <button className="btn btn-primary" disabled={busy} onClick={async () => {
              setBusy(true); onError(null);
              try { await api.setAgentAuto(projectId, { enabled: true, connection_id: connectionId, run_now: true }); setAutoOn(true); }
              catch (e) { onError(e); } finally { setBusy(false); }
            }}>让 Codex 自动研究</button>}
            <CopyButton done={copied === "已有"} onClick={() => copy(connection.prompt, "已有")}>复制研究指令</CopyButton>
          </div></>}</div>}
      {grants.some(g => !g.revoked_at) && <div className="agent-grants">{grants.filter(g => !g.revoked_at).map(g => <div className="actions" key={g.id}>
        <span>{g.label} · {g.allow_internal ? "含内部材料" : "公开信息"} · {new Date(g.expires_at * 1000).toLocaleDateString()} 到期</span>
        <button className="btn btn-sm" disabled={busy} aria-label={`撤销 ${g.label} 的授权`} onClick={async () => {
          setBusy(true);
          try { await api.revokeAgent(projectId, g.id); setGrants(await api.agentGrants(projectId)); if (connection?.grant_id === g.id) setConnection(null); }
          catch (e) { onError(e); } finally { setBusy(false); }
        }}>撤销</button></div>)}</div>}
    </section>
  </details>;
}
