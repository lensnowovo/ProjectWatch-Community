import { useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, type PortfolioUsageRow } from "./api";
import { ChartHint } from "./chartHint";
import { Skeleton } from "./frame";
import { ErrorNote, relTime, useAsync } from "./ui";
import "./portfolioUsage.css";

/** 2 850 000 → "285 万"; keeps a 20-row table scannable. */
export function tokens(n: number): string {
  if (n >= 1e8) return `${(n / 1e8).toLocaleString("zh-CN", { maximumFractionDigits: 1 })} 亿`;
  if (n >= 1e4) return `${(n / 1e4).toLocaleString("zh-CN", { maximumFractionDigits: n >= 1e6 ? 0 : 1 })} 万`;
  return n.toLocaleString("zh-CN");
}

export function interval(hours: number | null): string {
  if (!hours) return "已暂停";
  if (hours % 24 === 0) return hours === 24 ? "每天" : hours === 168 ? "每周" : `每 ${hours / 24} 天`;
  return `每 ${hours} 小时`;
}

function nextLabel(row: PortfolioUsageRow): string {
  if (row.running) return "进行中";
  if (!row.auto) return "—";
  if (!row.next_at) return "等待首轮";
  return new Date(row.next_at).getTime() <= Date.now() ? "已到期，排队中" : new Date(row.next_at).toLocaleDateString("zh-CN", { month: "short", day: "numeric" });
}

type Sort = "codex" | "model" | "events" | "name";

export default function PortfolioUsage({ query }: { query: string }) {
  const navigate = useNavigate();
  const { data, error, loading } = useAsync(() => api.portfolioUsage(30), []);
  const [sort, setSort] = useState<Sort>("codex");
  const rows = useMemo(() => {
    const q = query.trim().toLowerCase();
    const list = (data?.projects ?? []).filter((r) => `${r.name} ${r.industry}`.toLowerCase().includes(q));
    const by: Record<Sort, (a: PortfolioUsageRow, b: PortfolioUsageRow) => number> = {
      codex: (a, b) => b.codex.input_tokens - a.codex.input_tokens || b.codex.runs - a.codex.runs,
      model: (a, b) => b.model.input_tokens + b.model.output_tokens - a.model.input_tokens - a.model.output_tokens,
      events: (a, b) => b.new_events - a.new_events,
      name: (a, b) => a.name.localeCompare(b.name, "zh-CN"),
    };
    return [...list].sort(by[sort]);
  }, [data, query, sort]);

  if (error) return <ErrorNote error={error} />;
  if (loading && !data) return <Skeleton lines={6} />;
  if (!data) return null;
  const t = data.total;
  const th = (k: Sort, label: React.ReactNode, num = true) => {
    const up = k === "name";  // names A→Z; numbers largest first
    return (
      <th className={`${num ? "num" : ""} sortable ${sort === k ? "sorted" : ""}`} aria-sort={sort === k ? (up ? "ascending" : "descending") : "none"}>
        <button type="button" onClick={() => setSort(k)}>{label}{sort === k && <span aria-hidden> {up ? "↑" : "↓"}</span>}</button>
      </th>
    );
  };
  return (
    <section className="pu" aria-label="监控与用量">
      <div className="pu-stats">
        <div><div className="stat">{t.weekly_rounds.toLocaleString("zh-CN")}</div><div className="muted small">按当前频率每周约运行轮数</div></div>
        <div><div className="stat">{t.codex_runs}</div><div className="muted small">近 {data.days} 天 Codex 轮次</div></div>
        <div><div className="stat">{tokens(t.codex_input_tokens)}</div><div className="muted small">Codex 输入 tokens</div></div>
        <div><div className="stat">{tokens(t.model_input_tokens + t.model_output_tokens)}</div><div className="muted small">模型 tokens（输入 + 输出）</div></div>
        <div><div className="stat">{t.new_events}</div><div className="muted small">新增动态</div></div>
        <ChartHint title="用量口径" value={`近 ${data.days} 天，含已移出的项目`}
          note={"Codex 用量计入 ChatGPT 订阅额度，不单独计费；其输入 tokens 大部分是每次搜索后重复发送的上下文。"
            + "模型 tokens 以服务商报告为准，费用以账单为准。"
            + (t.codex_unknown_runs + t.model_unknown_calls > 0 ? ` 另有 ${t.codex_unknown_runs} 轮 Codex、${t.model_unknown_calls} 次模型请求未报告用量，未计入。` : "")
            + (t.unassigned_model_calls > 0 ? ` 其中 ${t.unassigned_model_calls} 次模型请求来自连接测试等，不属于具体项目。` : "")}>
          <button type="button" className="pu-info" aria-label="用量口径说明">i</button>
        </ChartHint>
      </div>
      {rows.length > 0 && (
        <div className="table-wrap">
          <table className="table table-click pu-table">
            <thead>
              <tr>
                {th("name", "公司", false)}
                <th>更新方式</th>
                <th>上次 · 下次</th>
                {th("events", <>新增动态<small className="muted"> {data.days}天</small></>)}
                {th("codex", <>Codex<small className="muted"> 轮 · 输入</small></>)}
                {th("model", <>模型 tokens<small className="muted"> 输入 / 输出</small></>)}
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.id} onClick={() => navigate(`/projects/${r.id}`)}>
                  <td><Link to={`/projects/${r.id}`} className="cell-title" onClick={(e) => e.stopPropagation()}>{r.name}</Link>{r.industry && <div className="muted small">{r.industry}</div>}</td>
                  <td>{r.mode === "agent" ? "Codex" : "内置流程"}<div className="muted small">{r.auto ? interval(r.interval_hours) : "自动更新已关闭"}</div></td>
                  <td>{r.last_at ? relTime(r.last_at) : <span className="muted">尚未运行</span>}
                    {r.last_status && r.last_status !== "done" && <span className="text-warn small"> · {r.last_status === "failed" ? "失败" : "结果未确认"}</span>}
                    <div className="muted small">{nextLabel(r)}</div></td>
                  <td className="num">{r.new_events || <span className="muted">0</span>}</td>
                  <td className="num">{r.codex.runs ? <>{r.codex.runs} 轮<div className="muted small">{tokens(r.codex.input_tokens)}</div></> : <span className="muted">—</span>}</td>
                  <td className="num">{r.model.calls ? <>{tokens(r.model.input_tokens)} / {tokens(r.model.output_tokens)}<div className="muted small">{r.model.calls} 次请求</div></> : <span className="muted">—</span>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
