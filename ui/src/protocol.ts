// The messages on the one WebSocket (docs/plans/phase-6.md section 4). The server checks what the
// page sends; the page checks what it receives, because it shows text from files, windows and a
// model that may be hostile. Everything here ends up in the page as plain text.

export interface Settings {
  version: string;
  agent_model: string;
  vision_model: string;
  llm_host: string;
  allowed_roots: string[];
  desktop_apps: string[];
  browser: boolean;
  vision: boolean;
  web_search: "off" | "Tavily";
  folders: Folder[];
  folder_notes: string[];
  quick_folders: string[];
  services: Service[];
}

export interface ServiceTool {
  name: string;
  description: string;
  claim: string; // what the service says about it
  version: string;
  ticked: boolean;
  changed: boolean;
  cut: boolean; // the service sent a longer description
  unusable: boolean; // gone, or in a form Ghost cannot use
  arguments: string[]; // "*": required
}

export interface Service {
  id: string;
  name: string;
  host: string;
  about: string;
  how: string;
  needs_token: boolean;
  connected: boolean;
  has_token: boolean;
  tools: ServiceTool[];
  left_out: number; // tools Ghost cannot use
  sign_in_host: string; // "": no sign-in
  signed_in: boolean;
  expired: boolean; // sign in again
}

export interface Folder {
  path: string;
  source: string; // "env" (.env) or "added" (by you)
}

export interface ActionLine {
  n: number;
  tool: string;
  args: string;
  status: string;
}

export interface WaitingTask {
  id: string;
  task: string;
  updated: string; // ISO, UTC
  reason: string;
}

export interface Schedule {
  id: string;
  task: string;
  when: string; // in words
  on: boolean;
  next: string; // "": none
  note: string; // why the last due run did not happen
  run: { at: string; status: string; report: string; waiting: boolean } | null;
}

export type ScheduleKind = "once" | "daily" | "weekdays" | "weekly";

export type ServerMessage =
  | { type: "lists"; waiting: WaitingTask[]; schedules: Schedule[]; problem: string }
  | { type: "started"; task_id: string; text: string; kind: "resumed" | "scheduled" | "run_now"; in_chat: boolean }
  | { type: "status"; running: boolean; connecting: boolean; signing_in: string; settings: Settings }
  | { type: "signin_pending"; id: string; name: string; host: string; sign_in_host: string }
  | { type: "connection_pending"; id: string; host: string; url: string }
  | { type: "step"; line: string }
  | {
      type: "approval";
      id: string;
      tool: string;
      risk: string;
      source: string;
      lines: string[];
      reminder: string[];
      operations: number;
      ops_hash: string;
      seconds_left: number;
      total_seconds: number;
    }
  | { type: "folder_pending"; id: string; path: string }
  | { type: "approval_closed"; id: string; reason: string }
  | {
      type: "result";
      report: string;
      outcome: string;
      exit_code: number;
      reason: string;
      resumable: boolean;
      task_id: string | null;
      private: boolean; // this chat read files or windows: a reply cannot search or browse
      actions: ActionLine[];
      changed: boolean; // Ghost holds undo records for this task
    }
  | { type: "undone"; task_id: string; ok: boolean; lines: string[]; changed: boolean }
  | { type: "notice"; text: string };

export type ClientMessage =
  | { type: "hello"; token: string }
  | { type: "start"; task: string; follow_up: boolean }
  | { type: "answer"; id: string; ops_hash: string; approve: boolean }
  | { type: "stop" }
  | { type: "undo"; task_id: string }
  | { type: "resume"; task_id: string }
  | { type: "delete_task"; task_id: string }
  | { type: "schedule_add"; task: string; kind: ScheduleKind; time: string; date: string; weekday: number }
  | { type: "schedule_set"; id: string; on: boolean }
  | { type: "schedule_delete"; id: string }
  | { type: "schedule_run"; id: string }
  | { type: "folder_add"; path: string }
  | { type: "folder_confirm"; id: string }
  | { type: "folder_remove"; path: string }
  | { type: "connection_add"; target: string; token: string }
  | { type: "connection_confirm"; id: string; token: string }
  | { type: "connection_tick"; service: string; tool: string; version: string; on: boolean }
  | { type: "connection_remove"; service: string }
  | { type: "connection_signin"; service: string }
  | { type: "connection_signin_confirm"; id: string }
  | { type: "connection_signin_cancel" };

type Obj = Record<string, unknown>;

const isObj = (v: unknown): v is Obj => typeof v === "object" && v !== null && !Array.isArray(v);
const isStr = (v: unknown): v is string => typeof v === "string";
const isNum = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const isStrList = (v: unknown): v is string[] => Array.isArray(v) && v.every(isStr);

function isService(v: unknown): v is Service {
  return (
    isObj(v) &&
    [v.id, v.name, v.host, v.about, v.how, v.sign_in_host].every(isStr) &&
    [v.needs_token, v.connected, v.has_token, v.signed_in, v.expired].every((b) => typeof b === "boolean") &&
    typeof v.left_out === "number" &&
    Array.isArray(v.tools) &&
    v.tools.every(
      (t) =>
        isObj(t) &&
        [t.name, t.description, t.claim, t.version].every(isStr) &&
        typeof t.ticked === "boolean" &&
        typeof t.changed === "boolean" &&
        typeof t.cut === "boolean" &&
        typeof t.unusable === "boolean" &&
        isStrList(t.arguments),
    )
  );
}

function isSettings(v: unknown): v is Settings {
  return (
    isObj(v) &&
    isStr(v.version) &&
    isStr(v.agent_model) &&
    isStr(v.vision_model) &&
    isStr(v.llm_host) &&
    isStrList(v.allowed_roots) &&
    isStrList(v.desktop_apps) &&
    typeof v.browser === "boolean" &&
    typeof v.vision === "boolean" &&
    (v.web_search === "off" || v.web_search === "Tavily") &&
    Array.isArray(v.folders) &&
    v.folders.every((f) => isObj(f) && isStr(f.path) && isStr(f.source)) &&
    isStrList(v.folder_notes) &&
    isStrList(v.quick_folders) &&
    Array.isArray(v.services) &&
    v.services.every(isService)
  );
}

function isAction(v: unknown): v is ActionLine {
  return isObj(v) && isNum(v.n) && isStr(v.tool) && isStr(v.args) && isStr(v.status);
}

const isWaiting = (v: unknown): v is WaitingTask => isObj(v) && [v.id, v.task, v.updated, v.reason].every(isStr);

function isSchedule(v: unknown): v is Schedule {
  if (!isObj(v) || ![v.id, v.task, v.when, v.next, v.note].every(isStr) || typeof v.on !== "boolean") return false;
  const r = v.run;
  return r === null || (isObj(r) && [r.at, r.status, r.report].every(isStr) && typeof r.waiting === "boolean");
}

/** The message, or null if the text is not exactly one of the server's messages. */
export function parseServerMessage(text: string): ServerMessage | null {
  let v: unknown;
  try {
    v = JSON.parse(text);
  } catch {
    return null;
  }
  if (!isObj(v)) return null;
  switch (v.type) {
    case "lists":
      return Array.isArray(v.waiting) &&
        v.waiting.every(isWaiting) &&
        Array.isArray(v.schedules) &&
        v.schedules.every(isSchedule) &&
        isStr(v.problem)
        ? { type: "lists", waiting: v.waiting, schedules: v.schedules, problem: v.problem }
        : null;
    case "started":
      return isStr(v.task_id) &&
        isStr(v.text) &&
        (v.kind === "resumed" || v.kind === "scheduled" || v.kind === "run_now") &&
        typeof v.in_chat === "boolean"
        ? { type: "started", task_id: v.task_id, text: v.text, kind: v.kind, in_chat: v.in_chat }
        : null;
    case "status":
      return typeof v.running === "boolean" &&
        typeof v.connecting === "boolean" &&
        isStr(v.signing_in) &&
        isSettings(v.settings)
        ? {
            type: "status",
            running: v.running,
            connecting: v.connecting,
            signing_in: v.signing_in,
            settings: v.settings,
          }
        : null;
    case "signin_pending":
      return isStr(v.id) && isStr(v.name) && isStr(v.host) && isStr(v.sign_in_host)
        ? { type: "signin_pending", id: v.id, name: v.name, host: v.host, sign_in_host: v.sign_in_host }
        : null;
    case "connection_pending":
      return isStr(v.id) && isStr(v.host) && isStr(v.url)
        ? { type: "connection_pending", id: v.id, host: v.host, url: v.url }
        : null;
    case "step":
      return isStr(v.line) ? { type: "step", line: v.line } : null;
    case "approval":
      return isStr(v.id) &&
        isStr(v.tool) &&
        isStr(v.risk) &&
        isStr(v.source) &&
        isStrList(v.lines) &&
        isStrList(v.reminder) &&
        isNum(v.operations) &&
        isStr(v.ops_hash) &&
        isNum(v.seconds_left) &&
        isNum(v.total_seconds)
        ? {
            type: "approval",
            id: v.id,
            tool: v.tool,
            risk: v.risk,
            source: v.source,
            lines: v.lines,
            reminder: v.reminder,
            operations: v.operations,
            ops_hash: v.ops_hash,
            seconds_left: v.seconds_left,
            total_seconds: v.total_seconds,
          }
        : null;
    case "folder_pending":
      return isStr(v.id) && isStr(v.path) ? { type: "folder_pending", id: v.id, path: v.path } : null;
    case "approval_closed":
      return isStr(v.id) && isStr(v.reason)
        ? { type: "approval_closed", id: v.id, reason: v.reason }
        : null;
    case "result":
      return isStr(v.report) &&
        isStr(v.outcome) &&
        isNum(v.exit_code) &&
        isStr(v.reason) &&
        typeof v.resumable === "boolean" &&
        typeof v.private === "boolean" &&
        (v.changed === undefined || typeof v.changed === "boolean") && // the demo's older recordings
        (v.task_id === null || isStr(v.task_id)) &&
        Array.isArray(v.actions) &&
        v.actions.every(isAction)
        ? {
            type: "result",
            report: v.report,
            outcome: v.outcome,
            exit_code: v.exit_code,
            reason: v.reason,
            resumable: v.resumable,
            task_id: v.task_id as string | null,
            private: v.private,
            actions: v.actions as ActionLine[],
            changed: v.changed === true,
          }
        : null;
    case "undone":
      return isStr(v.task_id) && typeof v.ok === "boolean" && isStrList(v.lines) && typeof v.changed === "boolean"
        ? { type: "undone", task_id: v.task_id, ok: v.ok, lines: v.lines, changed: v.changed }
        : null;
    case "notice":
      return isStr(v.text) ? { type: "notice", text: v.text } : null;
    default:
      return null;
  }
}
