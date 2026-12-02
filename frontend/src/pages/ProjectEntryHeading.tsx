import type { ProjectMode } from "../api";
import "./project-entry.css";

const MODE_NAME: Record<ProjectMode, string> = { api: "API 模式", agent: "Agent 模式", hybrid: "混合模式" };

export default function ProjectEntryHeading({ mode }: { mode: ProjectMode }) {
  return <header className="project-entry-heading">
    <h1>添加项目</h1>
    <span className="project-entry-mode">{MODE_NAME[mode]}</span>
  </header>;
}
