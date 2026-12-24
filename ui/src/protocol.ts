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
  web_search: "off" | "Tavily" | "DuckDuckGo";
  folders: Folder[];
  folder_notes: string[];
  quick_folders: string[];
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

export type ServerMessage =
  | { type: "status"; running: boolean; settings: Settings }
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
    }
  | { type: "notice"; text: string };

export type ClientMessage =
  | { type: "hello"; token: string }
  | { type: "start"; task: string; follow_up: boolean }
  | { type: "answer"; id: string; ops_hash: string; approve: boolean }
  | { type: "stop" }
  | { type: "folder_add"; path: string }
  | { type: "folder_confirm"; id: string }
  | { type: "folder_remove"; path: string };

type Obj = Record<string, unknown>;

const isObj = (v: unknown): v is Obj => typeof v === "object" && v !== null && !Array.isArray(v);
const isStr = (v: unknown): v is string => typeof v === "string";
const isNum = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const isStrList = (v: unknown): v is string[] => Array.isArray(v) && v.every(isStr);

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
    (v.web_search === "off" || v.web_search === "Tavily" || v.web_search === "DuckDuckGo") &&
    Array.isArray(v.folders) &&
    v.folders.every((f) => isObj(f) && isStr(f.path) && isStr(f.source)) &&
    isStrList(v.folder_notes) &&
    isStrList(v.quick_folders)
  );
}

function isAction(v: unknown): v is ActionLine {
  return isObj(v) && isNum(v.n) && isStr(v.tool) && isStr(v.args) && isStr(v.status);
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
    case "status":
      return typeof v.running === "boolean" && isSettings(v.settings)
        ? { type: "status", running: v.running, settings: v.settings }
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
          }
        : null;
    case "notice":
      return isStr(v.text) ? { type: "notice", text: v.text } : null;
    default:
      return null;
  }
}
