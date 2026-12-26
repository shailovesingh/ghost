// What the page knows about this session's tasks, built only from the server's messages. Pure: no
// socket, no React. The step lines are the same text `ghost do` prints; `readLine` gives them a
// shape for the timeline, and a line it does not know stays a plain note.

import type { Schedule, ServerMessage, Settings, WaitingTask } from "./protocol";

export type Result = Extract<ServerMessage, { type: "result" }>;
export type Connection = "connecting" | "open" | "closed";
export type CloseReason = "approved" | "denied" | "timed out" | "cancelled";

export interface Approval {
  id: string;
  tool: string;
  risk: string;
  source: string;
  lines: string[];
  reminder: string[]; // the first lines of a long request, repeated by the buttons
  operations: number;
  opsHash: string;
  deadline: number; // Date.now() value at which the server denies it
  totalSeconds: number; // how long the question had when it was asked
}

export type StepState = "running" | "ok" | "warn" | "bad" | "denied";

export type Item =
  | { kind: "step"; key: number; at: number; n: string; tool: string; args: string; state: StepState; outcome: string }
  | { kind: "approval"; key: number; at: number; approval: Approval; closed: string | null }
  | { kind: "note"; key: number; at: number; text: string };

export interface Task {
  id: number;
  chat: number; // the id of the chat's first task: a chat is its turns (D68)
  text: string;
  startedAt: number;
  endedAt: number | null;
  items: Item[];
  log: string[]; // the raw lines
  result: Result | null;
  problem: string; // why it ended without a result
  stopping: boolean;
  lost: boolean; // the page lost its connection while the task ran
  isUndo: boolean; // the owner's undo, not a turn the server keeps for a reply
  aside: "" | "scheduled" | "resumed" | "run_now"; // a chat of its own that the server keeps no record of
  refused?: boolean; // the server never took it (A322)
  undone: { ok: boolean; lines: string[] } | null; // this turn is an undo and it has ended
}

export type Phase =
  | "idle"
  | "understanding"
  | "planning"
  | "waiting"
  | "executing"
  | "stopping"
  | "completed"
  | "needs"
  | "unfinished"
  | "failed"
  | "stopped"
  | "lost";

export interface State {
  conn: Connection;
  why: string;
  settings: Settings | null;
  running: boolean;
  notice: string;
  tasks: Task[];
  selected: number | null; // the chat shown; null: the start screen
  view: "work" | "settings" | "connections" | "schedules" | "waiting";
  waiting: WaitingTask[]; // saved tasks that can be resumed
  schedules: Schedule[];
  scheduleProblem: string;
  pendingFolder: { id: string; path: string } | null; // resolved by the server, not yet added
  pendingServer: { id: string; host: string; url: string } | null; // shown, not yet connected
  connecting: boolean;
  signingIn: string; // the service whose sign-in page is open
  pendingSignin: { id: string; name: string; host: string; signInHost: string } | null;
}

export type Action =
  | { type: "message"; msg: ServerMessage; now: number }
  | { type: "open" }
  | { type: "closed"; why: string; now: number }
  | { type: "start"; text: string; followUp: boolean; now: number }
  | { type: "stopping" }
  | { type: "undo"; chat: number; text: string; now: number }
  | { type: "select"; id: number | null }
  | { type: "settings" }
  | { type: "connections" }
  | { type: "schedules" }
  | { type: "waiting" }
  | { type: "forgetServer" }
  | { type: "forgetSignin" }
  | { type: "dismiss" }
  | { type: "forgetFolder" };

const MAX_LOG = 2000; // lines kept for one task

export function initialState(token: string | null): State {
  return {
    conn: token ? "connecting" : "closed",
    why: token ? "" : "Its address has no key. Refreshing the page loses the key.",
    settings: null,
    running: false,
    notice: "",
    tasks: [],
    selected: null,
    view: "work",
    waiting: [],
    schedules: [],
    scheduleProblem: "",
    pendingFolder: null,
    pendingServer: null,
    connecting: false,
    signingIn: "",
    pendingSignin: null,
  };
}

/** The task that has not ended yet, if any. There is at most one, always the newest. */
export function activeTask(s: State): Task | null {
  const last = s.tasks.at(-1);
  return last && last.endedAt === null ? last : null;
}

export function openApproval(t: Task): Approval | null {
  const last = t.items.findLast((i) => i.kind === "approval");
  return last?.kind === "approval" && last.closed === null ? last.approval : null;
}

const ENDED: Record<string, Phase> = {
  done: "completed",
  needs_user: "needs",
  unfinished: "unfinished",
  stopped: "stopped",
  cancelled: "stopped",
};

export function phaseOf(t: Task | null): Phase {
  if (!t) return "idle";
  if (t.result) return ENDED[t.result.outcome] ?? "failed";
  if (t.undone) return t.undone.ok ? "completed" : "unfinished";
  if (t.lost) return "lost";
  if (t.endedAt !== null) return "failed";
  if (t.stopping) return "stopping";
  if (openApproval(t)) return "waiting";
  const step = t.items.findLast((i) => i.kind === "step");
  if (step?.kind !== "step") return "understanding";
  return step.state === "running" ? "executing" : "planning";
}

function outcomeState(text: string): StepState {
  if (text.startsWith("ok (verification failed)")) return "warn";
  if (text.startsWith("ok")) return "ok";
  return text.startsWith("denied") ? "denied" : "bad";
}

/** The turns of one chat, oldest first. */
export const turnsOf = (tasks: Task[], chat: number | null): Task[] => tasks.filter((t) => t.chat === chat);

/** The chat the server's record is of (A293): the newest task's, an undo and a chat of its own
 * (a scheduled run, a resume of an older task) not counted. */
export const newestChat = (tasks: Task[]): number | undefined => tasks.findLast((t) => !t.isUndo && !t.aside && !t.refused)?.chat;

const newTask = (id: number, text: string, now: number, chat: number = id): Task => ({
  id,
  chat,
  text,
  startedAt: now,
  endedAt: null,
  items: [],
  log: [],
  result: null,
  problem: "",
  stopping: false,
  lost: false,
  isUndo: false,
  aside: "",
  undone: null,
});

function readLine(t: Task, line: string, at: number): Task {
  const log = [...t.log.slice(-(MAX_LOG - 1)), line];
  const key = (t.items.at(-1)?.key ?? 0) + 1;
  const call = /^\[(\d+)\] (\S+) (.*)$/.exec(line);
  if (call && !call[3].startsWith("-> rejected")) {
    const step: Item = { kind: "step", key, at, n: call[1], tool: call[2], args: call[3], state: "running", outcome: "" };
    return { ...t, log, items: [...t.items, step] };
  }
  const i = t.items.findLastIndex((x) => x.kind === "step");
  const step = t.items[i];
  if (line.startsWith("    ") && step?.kind === "step" && step.state === "running") {
    const outcome = line.trim();
    return { ...t, log, items: t.items.with(i, { ...step, outcome, state: outcomeState(outcome) }) };
  }
  if (!line.trim()) return { ...t, log };
  return { ...t, log, items: [...t.items, { kind: "note", key, at, text: line.trim() }] };
}

const closeAll = (items: Item[], reason: string): Item[] =>
  items.map((i) => (i.kind === "approval" && i.closed === null ? { ...i, closed: reason } : i));

/** Change the task that is running; without one there is nothing to change. */
function patch(s: State, change: (t: Task) => Task): State {
  const t = activeTask(s);
  return t ? { ...s, tasks: [...s.tasks.slice(0, -1), change(t)] } : s;
}

function receive(s: State, msg: ServerMessage, now: number): State {
  switch (msg.type) {
    case "status": {
      const next = {
        ...s,
        settings: msg.settings,
        running: msg.running,
        connecting: msg.connecting,
        signingIn: msg.signing_in,
        pendingSignin: null,
        pendingFolder: null,
        pendingServer: null,
      };
      if (msg.running && !activeTask(s)) {
        // this page connected while a task was already running
        const t = newTask(s.tasks.length, "Task started from another window", now);
        return { ...next, tasks: [...s.tasks, t], selected: t.chat, view: "work" };
      }
      return msg.running
        ? next
        : patch(next, (t) => ({ ...t, items: closeAll(t.items, "cancelled"), endedAt: now, problem: s.notice || "The task ended without a report." }));
    }
    case "lists":
      return { ...s, waiting: msg.waiting, schedules: msg.schedules, scheduleProblem: msg.problem };
    case "started": {
      // a task this page sent just as another run began was not taken: it is not the one running
      s = patch(s, (t) => ({ ...t, endedAt: now, problem: "Not started: another task was already running.", refused: true }));
      // the chat it continues, if this page has it: else a chat of its own
      const before = msg.in_chat ? s.tasks.findLast((t) => t.result?.task_id === msg.task_id) : undefined;
      const t = newTask(s.tasks.length, msg.text, now, before?.chat);
      t.aside = before ? before.aside : msg.kind;
      const tasks = [...s.tasks, t];
      // a resume was the owner's click: show it. A run never changes what is open at its start.
      return msg.kind === "resumed" ? { ...s, tasks, selected: t.chat, view: "work" } : { ...s, tasks };
    }
    case "step":
      return patch(s, (t) => readLine(t, msg.line, now));
    case "approval": {
      const { type: _, ops_hash, seconds_left, total_seconds, ...rest } = msg;
      const approval = { ...rest, opsHash: ops_hash, deadline: now + seconds_left * 1000, totalSeconds: total_seconds };
      const t = activeTask(s);
      if (!t) return s;
      const key = (t.items.at(-1)?.key ?? 0) + 1;
      // A question has a time limit: bring it to the front, whatever page is open.
      return {
        ...patch(s, () => ({ ...t, items: [...t.items, { kind: "approval", key, at: now, approval, closed: null }] })),
        ...(t.aside === "scheduled" ? {} : { selected: t.chat, view: "work" as const }),
      };
    }
    case "approval_closed":
      return patch(s, (t) => ({
        ...t,
        items: t.items.map((i) => (i.kind === "approval" && i.approval.id === msg.id ? { ...i, closed: msg.reason } : i)),
      }));
    case "result":
      return patch(s, (t) => ({ ...t, items: closeAll(t.items, "cancelled"), result: msg, endedAt: now }));
    case "undone": {
      const done = patch(s, (t) => ({
        ...t,
        items: closeAll(t.items, "cancelled"),
        undone: { ok: msg.ok, lines: msg.lines },
        endedAt: now,
      }));
      // the button under the task goes away once nothing of it is left to take back
      const tasks = done.tasks.map((t) =>
        t.result?.task_id === msg.task_id ? { ...t, result: { ...t.result, changed: msg.changed } } : t,
      );
      return { ...done, tasks };
    }
    case "folder_pending":
      return { ...s, pendingFolder: { id: msg.id, path: msg.path }, notice: "" };
    case "notice":
      return { ...s, notice: msg.text, pendingFolder: null, pendingServer: null, pendingSignin: null };
    case "connection_pending":
      return { ...s, pendingServer: { id: msg.id, host: msg.host, url: msg.url }, notice: "" };
    case "signin_pending": {
      const { id, name, host, sign_in_host: signInHost } = msg;
      return { ...s, pendingSignin: { id, name, host, signInHost }, notice: "" };
    }
  }
}

export function reduce(s: State, a: Action): State {
  switch (a.type) {
    case "message":
      return receive(s, a.msg, a.now);
    case "open":
      return { ...s, conn: "open" };
    case "closed":
      return {
        ...patch(s, (t) => ({ ...t, items: closeAll(t.items, "cancelled"), endedAt: a.now, lost: true })),
        conn: "closed",
        running: false,
        why: s.why || a.why,
      };
    case "start": {
      // a follow-up is sent for the newest chat only, so it belongs to the newest task's chat
      const t = newTask(s.tasks.length, a.text, a.now, a.followUp ? newestChat(s.tasks) : undefined);
      return { ...s, tasks: [...s.tasks, t], selected: t.chat, view: "work", running: true, notice: "" };
    }
    case "undo": {
      const t = { ...newTask(s.tasks.length, a.text, a.now, a.chat), isUndo: true };
      return { ...s, tasks: [...s.tasks, t], selected: t.chat, view: "work", running: true, notice: "" };
    }
    case "stopping":
      return patch(s, (t) => ({ ...t, stopping: true }));
    case "select":
      return { ...s, selected: a.id, view: "work" };
    case "settings":
      return { ...s, view: "settings" };
    case "connections":
      return { ...s, view: "connections" };
    case "schedules":
      return { ...s, view: "schedules" };
    case "waiting":
      return { ...s, view: "waiting" };
    case "forgetServer":
      return { ...s, pendingServer: null };
    case "forgetSignin":
      return { ...s, pendingSignin: null };
    case "dismiss":
      return { ...s, notice: "" };
    case "forgetFolder":
      return { ...s, pendingFolder: null };
  }
}

// --- the report ----------------------------------------------------------------------------

export interface Report {
  remark: string; // Ghost's own remark on the result, e.g. "an answer only: nothing was changed"
  summary: string; // the model's words
  notes: string[]; // Ghost's
  usage: string;
}

/** The parts of the report text. Every line of the model's summary starts with "  | ", a marker
 * Ghost's own lines never use, so the model cannot pass its words off as Ghost's (A26). */
export function readReport(report: string): Report {
  const lines = report.split("\n");
  const after = (mark: string) => lines.filter((l) => l.startsWith(mark)).map((l) => l.slice(mark.length));
  return {
    remark: /\((.*)\)$/.exec(after("Result: ")[0] ?? "")?.[1] ?? "",
    summary: after("  | ").join("\n"),
    notes: after("Note: "),
    usage: after("Model: ")[0] ?? "",
  };
}
