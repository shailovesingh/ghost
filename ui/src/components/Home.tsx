import type { ReactNode } from "react";
import type { Settings } from "../protocol";
import { baseName } from "../words";
import { GhostHero } from "./GhostHero";
import { Icon, type IconName } from "./Icon";

interface Idea {
  icon: IconName;
  title: string;
  text: string; // what the card puts in the box; the owner reads it, then presses Start
  off?: string; // why it cannot work with the current settings
}

// Without a connection the settings are not known: the suggestions show, but none can be used.
const UNKNOWN: Settings = {
  version: "",
  agent_model: "",
  vision_model: "",
  llm_host: "",
  allowed_roots: [],
  desktop_apps: [],
  browser: false,
  vision: false,
  web_search: "off",
  folders: [],
  folder_notes: [],
  quick_folders: [],
  services: [],
};

/** Suggestions that fit what this Ghost may really do. */
function ideas(s: Settings): Idea[] {
  const root = s.allowed_roots.find((r) => baseName(r).toLowerCase() === "downloads") ?? s.allowed_roots[0];
  const name = root ? `my ${baseName(root)} folder` : "a folder";
  const noFolder = root ? undefined : "No folders are allowed yet";
  return [
    {
      icon: "folder",
      title: `Organize ${name}`,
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

function IdeaButton({ idea, onPick }: { idea: Idea; onPick: (text: string) => void }) {
  return (
    <button type="button" disabled={!!idea.off} onClick={() => onPick(idea.text)}>
      <Icon name={idea.icon} />
      <span>
        {idea.title}
        {idea.off && <small>{idea.off}</small>}
      </span>
    </button>
  );
}

const greeting = () => {
  const h = new Date().getHours();
  return h < 5 ? "Hello" : h < 12 ? "Good morning" : h < 18 ? "Good afternoon" : "Good evening";
};

export function Home({ settings, connected, onPick, waiting, children }: {
  settings: Settings | null;
  connected: boolean;
  onPick: (text: string) => void;
  waiting: ReactNode; // the tasks that wait for the owner
  children: ReactNode; // the composer
}) {
  const all = ideas(settings ?? UNKNOWN).map((i) => (connected && settings ? i : { ...i, off: "Not connected" }));
  return (
    <div className="home">
      <h1>
        <span>{greeting()}.</span> What can I help you do today?
      </h1>
      <p className="lead">I work on this computer one step at a time, and ask before I read a file or change anything.</p>
      <div className="stage">
        <GhostHero />
        <ul className="bubbles" aria-label="Suggested tasks">
          {all.slice(0, 4).map((idea) => (
            <li key={idea.icon}>
              <IdeaButton idea={idea} onPick={onPick} />
            </li>
          ))}
        </ul>
      </div>
      {children}
      {waiting}
      <ul className="pills" aria-label="More tasks">
        {all.slice(4).map((idea) => (
          <li key={idea.icon}>
            <IdeaButton idea={idea} onPick={onPick} />
          </li>
        ))}
      </ul>
    </div>
  );
}
