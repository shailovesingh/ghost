import type { ReactNode } from "react";
import type { Settings } from "../protocol";
import type { Connection } from "../state";
import { Icon } from "./Icon";

// The values come from the running Ghost. The page cannot change them (the server has no message
// for it), so each row says where it is set.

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
  ["No answer within two minutes", "Counts as rejected"],
];

export function SettingsPage({ settings, conn }: { settings: Settings | null; conn: Connection }) {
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
        Read-only here. Change them in Ghost's <code>.env</code> file, then restart <code>ghost ui</code>.
      </p>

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
        <Setting name="Allowed folders" help="Ghost cannot use files anywhere else.">
          {s.allowed_roots.length ? (
            <ul className="paths">
              {s.allowed_roots.map((r) => (
                <li key={r}>
                  <Icon name="folder" />
                  <code>{r}</code>
                </li>
              ))}
            </ul>
          ) : (
            "None"
          )}
        </Setting>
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
