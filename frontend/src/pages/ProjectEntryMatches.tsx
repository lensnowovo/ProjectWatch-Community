import type { Candidate, ProjectEntryEntity, ResolveResult } from "../api";

export type MatchSelection = number | "manual" | null;

export function companyChoices(result: ResolveResult | null) {
  return result && result.method !== "manual" ? result.candidates : [];
}

export function projectEntryEntity(input: string, candidate?: Candidate, showLocation = false): ProjectEntryEntity {
  return candidate ? {
    legal_name: candidate.legal_name.trim(),
    credit_code: candidate.registry ? candidate.credit_code.trim().slice(0, 40) : "",
    location: showLocation ? candidate.location.trim().slice(0, 100) : "",
    entity_source: candidate.registry ? "registry" : "ai_search",
  } : { legal_name: input, entity_source: "manual" };
}

export default function ProjectEntryMatches({ result, name, selected, onSelect, onBack, onConfirm, busy }: {
  result: ResolveResult; name: string; selected: MatchSelection; onSelect: (selection: MatchSelection) => void;
  onBack: () => void; onConfirm: () => void; busy: boolean;
}) {
  const choices = companyChoices(result);
  return <form className="card card-pad project-entry-choice" onSubmit={event => {
    event.preventDefault();
    if (!busy && selected !== null) onConfirm();
  }}>
    <fieldset className="project-entry-matches">
      <legend>{choices.length ? "请选择公司主体" : "暂未匹配到公司主体"}</legend>
      {result.identity_notes && <p className="small muted">{result.identity_notes}</p>}
      {choices.map((choice, index) => <label key={index} className="candidate">
        <input type="radio" name="company" checked={selected === index} disabled={busy} autoFocus={index === 0}
          onChange={() => onSelect(index)} />
        <span>
          <span className="project-entry-match-label"><strong>{choice.legal_name}</strong>
            {choice.confidence === 0 && choice.registry ? <span className="project-entry-match-score">工商登记</span>
              : Number.isFinite(choice.confidence) && <span className="project-entry-match-score">匹配度 {choice.confidence}%</span>}</span>
          <small>{[choice.location, choice.industry, choice.registry && choice.credit_code].filter(Boolean).join(" · ")}</small>
          {choice.reason && <small>{choice.reason}</small>}
        </span>
      </label>)}
      <label className="candidate"><input type="radio" name="company" checked={selected === "manual"}
        autoFocus={!choices.length} disabled={busy} onChange={() => onSelect("manual")} />按「{name.trim()}」继续</label>
    </fieldset>
    <div className="actions">
      <button type="button" className="btn" disabled={busy} onClick={onBack}>修改名称</button>
      <button type="submit" className="btn btn-primary" disabled={busy || selected === null}>
        {busy ? "正在建立…" : "开始监控"}
      </button>
    </div>
  </form>;
}
