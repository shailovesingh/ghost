import type { ReactNode } from "react";
import type { Settings } from "../protocol";
import { baseName } from "../words";
import { GhostMark } from "./GhostMark";
import { Icon, type IconName } from "./Icon";

interface Idea {
  icon: IconName;
  title: string;
  text: string; // what the card puts in the box; the owner reads it, then presses Start
  off?: string; // why it cannot work with the current settings
}

/** Suggestions that fit what this Ghost may really do. */
function ideas(s: Settings): Idea[] {
  const root = s.allowed_roots.find((r) => baseName(r).toLowerCase() === "downloads") ?? s.allowed_roots[0];
  const name = root ? baseName(root) : "a folder";
  const noFolder = root ? undefined : "No folders are allowed yet";
  return [
    {
      icon: "folder",
      title: `Organize my ${name} folder`,
      text: `Sort the files in ${root} into subfolders by type.`,
      off: noFolder,
    },
    {
      icon: "search",
      title: "Find a particular file",
      text: `Look in ${root} and find the file named `,
      off: noFolder,
    },
    {
      icon: "tidy",
      title: "Help me clean up my workspace",
      text: `List what is in ${root} and tell me what looks like clutter. Do not move anything yet.`,
      off: noFolder,
    },
    {
      icon: "computer",
      title: "Check this computer",
      text: "How much free disk space do I have, and which monitors are connected?",
    },
    {
      icon: "window",
      title: "Work in a desktop app",
      text: `In the ${s.desktop_apps[0]} window that is already open, `,
      off: s.desktop_apps.length ? undefined : "No desktop apps are allowed",
    },
    {
      icon: "globe",
      title: "Look something up on the web",
      text: "Open https:// and tell me ",
      off: s.browser ? undefined : "Browser access is off",
    },
  ];
}

export function Home({ settings, onPick, children }: {
  settings: Settings | null;
  onPick: (text: string) => void;
  children: ReactNode; // the composer
}) {
  return (
    <div className="home">
      <GhostMark size="large" />
      <h1>What can I help you do today?</h1>
      <p className="lead">
        Ghost carries out tasks on this computer, one step at a time. It asks before it reads a file or
        changes anything.
      </p>
      {children}
      {settings && (
        <ul className="ideas" aria-label="Suggested tasks">
          {ideas(settings).map((idea) => (
            <li key={idea.icon}>
              <button type="button" disabled={!!idea.off} onClick={() => onPick(idea.text)}>
                <Icon name={idea.icon} />
                <span>
                  {idea.title}
                  {idea.off && <small>{idea.off}</small>}
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
