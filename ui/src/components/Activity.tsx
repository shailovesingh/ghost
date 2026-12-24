import { useEffect, useState } from "react";
import type { ReactNode } from "react";
import { phaseOf, type Item, type Task } from "../state";
import { argRows, CLOSED_WORDS, clock, duration, PHASES, toolTitle } from "../words";
import { Icon, type IconName } from "./Icon";

/** The right-hand panel: what Ghost did in this task, step by step, from Ghost's own lines. */
export function Activity({ task, open, onClose, overview }: {
  task: Task | null;
  open: boolean;
  onClose: () => void;
  overview: ReactNode; // shown while there is no task to follow
}) {
  return (
    <aside className="activity" aria-label="Task activity" inert={!open}>
      <div className="activity-inner">
        {task ? (
          <div className="panel feed">
            <header className="panel-head">
              <h2>Activity</h2>
              <button type="button" className="icon-button" aria-label="Close activity" onClick={onClose}>
                <Icon name="cross" />
              </button>
            </header>
            <Feed key={task.id} task={task} />
          </div>
        ) : (
          overview
        )}
      </div>
    </aside>
  );
}

function Feed({ task }: { task: Task }) {
  const phase = phaseOf(task);
  const { label, icon, tone } = PHASES[phase];
  const steps = task.items.filter((i) => i.kind === "step");
  const done = steps.filter((i) => i.state === "ok").length;
  const problems = steps.filter((i) => i.state !== "ok" && i.state !== "running").length;
  const working = task.endedAt === null;

  return (
    <>
      <section className="current">
        <h3>{working ? "Current task" : "Task"}</h3>
        <p className="current-text">{task.text}</p>
        <p className={`status tone-${tone}`}>
          <Icon name={icon} />
          {label}
        </p>
        <dl className="counts">
          <div>
            <dt>Completed</dt>
            <dd>{done}</dd>
          </div>
          <div>
            <dt>Problems</dt>
            <dd>{problems}</dd>
          </div>
          <div>
            <dt>Time</dt>
            <dd>
              <Elapsed from={task.startedAt} to={task.endedAt} />
            </dd>
          </div>
        </dl>
      </section>
      <ol className="timeline">
        <Row icon="arrowUp" tone="" title="Request received" at={task.startedAt} />
        {task.items.map((i) => (
          <Entry key={i.key} item={i} waiting={phase === "waiting"} />
        ))}
        {(phase === "understanding" || phase === "planning" || phase === "stopping") && (
          <Row
            icon="spinner"
            tone="live"
            title={label}
            text={phase === "planning" ? "Ghost picks one step at a time, so later steps are not known yet." : ""}
          />
        )}
        {!working && <Row icon={icon} tone={tone} title={label} text={task.problem} at={task.endedAt} />}
      </ol>
      {task.log.length > 0 && (
        <details className="raw">
          <summary>Raw log</summary>
          <pre className="steps">{task.log.join("\n")}</pre>
        </details>
      )}
    </>
  );
}

function Row(p: { icon: IconName; tone: string; title: string; text?: string; at?: number | null; children?: ReactNode }) {
  return (
    <li className={`row tone-${p.tone}`}>
      <span className="row-icon">
        <Icon name={p.icon} />
      </span>
      <div className="row-body">
        <p className="row-title">
          <span>{p.title}</span>
          {p.at != null && <time>{clock(p.at)}</time>}
        </p>
        {p.text && <p className="row-text">{p.text}</p>}
        {p.children}
      </div>
    </li>
  );
}

const STEP = {
  running: { icon: "spinner", tone: "live" },
  ok: { icon: "check", tone: "good" },
  warn: { icon: "alert", tone: "bad" },
  bad: { icon: "cross", tone: "bad" },
  denied: { icon: "cross", tone: "wait" },
} as const;

function Entry({ item, waiting }: { item: Item; waiting: boolean }) {
  if (item.kind === "note") return <Row icon="dot" tone="" title="Note" text={item.text} at={item.at} />;
  if (item.kind === "approval") {
    const title = item.closed === null ? "Waiting for your approval" : (CLOSED_WORDS[item.closed] ?? item.closed);
    const tone = item.closed === "approved" ? "good" : "wait";
    return <Row icon="shield" tone={tone} title={title} at={item.at} />;
  }
  const { icon, tone } = item.state === "running" && waiting ? ({ icon: "dot", tone: "" } as const) : STEP[item.state];
  const rows = argRows(item.args);
  return (
    <Row icon={icon} tone={tone} title={toolTitle(item.tool)} at={item.at}>
      <details className="args">
        <summary>
          <code>{item.tool}</code>
          <Icon name="chevron" />
        </summary>
        {rows === null ? (
          <pre>{item.args}</pre>
        ) : (
          <dl>
            {rows.map(([k, v]) => (
              <div key={k}>
                <dt>{k}</dt>
                <dd>{v}</dd>
              </div>
            ))}
          </dl>
        )}
      </details>
      {item.outcome && <p className="row-text">{item.outcome}</p>}
    </Row>
  );
}

function Elapsed({ from, to }: { from: number; to: number | null }) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    if (to !== null) return;
    const tick = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(tick);
  }, [to]);
  return duration((to ?? now) - from);
}
