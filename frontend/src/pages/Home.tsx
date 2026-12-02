import { motion } from "motion/react";
import { Link } from "react-router-dom";
import type { Project } from "../api";
import { HeroWaves } from "../hero";
import { EASE, Page } from "../motion";
import { ErrorNote } from "../ui";

/** A permanent cover: the drawn lines fill the page and nothing about any project is shown here.
 * What changed and what needs attention live on 今日动态 and 项目组合. */
export default function HomePage({ projects, modelReady, agentMode, error, onRetry }: {
  projects: Project[] | null;
  modelReady: boolean | null;
  agentMode: boolean;
  error: string | null;
  onRetry: () => void;
}) {
  const hasProjects = projects !== null && projects.length > 0;
  const empty = projects !== null && projects.length === 0;

  return (
    <Page className="page-hero">
      <div className="hero">
        <HeroWaves />
        <motion.div className="hero-copy" initial={{ opacity: 0, y: 16 }} animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.7, ease: EASE, delay: 0.1 }}>
          <h1 className="display">关注的公司，<br />持续看见变化。</h1>
          {empty && modelReady && <p>{agentMode ? "输入公司名称，可附上商业计划书（BP）。" : "输入公司名称，或上传商业计划书（BP）识别公司。"}</p>}
          <div className="hero-actions">
            {hasProjects ? <>
              <Link to="/feed" className="btn btn-primary btn-lg">查看项目动态</Link>
              <Link to="/projects" className="btn btn-ghost btn-lg">项目组合</Link>
              <Link to="/new" className="btn btn-ghost btn-lg">添加项目</Link>
            </> : empty ? <>
              {modelReady === null ? <span className="muted" role="status">正在读取配置…</span>
                : modelReady ? <Link to="/new" className="btn btn-primary btn-lg">添加第一个项目</Link>
                  : <Link to="/setup" className="btn btn-primary btn-lg">开始使用</Link>}
            </> : error ? <>
              <button className="btn btn-primary btn-lg" onClick={onRetry}>重新读取项目</button>
              <Link to="/projects" className="btn btn-ghost btn-lg">项目组合</Link>
            </> : <span className="muted" role="status">正在读取项目…</span>}
          </div>
          <ErrorNote error={error} />
        </motion.div>
      </div>
    </Page>
  );
}
