import { useState, type ReactNode } from "react";
import type { Settings } from "../protocol";
import type { Connection } from "../state";
import { Icon } from "./Icon";

// The values come from the running Ghost. The page can change one thing only, the folders (the
// server has no message for anything else), so each other row says where it is set.

function Group({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="group" aria-label={title}>
      <h2>{title}</h2>
      <dl>{children}</dl>
    </section>
  );
}

function Setting({ name, help, children }: { name: string; help?: ReactNode; children: ReactNode }) {
  return (
    <div className="setting">
      <dt>
        {name}
        {help && <small>{help}</small>}
      </dt>
      <dd>{children}</dd>
    </div>
  );
}

const Badge = ({ on, children }: { on: boolean; children: ReactNode }) => (
  <span className={`badge ${on ? "badge-on" : ""}`}>{children}</span>
);

const PROVIDERS: Record<string, string> = { "api.groq.com": "Groq" };

const RULES: [string, string][] = [
  ["List folders, check file details and system information", "Automatic, recorded"],
  ["Read a file or a window, or open a web page", "Asks you"],
  ["Create, move, rename or type", "Asks you"],
  ["Click on a web page, or anything hard to undo", "Asks you every time"],
  ["Run shell commands, leave the allowed folders or use passwords", "Blocked"],
  ["No answer within two minutes (ten for a long text)", "Counts as rejected"],
];

interface FolderActions {
  add: (path: string) => void;
  confirm: (id: string) => void;
  remove: (path: string) => void;
}

interface Props {
  settings: Settings | null;
  conn: Connection;
  running: boolean;
  pending: { id: string; path: string } | null;
  folders: FolderActions;
  onCancel: () => void;
}

/** The only thing this page can change. Adding takes two steps: the server answers with the real
 * folder, and nothing changes until that is confirmed. */
function Folders({ settings: s, conn, running, pending, folders, onCancel }: Props & { settings: Settings }) {
  const [path, setPath] = useState("");
  const off = running || conn !== "open";
  return (
    <section className="group folders" aria-label="Folders">
      <h2>Allowed folders</h2>
      <p className="hint">
        Ghost cannot use files anywhere else. It can list these folders without asking; reading and changing files is
        asked.{running && " They can be changed when the task has ended."}
      </p>
      {s.folders.length ? (
        <ul className="paths">
          {s.folders.map((f) => (
            <li key={f.path}>
              <Icon name="folder" />
              <code>{f.path}</code>
              {f.source === "env" ? (
                <span className="badge">from .env</span>
              ) : (
                <button type="button" className="text-button" disabled={off} onClick={() => folders.remove(f.path)}>
                  Remove
                </button>
              )}
            </li>
          ))}
        </ul>
      ) : (
        <p>None</p>
      )}
      {s.folder_notes.map((note) => (
        <p className="hint" key={note}>
          {note}
        </p>
      ))}
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (path.trim()) folders.add(path.trim());
        }}
      >
        {s.quick_folders.map((name) => (
          <button type="button" className="quiet" key={name} disabled={off} onClick={() => folders.add(name)}>
            {name[0].toUpperCase() + name.slice(1)}
          </button>
        ))}
        <input
          aria-label="Folder path"
          placeholder="Full path of a folder"
          value={path}
          maxLength={1024}
          onChange={(e) => setPath(e.target.value)}
        />
        <button type="submit" className="quiet" disabled={off || !path.trim()}>
          Add folder
        </button>
      </form>
      {pending && (
        <div className="confirm" role="group" aria-label="Confirm the folder">
          <p>
            Let Ghost use this folder? <code>{pending.path}</code>
          </p>
          <button
            type="button"
            className="quiet"
            disabled={off}
            onClick={() => {
              folders.confirm(pending.id);
              setPath("");
            }}
          >
            Yes, add it
          </button>
          <button type="button" className="quiet" onClick={onCancel}>
            Cancel
          </button>
        </div>
      )}
    </section>
  );
}

export function SettingsPage(props: Props) {
  const { settings, conn } = props;
  if (!settings) {
    return (
      <div className="settings">
        <h1>Settings</h1>
        <p className="lead">{conn === "closed" ? "Ghost is not connected, so its settings are not known." : "Connecting to Ghost..."}</p>
      </div>
    );
  }
  const s = settings;
  const provider = Object.hasOwn(PROVIDERS, s.llm_host) ? `${PROVIDERS[s.llm_host]} (${s.llm_host})` : s.llm_host;
  return (
    <div className="settings">
      <h1>Settings</h1>
      <p className="lead">
        You can add and remove folders here. Everything else is read-only: change it in Ghost's <code>.env</code>{" "}
        file, then restart <code>ghost ui</code>.
      </p>

      <Folders {...props} settings={s} />

      <Group title="AI model">
        <Setting name="Model" help="Decides the steps. Text only.">
          <code>{s.agent_model}</code>
        </Setting>
        <Setting name="Provider" help="Contacted when a task runs. This page does not test the connection.">
          {provider}
        </Setting>
        <Setting name="This page" help="The link between this page and Ghost on your computer.">
          <Badge on={conn === "open"}>{conn === "open" ? "Connected" : "Not connected"}</Badge>
        </Setting>
      </Group>

      <Group title="Workspace">
        <Setting name="Ghost version">{s.version}</Setting>
      </Group>

      <Group title="Computer capabilities">
        <Setting name="Desktop apps" help={<>Apps Ghost may read and type in: <code>GHOST_DESKTOP_APPS</code></>}>
          {s.desktop_apps.length ? s.desktop_apps.join(", ") : <Badge on={false}>None</Badge>}
        </Setting>
        <Setting name="Browser" help={<>Ghost's own separate browser, never yours: <code>GHOST_BROWSER</code></>}>
          <Badge on={s.browser}>{s.browser ? "On" : "Off"}</Badge>
        </Setting>
        <Setting name="Vision" help={<>Sends a picture of one window to a vision model: <code>GHOST_VISION</code></>}>
          <Badge on={s.vision}>{s.vision ? "On" : "Off"}</Badge>
          {s.vision && <code>{s.vision_model}</code>}
        </Setting>
        <Setting name="Web search" help={<>Asked once per task, at most 5 searches; needs a Tavily key: <code>GHOST_TAVILY_API_KEY</code></>}>
          <Badge on={s.web_search !== "off"}>{s.web_search === "off" ? "Off" : s.web_search}</Badge>
        </Setting>
      </Group>

      <Group title="Privacy and permissions">
        {RULES.map(([what, rule]) => (
          <Setting key={what} name={what}>
            {rule}
          </Setting>
        ))}
      </Group>
      <p className="hint">These rules are built into Ghost. No setting and no AI model can turn them off.</p>
    </div>
  );
}
