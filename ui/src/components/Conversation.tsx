import { useEffect, useRef } from "react";
import type { ActionLine } from "../protocol";
import { openApproval, phaseOf, readReport, type Approval, type Item, type Result, type Task } from "../state";
import { CLOSED_WORDS, clock, duration, PHASES, toolIcon, toolTitle } from "../words";
import { ApprovalCard } from "./ApprovalCard";
import { GhostMark } from "./GhostMark";
import { Icon } from "./Icon";
import { Arriving } from "./RichText";

/** A chat: every turn, oldest first. Each is a task of its own, with its own record. */
type OnUndo = ((taskId: string, task: Task) => void) | null; // null: not now
type OnResume = ((taskId: string) => void) | null;
interface Resumable {
  ids: string[]; // the saved tasks there are now
  onResume: OnResume;
}

export function Conversation({ turns, onAnswer, onUndo, resumable }: {
  turns: Task[];
  onAnswer: (a: Approval, approve: boolean) => void;
  onUndo: OnUndo;
  resumable: Resumable;
}) {
  const end = useRef<HTMLDivElement | null>(null);
  const task = turns[turns.length - 1];
  const open = openApproval(task);
  // Follow the task as it goes on, but not while a question is open: the card shows itself, and
  // nothing may move under the pointer.
  useEffect(() => {
    if (!open) end.current?.scrollIntoView({ block: "end" });
  }, [task.id, task.items.length, task.result, open]);

  return (
    <div className="conversation">
      {turns.map((t) => (
        <Turn key={t.id} task={t} onAnswer={onAnswer} onUndo={onUndo} resumable={resumable} />
      ))}
      <div ref={end} className="conversation-end" />
    </div>
  );
}

function Turn({ task, onAnswer, onUndo, resumable }: {
  task: Task;
  onAnswer: (a: Approval, approve: boolean) => void;
  onUndo: OnUndo;
  resumable: Resumable;
}) {
  const phase = phaseOf(task);
  const open = openApproval(task);
  const answered = task.items.filter((i) => i.kind === "approval" && i.closed !== null);
  const step = task.items.findLast((i) => i.kind === "step");

  return (
    <section className="turn">
      <article className="from-user" aria-label="You">
        <p>{task.text}</p>
        <time dateTime={new Date(task.startedAt).toISOString()}>
          {(task.aside === "scheduled" || task.aside === "run_now") && "Scheduled, "}
          {clock(task.startedAt)}
        </time>
      </article>
      <article className="from-ghost" aria-label="Ghost">
        <GhostMark phase={phase} />
        <div className="from-ghost-body">
          {answered.map((i) => i.kind === "approval" && <Receipt key={i.key} item={i} />)}
          {open && <ApprovalCard key={open.id} approval={open} onAnswer={(yes) => onAnswer(open, yes)} />}
          {task.endedAt === null && !open && (
            <p className="working">
              {phase === "executing" && step?.kind === "step" ? toolTitle(step.tool) : PHASES[phase].label}
              <span className="dots" aria-hidden="true">
                <i />
                <i />
                <i />
              </span>
            </p>
          )}
          {task.result && <Outcome task={task} result={task.result} resumable={resumable} />}
          {task.result?.changed && task.result.task_id && (
            <p>
              <button
                type="button"
                className="quiet"
                disabled={!onUndo}
                onClick={() => task.result?.task_id && onUndo?.(task.result.task_id, task)}
              >
                Undo changes...
              </button>
              <span className="hint"> Lists what would go back and asks first. Files and folders only; a deleted file only while it is in the Recycle Bin.</span>
            </p>
          )}
          {task.undone && (
            <>
              <p className={`outcome tone-${PHASES[phase].tone}`}>
                <Icon name={PHASES[phase].icon} />
                <strong>{task.undone.ok ? "Undone" : "Not undone, or only in part"}</strong>
              </p>
              <pre className="report">{task.undone.lines.join("\n")}</pre>
            </>
          )}
          {task.endedAt !== null && !task.result && !task.undone && (
            <p className={`outcome tone-${PHASES[phase].tone}`}>
              <Icon name={PHASES[phase].icon} />
              {task.lost
                ? "This page lost its connection, so it cannot show how the task ended. `ghost audit` in the console can."
                : task.problem}
            </p>
          )}
        </div>
      </article>
    </section>
  );
}

function Receipt({ item }: { item: Extract<Item, { kind: "approval" }> }) {
  const { approval, closed } = item;
  const ok = closed === "approved";
  return (
    <details className="receipt">
      <summary>
        <Icon name={ok ? "check" : "cross"} />
        <span>
          {CLOSED_WORDS[closed ?? ""] ?? closed}: {toolTitle(approval.tool)}
          {approval.operations > 1 && ` (${approval.operations} operations)`}
        </span>
        <time>{clock(item.at)}</time>
      </summary>
      <pre>{approval.lines.join("\n")}</pre>
    </details>
  );
}

function Outcome({ task, result, resumable }: { task: Task; result: Result; resumable: Resumable }) {
  const phase = PHASES[phaseOf(task)];
  const report = readReport(result.report);
  return (
    <>
      <p className={`outcome tone-${phase.tone}`}>
        <Icon name={phase.icon} />
        <strong>{phase.label}</strong>
        {task.endedAt !== null && <span className="hint">in {duration(task.endedAt - task.startedAt)}</span>}
      </p>
      {result.reason && <p>{result.reason}</p>}
      {report.summary && (
        <div className="claim">
          <Arriving text={report.summary} id={result} at={task.endedAt ?? 0} />
          <p className="hint">The AI model's own words. Ghost did not check them.</p>
        </div>
      )}
      {report.remark && <p className="hint">Ghost's remark: {report.remark}.</p>}
      {result.actions.length > 0 && <Record actions={result.actions} />}
      {report.notes.map((n, i) => (
        <p key={i} className="note">
          <Icon name="alert" />
          {n}
        </p>
      ))}
      {result.resumable && result.task_id && resumable.ids.includes(result.task_id) && (
        <Resume id={result.task_id} onResume={resumable.onResume} />
      )}
      <details className="full-report">
        <summary>Full report</summary>
        <pre className="report">{result.report}</pre>
      </details>
    </>
  );
}

function Record({ actions }: { actions: ActionLine[] }) {
  return (
    <section className="record" aria-label="Ghost's record">
      <h3>What Ghost recorded</h3>
      <ul>
        {actions.map((a, i) => {
          const good = a.status.startsWith("ok") && !a.status.startsWith("ok (verification failed)");
          return (
            <li key={i}>
              <Icon name={toolIcon(a.tool)} />
              <span className="record-what">{toolTitle(a.tool)}</span>
              <span className={`record-status ${good ? "tone-good" : "tone-bad"}`}>{a.status}</span>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function Resume({ id, onResume }: { id: string; onResume: OnResume }) {
  return (
    <div className="resume">
      <p>This task can go on where it left off. A question it had is asked again.</p>
      <button type="button" className="quiet" disabled={!onResume} onClick={() => onResume?.(id)}>
        Resume
      </button>
    </div>
  );
}
