// Plain words for tools, risk tiers and states. Fixed text written by Ghost's authors: nothing here
// comes from the model, and the tool's real name and exact lines are always shown beside it.

import type { Phase } from "./state";
import type { IconName } from "./components/Icon";

const TOOLS: Record<string, string> = {
  "fs.list_dir": "List a folder",
  "fs.find_files": "Look for files",
  "fs.file_info": "Check a file's details",
  "fs.read_text": "Read a file",
  "fs.make_dir": "Create a folder",
  "fs.move": "Move or rename an item",
  "fs.move_batch": "Move or rename several items",
  "fs.move_by_rule": "Rename or sort files by a rule",
  "fs.join_files": "Join files into one",
  "fs.write_text": "Create a file",
  "fs.overwrite_text": "Replace a file's text",
  "memory.remember": "Remember a preference",
  "memory.search": "Search earlier tasks",
  "sys.info": "Check this computer",
  "web.search": "Search the web",
  "mcp.tools": "Look at a service's tools",
  "mcp.call": "Use a connected service",
  "browser.open": "Open a web page",
  "browser.follow_link": "Follow a link",
  "browser.read": "Read a web page",
  "browser.fill": "Fill in a field",
  "browser.click": "Click on a web page",
  "desktop.screen_info": "Check the monitors",
  "desktop.list_windows": "List open windows",
  "desktop.ui_tree": "Read a window",
  "desktop.screenshot": "Take a local screenshot",
  "desktop.describe": "Look at a window",
  "desktop.find": "Find something in a window",
  "desktop.focus_window": "Bring a window to the front",
  "desktop.invoke": "Press a button in an app",
  "desktop.click": "Click in an app",
  "desktop.set_value": "Set a value in an app",
  "desktop.type_text": "Type in an app",
};
export const toolTitle = (tool: string): string => (Object.hasOwn(TOOLS, tool) ? TOOLS[tool] : tool);

const TOOL_ICONS: Record<string, IconName> = {
  fs: "folder",
  browser: "globe",
  desktop: "window",
  memory: "bookmark",
  sys: "computer",
  web: "globe",
  mcp: "globe",
};
export const toolIcon = (tool: string): IconName => {
  const family = tool.split(".")[0];
  return Object.hasOwn(TOOL_ICONS, family) ? TOOL_ICONS[family] : "dot";
};

const RISKS: Record<string, { name: string; why: string }> = {
  R1: {
    name: "Reads content",
    why: "What Ghost reads can be private and may leave this computer. The lines above say what is read and where it goes.",
  },
  R2: { name: "Makes a change", why: "Ghost never makes a change without your approval." },
  R3: {
    name: "Hard to undo",
    why: "This may submit or send something, or may not be reversible. Ghost asks every single time.",
  },
};
export const riskWords = (risk: string) =>
  Object.hasOwn(RISKS, risk) ? RISKS[risk] : { name: "Needs approval", why: "Ghost's rules require your approval for this." };

export const PHASES: Record<Phase, { label: string; icon: IconName; tone: "" | "live" | "wait" | "good" | "bad" }> = {
  idle: { label: "Idle", icon: "dot", tone: "" },
  understanding: { label: "Understanding request", icon: "spinner", tone: "live" },
  planning: { label: "Planning next step", icon: "spinner", tone: "live" },
  waiting: { label: "Waiting for approval", icon: "shield", tone: "wait" },
  executing: { label: "Executing", icon: "spinner", tone: "live" },
  stopping: { label: "Stopping", icon: "spinner", tone: "live" },
  completed: { label: "Completed", icon: "check", tone: "good" },
  needs: { label: "Needs you", icon: "alert", tone: "wait" },
  unfinished: { label: "Unfinished", icon: "alert", tone: "bad" },
  failed: { label: "Failed", icon: "cross", tone: "bad" },
  stopped: { label: "Stopped", icon: "stop", tone: "" },
  lost: { label: "Connection lost", icon: "alert", tone: "bad" },
};

export const CLOSED_WORDS: Record<string, string> = {
  approved: "You approved",
  denied: "You rejected",
  "timed out": "No answer in time, so rejected",
  cancelled: "Closed without an answer",
};

export const clock = (at: number): string =>
  new Date(at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

export function duration(ms: number): string {
  const s = Math.max(0, Math.round(ms / 1000));
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${s % 60}s`;
}

/** The last part of a Windows or Linux path. */
export const baseName = (path: string): string => path.split(/[\\/]/).filter(Boolean).at(-1) ?? path;

/** A call's arguments as `name: value` rows, or null to show the raw text. The raw text has every
 * control and bidi character escaped; decoding JSON would bring them back, so any escape other
 * than a plain backslash keeps the raw form. (It is also cut at 160 characters: then no JSON.) */
export function argRows(args: string): [string, string][] | null {
  if (args.replaceAll("\\\\", "").includes("\\")) return null;
  try {
    const v: unknown = JSON.parse(args);
    if (typeof v !== "object" || v === null || Array.isArray(v)) return null;
    return Object.entries(v).map(([k, x]) => [k, typeof x === "string" ? x : JSON.stringify(x)]);
  } catch {
    return null;
  }
}
