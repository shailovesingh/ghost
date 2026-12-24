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

export function Home({ settings, onPick, children }: {
  settings: Settings | null;
  onPick: (text: string) => void;
  children: ReactNode; // the composer
}) {
  const all = settings ? ideas(settings) : [];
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
