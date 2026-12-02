import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api, ApiError, type ResolveResult, type SettingsView } from "../api";
import { entityIssue } from "../entityValidation";
import { Page } from "../motion";
import { ErrorNote } from "../ui";
import ProjectEntryForm from "./ProjectEntryForm";
import ProjectEntryHeading from "./ProjectEntryHeading";
import ProjectEntryMatches, { companyChoices, projectEntryEntity, type MatchSelection } from "./ProjectEntryMatches";

const nameKey = (name: string) => name.trim().replace(/\s+/g, " ").toLowerCase();

function exactCandidate(result: ResolveResult, input: string) {
  if (result.method === "manual" || result.candidates.length !== 1 || result.notes.trim()) return;
  const candidate = result.candidates[0];
  if (nameKey(candidate.legal_name) === nameKey(input) &&
      (candidate.registry || candidate.corroborated)) return candidate;
}

export default function NewProjectPage({ settings, onCreated }: { settings: SettingsView | null; onCreated: () => void }) {
  const navigate = useNavigate();
  const [name, setName] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [review, setReview] = useState(false);
  const [picked, setPicked] = useState<MatchSelection>(null);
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
      const choices = companyChoices(result);
      const candidate = review
        ? typeof picked === "number" ? choices[picked] : undefined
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
      const entity = projectEntryEntity(input, candidate, review);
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
  return <Page className="page-narrow project-entry-scene">
    <ProjectEntryHeading mode="api" />
    {!review || !resolved ? <ProjectEntryForm name={name} files={files} onName={changeName} onFiles={changeFiles} onCreate={() => void create()}
        busy={busy} unavailable={!settings} busyLabel="正在核对公司…" />
    : <ProjectEntryMatches result={resolved} name={name} selected={picked} onSelect={setPicked}
        onBack={back} onConfirm={() => void create()} busy={busy} />}
    {error instanceof ApiError && error.operationStatus === "unknown" &&
      <p className="small muted" role="status">公司主体核对结果待确认，项目尚未建立。</p>}
    <ErrorNote error={error} />
  </Page>;
}
