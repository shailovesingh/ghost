import { phaseOf, turnsOf, type State } from "../state";
import { PHASES } from "../words";
import { GhostMark } from "./GhostMark";
import { Icon } from "./Icon";

export function Sidebar({ state, open, dark, onSelect, onSettings, onConnections, onSchedules, onWaiting, onDark }: {
  state: State;
  open: boolean;
  dark: boolean;
  onSelect: (id: number | null) => void;
  onSettings: () => void;
  onConnections: () => void;
  onSchedules: () => void;
  onWaiting: () => void;
  onDark: (dark: boolean) => void;
}) {
  const work = state.view === "work";
  return (
    <nav className="sidebar" aria-label="Ghost" inert={!open}>
      <div className="sidebar-inner panel">
        <p className="brand">
          <GhostMark />
          Ghost
        </p>
        <button
          type="button"
          className="nav"
          aria-current={work && state.selected === null ? "page" : undefined}
          onClick={() => onSelect(null)}
        >
          <Icon name="plus" />
          New task
        </button>
        <h2>This session</h2>
        {state.tasks.length === 0 ? (
          <p className="hint">Tasks you give Ghost appear here until you close this page.</p>
        ) : (
          <ul className="task-list">
            {state.tasks.filter((t) => t.id === t.chat).toReversed().map((t) => {
              // one entry for each chat: titled by its first request, with its latest turn's state
              const { label, tone } = PHASES[phaseOf(turnsOf(state.tasks, t.chat).at(-1) ?? t)];
              return (
                <li key={t.id}>
                  <button
                    type="button"
                    className="nav"
                    title={t.text}
                    aria-current={work && state.selected === t.id ? "page" : undefined}
                    onClick={() => onSelect(t.id)}
                  >
                    <span className={`state-dot tone-${tone}`} />
                    <span className="nav-text">{t.text}</span>
                    <span className="sr-only">{label}</span>
                  </button>
                </li>
              );
            })}
          </ul>
        )}
        <div className="sidebar-foot">
          <p className="hint">
            Older tasks: run <code>ghost history</code> in the console.
          </p>
          {(state.waiting.length > 0 || state.view === "waiting") && (
            <button
              type="button"
              className="nav"
              aria-current={state.view === "waiting" ? "page" : undefined}
              onClick={onWaiting}
            >
              <Icon name="bookmark" />
              Waiting for you
              <span className="count">{state.waiting.length}</span>
            </button>
          )}
          <button
            type="button"
            className="nav"
            aria-current={state.view === "schedules" ? "page" : undefined}
            onClick={onSchedules}
          >
            <Icon name="clock" />
            Schedules
          </button>
          <button
            type="button"
            className="nav"
            aria-current={state.view === "connections" ? "page" : undefined}
            onClick={onConnections}
          >
            <Icon name="globe" />
            Connections
          </button>
          <button type="button" className="nav" aria-current={state.view === "settings" ? "page" : undefined} onClick={onSettings}>
            <Icon name="gear" />
            Settings
          </button>
          <button type="button" role="switch" aria-checked={dark} className="nav" onClick={() => onDark(!dark)}>
            <Icon name="moon" />
            Dark mode
            <span className="switch" />
          </button>
          <p className="link-state">
            <span className={`state-dot tone-${state.conn === "open" ? "good" : state.conn === "closed" ? "bad" : "live"}`} />
            {state.conn === "open" ? "Connected on this computer" : state.conn === "closed" ? "Not connected" : "Connecting"}
          </p>
        </div>
      </div>
    </nav>
  );
}
