import type { Settings } from "../protocol";
import { phaseOf, type Task } from "../state";
import { Icon, type IconName } from "./Icon";

/** The right-hand column while no task is open: only what this Ghost really has and really did. */
export function Overview({ settings, tasks, onSettings }: { settings: Settings | null; tasks: Task[]; onSettings: () => void }) {
  const items = tasks.flatMap((t) => t.items);
  const completed = tasks.filter((t) => phaseOf(t) === "completed").length;
  const share = tasks.length ? Math.round((completed / tasks.length) * 100) : 0;
  const s = settings;
  const tools: [IconName, string, string, boolean][] = s
    ? [
        ["folder", "Files", s.allowed_roots.length === 1 ? "1 folder" : `${s.allowed_roots.length} folders`, s.allowed_roots.length > 0],
        ["window", "Apps", s.desktop_apps.length ? `${s.desktop_apps.length} allowed` : "Off", s.desktop_apps.length > 0],
        ["globe", "Browser", s.browser ? "On" : "Off", s.browser],
        ["eye", "Vision", s.vision ? "On" : "Off", s.vision],
        ["globe", "Web search", s.web_search === "off" ? "Off" : s.web_search, s.web_search !== "off"],
      ]
    : [];
  return (
    <>
      <section className="panel widget" aria-labelledby="w-tools">
        <header>
          <h2 id="w-tools">What Ghost can use</h2>
          <button type="button" className="text-button" onClick={onSettings}>
            View all
          </button>
        </header>
        <ul className="tiles">
          {tools.map(([icon, name, state, on]) => (
            <li key={name} className={on ? "tile-on" : undefined}>
              <span className="tile">
                <Icon name={icon} />
              </span>
              {name}
              <small>{state}</small>
            </li>
          ))}
        </ul>
      </section>
      <section className="panel widget" aria-labelledby="w-rules">
        <header>
          <h2 id="w-rules">You stay in control</h2>
        </header>
        <ul className="rules">
          <li><Icon name="shield" />Reading a file<span>Asks you</span></li>
          <li><Icon name="shield" />Making a change<span>Asks you</span></li>
          <li><Icon name="cross" />Shell commands<span>Blocked</span></li>
        </ul>
      </section>
      <section className="panel widget" aria-labelledby="w-session">
        <header>
          <h2 id="w-session">This session</h2>
        </header>
        <div className="session">
          <svg className="ring" viewBox="0 0 100 100" role="img" aria-label={`${completed} of ${tasks.length} tasks completed`}>
            <circle cx="50" cy="50" r="43" />
            {share > 0 && <circle className="ring-value" cx="50" cy="50" r="43" pathLength="100" strokeDasharray={`${share} 100`} />}
            <text x="50" y="51">{tasks.length ? `${share}%` : "-"}</text>
          </svg>
          <dl>
            <div><dt>Tasks completed</dt><dd>{completed} of {tasks.length}</dd></div>
            <div><dt>Steps done</dt><dd>{items.filter((i) => i.kind === "step" && i.state === "ok").length}</dd></div>
            <div><dt>Approvals given</dt><dd>{items.filter((i) => i.kind === "approval" && i.closed === "approved").length}</dd></div>
          </dl>
        </div>
      </section>
    </>
  );
}
