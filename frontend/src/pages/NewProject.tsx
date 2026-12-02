import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api, ApiError, type ResolveResult, type SettingsView } from "../api";
import { entityIssue } from "../entityValidation";
import { Page } from "../motion";
import { ErrorNote } from "../ui";
import ProjectEntryForm from "./ProjectEntryForm";
import ProjectEntryHeading from "./ProjectEntryHeading";

const nameKey = (name: string) => name.trim().replace(/\s+/g, " ").toLowerCase();

function exactCandidate(result: ResolveResult, input: string) {
  if (result.method === "manual" || result.candidates.length !== 1 || result.notes.trim()) return;
  const candidate = result.candidates[0];
  if (nameKey(candidate.legal_name) === nameKey(input) &&
      (candidate.registry || candidate.corroborated)) return candidate;
}

function availableChoices(result: ResolveResult | null) {
  return result && result.method !== "manual" ? result.candidates : [];
}

export default function NewProjectPage({ settings, onCreated }: { settings: SettingsView | null; onCreated: () => void }) {
  const navigate = useNavigate();
  const [name, setName] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [review, setReview] = useState(false);
  const [picked, setPicked] = useState<number | null>(null);
  const [manual, setManual] = useState(false);
  const [resolved, setResolved] = useState<ResolveResult | null>(null);
  const lock = useRef(false);
  const mounted = useRef(false);
  const drafts = useRef<string[]>();
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const changeName = (value: string) => {
    setName(value);
    setResolved(null);
    setError(null);
  };
  const changeFiles = (value: File[]) => {
    setFiles(value);
    drafts.current = undefined;
    setError(null);
  };
  const back = () => {
    setReview(false);
    setPicked(null);
    setManual(false);
    setError(null);
  };
  const create = async () => {
    if (lock.current || !settings) return;
    const input = name.trim();
    const issue = entityIssue({ legal_name: input });
    if (issue) { setError(issue); return; }
    lock.current = true;
    setBusy(true);
    setError(null);
    try {
      const result = resolved ?? await api.resolve(input);
      if (!mounted.current) return;
      setResolved(result);
      const choices = availableChoices(result);
      const candidate = review
        ? picked === null ? undefined : choices[picked]
        : exactCandidate(result, input);
      const needsChoice = choices.length > 1 || choices.some(choice => nameKey(choice.legal_name) !== nameKey(input))
        || (choices.length > 0 && !!result.identity_notes?.trim());
      if (!review && !candidate && needsChoice) {
        setReview(true);
        return;
      }
      if (!drafts.current) {
        const ids = new Set<string>();
        for (const file of files) {
          ids.add((await api.draft(file)).draft_id);
          if (!mounted.current) return;
        }
        drafts.current = [...ids];
      }
      let attachmentBinding = "";
      if (files.length) {
        const { model, attachment_analysis_binding } = await api.settings();
        if (!mounted.current) return;
        if (model.ready && attachment_analysis_binding) {
          const host = new URL(model.base_url).host;
          if (!window.confirm(`允许将附件中提取的内容发送给 ${host}，由 ${model.model} 分析？`)) return;
          attachmentBinding = attachment_analysis_binding;
        }
      }
      const entity = candidate ? {
        legal_name: candidate.legal_name.trim(),
        credit_code: candidate.registry ? candidate.credit_code.trim().slice(0, 40) : "",
        location: review ? candidate.location.trim().slice(0, 100) : "",
        entity_source: candidate.registry ? "registry" : "ai_search",
      } : { legal_name: input, entity_source: "manual" };
      const project = await api.createNewApiProject(entity, drafts.current, attachmentBinding);
      onCreated();
      if (mounted.current) navigate(`/projects/${project.id}`);
    } catch (e) {
      if (e instanceof ApiError && e.message === "上传的文件已过期，请重新上传") drafts.current = undefined;
      if (mounted.current) setError(e);
    } finally {
      lock.current = false;
      if (mounted.current) setBusy(false);
    }
  };
  const choices = availableChoices(resolved);

  return <Page className="page-narrow project-entry-scene">
    <ProjectEntryHeading mode="api" />
    {!review ? <ProjectEntryForm name={name} files={files} onName={changeName} onFiles={changeFiles} onCreate={() => void create()}
        busy={busy} unavailable={!settings} busyLabel="正在核对公司…" />
    : <form className="card card-pad project-entry-choice" onSubmit={event => {
      event.preventDefault();
      if (!busy && (picked !== null || manual)) void create();
    }}>
      <fieldset className="project-entry-matches">
        <legend>请选择公司主体</legend>
        {resolved?.identity_notes && <p className="small muted">{resolved.identity_notes}</p>}
        {choices.map((choice, index) => <label key={index} className="candidate">
          <input type="radio" name="company" checked={picked === index} disabled={busy} autoFocus={index === 0}
            onChange={() => { setPicked(index); setManual(false); }} />
          <span><strong>{choice.legal_name}</strong>
            <small>{[choice.location, choice.industry, choice.registry && choice.credit_code].filter(Boolean).join(" · ")}</small>
            {choice.reason && <small>{choice.reason}</small>}
          </span>
        </label>)}
        <label className="candidate"><input type="radio" name="company" checked={manual} disabled={busy}
          onChange={() => { setPicked(null); setManual(true); }} />按「{name.trim()}」继续</label>
      </fieldset>
      <div className="actions">
        <button type="button" className="btn" disabled={busy} onClick={back}>修改名称</button>
        <button type="submit" className="btn btn-primary" disabled={busy || (picked === null && !manual)}>
          {busy ? "正在建立…" : "开始监控"}
        </button>
      </div>
    </form>}
    {error instanceof ApiError && error.operationStatus === "unknown" &&
      <p className="small muted" role="status">公司主体核对结果待确认，项目尚未建立。</p>}
    <ErrorNote error={error} />
  </Page>;
}
