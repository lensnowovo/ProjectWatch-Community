import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api, FOUNDATION_LABELS, type AgentAuto, type AgentRun } from "./api";
import { useVisiblePoll } from "./Operational";
import { ErrorNote, relTime } from "./ui";
import "./codexAuto.css";

const OUTCOME: Record<AgentRun["status"], string> = {
  queued: "排队中", running: "正在研究", done: "已停止", failed: "未完成", unknown: "中途停止", cancelled: "已取消",
};
function analyzing(run?: AgentRun | null) {
  return run?.analysis?.status === "queued" || run?.analysis?.status === "running";
}

function outcome(run: AgentRun) {
  if (analyzing(run)) return "采集完成 · 正在分析";
  if (run.status === "done" && run.foundation?.remaining.length) return "已保存结果 · 基础资料待补";
  if (run.analysis?.outcome === "complete") return "更新完成";
  if (run.analysis) return "已保存结果 · 分析未完成";
  if (run.status !== "done") return run.delivery?.state === "partial"
    ? `${OUTCOME[run.status]} · 已保存部分结果` : OUTCOME[run.status];
  if (run.delivery?.state === "complete") return "已完成";
  if (run.delivery?.state === "partial") return "已保存部分结果";
  return "产出未确认";
}

function RunDetails({ run }: { run: AgentRun }) {
  const { analysis, delivery, foundation, trace } = run;
  const notes = [...new Set(delivery?.research_notes?.length ? delivery.research_notes : [run.summary].filter(Boolean))];
  return <details><summary>运行详情</summary>
    {delivery && delivery.state !== "unverified" && <p>
      {delivery.news} 条动态 · {delivery.brief ? "有整体研判" : "无整体研判"} · {delivery.pages.length} 页摘要 · {delivery.judgments.length} 项分项 · {delivery.relations} 个产业链对象
    </p>}
    {analysis && <p>分析已更新 {analysis.pages.length} 页摘要 · {analysis.judgments.length} 项分项</p>}
    {!!foundation?.remaining.length && <p>本轮资料缺口 {foundation.remaining.map(
      direction => FOUNDATION_LABELS[direction]).filter(Boolean).join("、")}</p>}
    {foundation?.supplement === "failed" && <p>定向补查未完成</p>}
    {trace && <p>{trace.web_searches} 次搜索 · {trace.rejected_writes} 次写回未保存</p>}
    {run.input_tokens != null && <p>
      输入 {run.input_tokens.toLocaleString()} token
      {trace?.cached_input_tokens != null && <>（缓存 {trace.cached_input_tokens.toLocaleString()}）</>}
      {run.output_tokens != null && <> · 输出 {run.output_tokens.toLocaleString()} token</>}
    </p>}
    {notes.map(note => <p key={note}>{note}</p>)}
  </details>;
}

export type CodexAutoState = { auto: AgentAuto | null; setAuto: (next: AgentAuto) => void };

/** Auto research by the local Codex for one Agent project. One instance per page; polls while a run is active. */
export function useCodexAuto(projectId: string, enabled: boolean, onFinished?: () => void): CodexAutoState {
  const [auto, setState] = useState<AgentAuto | null>(null);
  const active = useRef(false);
  // The caller's reload may be a new function each render; keep the latest without refetching.
  const finished = useRef(onFinished);
  finished.current = onFinished;
  const setAuto = useCallback((next: AgentAuto) => {
    const running = !!next.active || analyzing(next.last);
    if (active.current && !running) finished.current?.();
    active.current = running;
    setState(next);
  }, []);
  const load = useCallback(async () => { setAuto(await api.agentAuto(projectId)); }, [projectId, setAuto]);
  useEffect(() => { if (enabled) load().catch(() => undefined); }, [enabled, load]);
  const running = !!auto?.active || analyzing(auto?.last);
  useVisiblePoll(load, running ? 5000 : 60000, enabled && (!!auto?.enabled || running));
  return { auto, setAuto };
}

/** Header action for an Agent project: start Codex now, or go connect it. */
export function CodexUpdateButton({ projectId, codex }: { projectId: string; codex: CodexAutoState }) {
  const { auto, setAuto } = codex;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  if (!auto?.enabled) return <Link className="btn" to={`/agents?project=${projectId}`}>用 Agent 更新</Link>;
  const run = async () => {
    setBusy(true); setError(null);
    try { setAuto(await api.runAgent(projectId)); } catch (e) { setError(e); } finally { setBusy(false); }
  };
  return <>
    <button className="btn" onClick={run} disabled={busy || !!auto.active || analyzing(auto.last)}>
      {auto.active ? "正在采集…" : analyzing(auto.last) ? "正在分析…" : "现在更新"}</button>
    {error != null && <ErrorNote error={error} />}
  </>;
}

/** One line under the header: what Codex did last, when it runs next, and the switch. */
export function CodexAutoStatus({ projectId, codex }: { projectId: string; codex: CodexAutoState }) {
  const { auto, setAuto } = codex;
  const [error, setError] = useState<unknown>(null);
  if (!auto || (!auto.enabled && !auto.active && !auto.last)) return null;
  const last = auto.last;
  const toggle = async () => {
    try { setAuto(await api.setAgentAuto(projectId, { enabled: !auto.enabled, cadence_days: auto.cadence_days })); }
    catch (e) { setError(e); }
  };
  const saveModelAnalysis = async (enabled: boolean) => {
    const target = auto.analysis_target;
    if (enabled && (!target || !window.confirm(
      `允许将本项目采集到的公开资料发送至 ${target.host}，使用 ${target.name} 生成摘要和判断？分析会消耗该模型的 API 额度。`
    ))) return;
    setError(null);
    try { setAuto(await api.setAgentAuto(projectId, { enabled: auto.enabled, cadence_days: auto.cadence_days,
      analyze_with_model: enabled, expected_analysis_binding: enabled ? target?.binding : undefined })); }
    catch (e) { setError(e); api.agentAuto(projectId).then(setAuto).catch(() => undefined); }
  };
  const stop = async () => {
    if (!auto.active) return;
    try { setAuto(await api.cancelAgentRun(projectId, auto.active.id)); } catch (e) { setError(e); }
  };
  return <div className="codex-auto muted small">
    {auto.active ? <span className="codex-live">
      <span className="scope-running" aria-hidden="true" />
      {auto.active.status === "queued" ? "采集排队中" : auto.active.foundation?.supplement === "running"
        ? "正在补查资料" : `正在采集 · 开始于 ${relTime(auto.active.started_at)}`}
      <button className="btn btn-ghost btn-sm" onClick={stop}>停止</button>
    </span> : last && <span>
      上次{outcome(last)} · {relTime(last.finished_at ?? last.created_at)}
      {last.status !== "done" && last.error && <> · {last.error}</>}
    </span>}
    {auto.enabled && !auto.active && auto.next_at && <span> · 下次 {new Date(auto.next_at).toLocaleDateString("zh-CN")}</span>}
    {!auto.enabled && <span> · 自动研究已关闭</span>}
    {auto.connection_id && <button className="btn btn-ghost btn-sm" onClick={toggle}>
      {auto.enabled ? "关闭自动研究" : "开启自动研究"}</button>}
    {auto.connection_id && auto.hybrid_available && <>
      {auto.analyze_with_model
        ? <button className="btn btn-ghost btn-sm" onClick={() => saveModelAnalysis(false)}>关闭模型分析</button>
        : auto.analysis_target && <button className="btn btn-ghost btn-sm" onClick={() => saveModelAnalysis(true)}>开启模型分析</button>}
      {auto.analysis_needs_authorization && auto.analysis_target &&
        <button className="btn btn-ghost btn-sm" onClick={() => saveModelAnalysis(true)}>重新授权分析模型</button>}
    </>}
    {last && !auto.active && <RunDetails run={last} />}
    <ErrorNote error={error} />
  </div>;
}
