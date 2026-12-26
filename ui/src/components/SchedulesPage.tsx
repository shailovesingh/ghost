import { useState, type FormEvent } from "react";
import type { Schedule, ScheduleKind, WaitingTask } from "../protocol";
import { Icon } from "./Icon";

// Saved tasks that wait for the owner, and the scheduled ones (D85-D87). Everything shown here is
// plain text: the requests are the owner's, a report holds file names and the model's words.

const when = (iso: string): string => new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });

/** A button that asks once more before it does what cannot be taken back. */
function Delete({ what, onDelete }: { what: string; onDelete: (() => void) | null }) {
  const [sure, setSure] = useState(false);
  return (
    <>
      <button
        type="button"
        className="quiet"
        disabled={!onDelete}
        onClick={() => (sure ? onDelete?.() : setSure(true))}
      >
        {sure ? `Yes, delete this ${what}` : "Delete"}
      </button>
      {sure && (
        <button type="button" className="quiet" onClick={() => setSure(false)}>
          Keep it
        </button>
      )}
    </>
  );
}

export function Waiting({ tasks, onResume, onDelete }: {
  tasks: WaitingTask[];
  onResume: ((id: string) => void) | null; // null: not now
  onDelete: ((id: string) => void) | null;
}) {
  return (
    <section className="settings saved" aria-label="Waiting for you">
      <h1>Waiting for you</h1>
      <p className="lead">
        {tasks.length === 0
          ? "Nothing waits for you."
          : "These tasks stopped before they were done. Resume goes on where one left off. They are deleted after 7 days."}
      </p>
      <ul>
        {tasks.map((t) => (
          <li key={t.id}>
            <p className="saved-task">{t.task}</p>
            <p className="hint">
              Stopped {when(t.updated)}: {t.reason}
            </p>
            <p className="saved-buttons">
              <button type="button" className="quiet" disabled={!onResume} onClick={() => onResume?.(t.id)}>
                Resume
              </button>
              <Delete what="task" onDelete={onDelete && (() => onDelete(t.id))} />
            </p>
          </li>
        ))}
      </ul>
    </section>
  );
}

interface Actions {
  add: (task: string, kind: ScheduleKind, time: string, date: string, weekday: number) => void;
  set: (id: string, on: boolean) => void;
  remove: (id: string) => void;
  run: (id: string) => void;
}

const DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];

export function SchedulesPage({ schedules, problem, live, running, actions }: {
  schedules: Schedule[];
  problem: string;
  live: boolean;
  running: boolean;
  actions: Actions;
}) {
  const [task, setTask] = useState("");
  const [kind, setKind] = useState<ScheduleKind>("daily");
  const [time, setTime] = useState("09:00");
  const [date, setDate] = useState("");
  const [weekday, setWeekday] = useState(0);
  const can = live && !problem;
  const complete = task.trim() !== "" && time !== "" && (kind !== "once" || date !== "");
  const add = (e: FormEvent) => {
    e.preventDefault();
    if (!can || !complete) return;
    actions.add(task, kind, time, kind === "once" ? date : "", weekday);
    setTask("");
  };

  return (
    <div className="settings saved">
      <h1>Schedules</h1>
      <p className="lead">Ghost starts these by itself, only while `ghost ui` is running on this computer.</p>
      <p className="hint">
        Nothing is approved in advance. A run that has to read, change or send something asks, and waits for you. File
        and folder names go to the AI provider without a question, also while nobody watches. A run costs about 5 to 15
        of the roughly 100 free requests a day. A run more than one hour late is missed, not caught up.
      </p>
      {problem && (
        <p className="note">
          <Icon name="alert" />
          {problem}
        </p>
      )}
      <form onSubmit={add} aria-label="New schedule">
        <label>
          What should Ghost do?
          <textarea rows={2} maxLength={2000} value={task} onChange={(e) => setTask(e.target.value)} />
        </label>
        <label>
          How often
          <select aria-label="How often" value={kind} onChange={(e) => setKind(e.target.value as ScheduleKind)}>
            <option value="once">Once</option>
            <option value="daily">Every day</option>
            <option value="weekdays">Weekdays</option>
            <option value="weekly">Weekly</option>
          </select>
        </label>
        {kind === "once" && (
          <label>
            Date
            <input type="date" value={date} onChange={(e) => setDate(e.target.value)} />
          </label>
        )}
        {kind === "weekly" && (
          <label>
            Day
            <select aria-label="Day" value={weekday} onChange={(e) => setWeekday(Number(e.target.value))}>
              {DAYS.map((d, i) => (
                <option key={d} value={i}>
                  {d}
                </option>
              ))}
            </select>
          </label>
        )}
        <label>
          Time
          <input type="time" value={time} onChange={(e) => setTime(e.target.value)} />
        </label>
        <button type="submit" className="quiet" disabled={!can || !complete}>
          Add schedule
        </button>
      </form>
      <ul>
        {schedules.map((s) => (
          <li key={s.id}>
            <p className="saved-task">{s.task}</p>
            <p className="hint">
              {s.when}. {s.on ? (s.next ? `Next run: ${s.next}.` : "No further run.") : "Off."}
            </p>
            {s.note && (
              <p className="note">
                <Icon name="alert" />
                {s.note}
              </p>
            )}
            {s.run && (
              <details>
                <summary>
                  Last run {s.run.at.slice(0, 16)}: {s.run.waiting ? "waits for you" : s.run.status}
                </summary>
                <pre className="report">{s.run.report || "No result was recorded."}</pre>
              </details>
            )}
            <p className="saved-buttons">
              <button type="button" className="quiet" disabled={!can || running} onClick={() => actions.run(s.id)}>
                Run now
              </button>
              <button
                type="button"
                role="switch"
                aria-checked={s.on}
                className="quiet"
                disabled={!can}
                onClick={() => actions.set(s.id, !s.on)}
              >
                {s.on ? "On" : "Off"}
              </button>
              <Delete what="schedule" onDelete={can ? () => actions.remove(s.id) : null} />
            </p>
          </li>
        ))}
      </ul>
    </div>
  );
}
