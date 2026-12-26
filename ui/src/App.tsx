import { useEffect, useState } from "react";
import { Activity } from "./components/Activity";
import { Composer } from "./components/Composer";
import { ConnectionsPage } from "./components/ConnectionsPage";
import { Conversation } from "./components/Conversation";
import { Home } from "./components/Home";
import { Icon } from "./components/Icon";
import { Overview } from "./components/Overview";
import { SchedulesPage, Waiting } from "./components/SchedulesPage";
import { SettingsPage } from "./components/SettingsPage";
import { Sidebar } from "./components/Sidebar";
import { activeTask, newestChat, phaseOf, turnsOf } from "./state";
import { useGhost } from "./useGhost";
import { PHASES } from "./words";

const MAX_TOLD = 5; // the server's MAX_TURNS (D68)

/** Whether a media query matches, kept up to date. */
function useMedia(query: string): boolean {
  const [wide, setWide] = useState(() => window.matchMedia(query).matches);
  useEffect(() => {
    const m = window.matchMedia(query);
    const update = () => setWide(m.matches);
    m.addEventListener("change", update);
    return () => m.removeEventListener("change", update);
  }, [query]);
  return wide;
}

export function App({ token }: { token: string | null }) {
  const { state, dispatch, start, stop, undo, answer, folders, connections, saved } = useGhost(token);
  const [draft, setDraft] = useState("");
  // null: not chosen by the owner, so it follows the window's width
  const [sidebarChoice, setSidebar] = useState<boolean | null>(null);
  const [activityChoice, setActivity] = useState<boolean | null>(null);
  const roomForSidebar = useMedia("(min-width: 860px)");
  const roomForBoth = useMedia("(min-width: 1160px)");
  // the system's theme until the owner picks one (kept until the page closes)
  const systemDark = useMedia("(prefers-color-scheme: dark)");
  const [darkChoice, setDark] = useState<boolean | null>(null);
  const dark = darkChoice ?? systemDark;

  const active = activeTask(state);
  const turns = turnsOf(state.tasks, state.selected);
  const task = turns.at(-1) ?? null; // the chat's latest turn
  const shown = task ?? active;
  const sidebar = sidebarChoice ?? roomForSidebar;
  const activity = activityChoice ?? (roomForBoth && state.view === "work");
  const phase = phaseOf(active);
  const status = PHASES[phaseOf(state.view === "work" ? shown : active)];

  useEffect(() => {
    document.title = phase === "waiting" ? "Approval needed - Ghost" : active ? "Working - Ghost" : "Ghost";
  }, [phase, active]);

  useEffect(() => {
    document.documentElement.dataset.theme = dark ? "dark" : "light";
  }, [dark]);

  /** On a small window the sidebar lies over the page: close it once something was chosen. */
  const leaveSidebar = () => {
    if (!roomForSidebar) setSidebar(null);
  };
  const openSettings = () => {
    dispatch({ type: "settings" });
    leaveSidebar();
  };
  const openConnections = () => {
    dispatch({ type: "connections" });
    leaveSidebar();
  };
  const openWaiting = () => {
    dispatch({ type: "waiting" });
    leaveSidebar();
  };
  const openSchedules = () => {
    dispatch({ type: "schedules" });
    leaveSidebar();
  };
  const idle = state.conn === "open" && !state.running;
  const select = (id: number | null) => {
    dispatch({ type: "select", id });
    leaveSidebar();
  };

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        if (!roomForSidebar) setSidebar(null);
        if (!roomForBoth) setActivity(null);
        return;
      }
      if (!(e.ctrlKey || e.metaKey) || e.altKey || e.shiftKey) return;
      if (e.key === "b") setSidebar(!sidebar);
      else if (e.key === ".") setActivity(!activity);
      else if (e.key === ",") openSettings();
      else if (e.key === "k") select(null);
      else return;
      e.preventDefault();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  // A reply continues the newest chat, and only while that one is on screen: the server's record
  // is of that chat alone, and holds the turns that ended with a result. Anything else is a new
  // chat. This one value decides both what is sent (`follow_up`) and where the page puts it.
  const answeredTurn =
    state.view === "work" && task !== null && task.chat === newestChat(state.tasks)
      ? turns.findLast((t) => t.result !== null)
      : undefined;
  const replyTo = answeredTurn ?? null;
  const told = turns.filter((t) => t.result !== null).length;

  const composer = (
    <Composer
      draft={draft}
      setDraft={setDraft}
      live={state.conn === "open"}
      running={state.running}
      phase={phase}
      settings={state.settings}
      replyTo={replyTo?.text ?? null}
      onStart={() => {
        start(draft, replyTo !== null);
        setDraft("");
      }}
      onStop={stop}
      onReview={() => {
        if (active) select(active.chat);
        document.querySelector(".approval")?.scrollIntoView({ block: "nearest" });
      }}
      onSettings={openSettings}
    />
  );
  const title =
    { settings: "Settings", connections: "Connections", schedules: "Schedules", waiting: "Waiting for you", work: task?.text ?? "New task" }[state.view];

  return (
    <div className={`app${sidebar ? " with-sidebar" : ""}${activity ? " with-activity" : ""}`}>
      <Sidebar state={state} open={sidebar} dark={dark} onDark={setDark} onSelect={select} onSettings={openSettings} onConnections={openConnections} onSchedules={openSchedules} onWaiting={openWaiting} />
      <div className="main panel">
        <header className="topbar">
          <button
            type="button"
            className="icon-button"
            aria-label="Sidebar"
            aria-expanded={sidebar}
            title="Sidebar (Ctrl+B)"
            onClick={() => setSidebar(!sidebar)}
          >
            <Icon name="panelLeft" />
          </button>
          <p className="topbar-title">{title}</p>
          <p className={`status tone-${status.tone}`} role="status">
            <Icon name={status.icon} />
            {status.label}
          </p>
          <button
            type="button"
            className="icon-button"
            aria-label="Activity"
            aria-expanded={activity}
            title="Activity (Ctrl+.)"
            onClick={() => setActivity(!activity)}
          >
            <Icon name="panelRight" />
          </button>
        </header>
        {state.conn === "closed" && (
          <p className="problem" role="alert">
            <span>
              <strong>This page is not connected to Ghost.</strong> {state.why} To reconnect, copy the whole address
              that `ghost ui` printed in its console, including the part after #, or run `ghost ui` again.
            </span>
          </p>
        )}
        {state.notice && state.conn !== "closed" && (
          <p className="problem" role="alert">
            {state.notice}
            <button type="button" className="icon-button" aria-label="Dismiss" onClick={() => dispatch({ type: "dismiss" })}>
              <Icon name="cross" />
            </button>
          </p>
        )}
        <main className="scroll">
          {state.view === "settings" ? (
            <SettingsPage
              settings={state.settings}
              conn={state.conn}
              running={state.running}
              pending={state.pendingFolder}
              folders={folders}
              onCancel={() => dispatch({ type: "forgetFolder" })}
            />
          ) : state.view === "connections" ? (
            <ConnectionsPage
              settings={state.settings}
              conn={state.conn}
              running={state.running}
              connecting={state.connecting}
              pending={state.pendingServer}
              actions={connections}
              onCancel={() => dispatch({ type: "forgetServer" })}
              signingIn={state.signingIn}
              pendingSignin={state.pendingSignin}
              onSigninCancel={() => dispatch({ type: "forgetSignin" })}
            />
          ) : state.view === "waiting" ? (
            <Waiting
              tasks={state.waiting}
              onResume={idle ? saved.resume : null}
              onDelete={state.conn === "open" ? saved.forget : null}
            />
          ) : state.view === "schedules" ? (
            <SchedulesPage
              schedules={state.schedules}
              problem={state.scheduleProblem}
              live={state.conn === "open"}
              running={state.running}
              actions={saved}
            />
          ) : task ? (
            <Conversation
              key={task.chat}
              turns={turns}
              onAnswer={answer}
              onUndo={idle ? (id, t) => undo(id, `Undo: ${t.text}`, t.chat) : null}
              resumable={{ ids: state.waiting.map((w) => w.id), onResume: idle ? saved.resume : null }}
            />
          ) : (
            <Home
              settings={state.settings}
              connected={state.conn === "open"}
              onPick={(text) => {
                setDraft(text);
                document.getElementById("task")?.focus();
              }}
            >
              {composer}
            </Home>
          )}
        </main>
        {/* wherever the owner is, Stop stays in reach while a task runs */}
        {(state.view === "work" ? task !== null : state.running) && (
          <div className="dock">
            {composer}
            {replyTo ? (
              <p className="hint reply-hint">
                <span>
                  Continues: <q>{replyTo.text.length > 80 ? `${replyTo.text.slice(0, 80)}...` : replyTo.text}</q>
                  {told > MAX_TOLD && ` Ghost is told about the last ${MAX_TOLD} turns only.`}
                  {replyTo.result?.private &&
                    " This chat has read files or windows, so a reply cannot search or browse."}
                </span>
                <button type="button" className="link" onClick={() => select(null)}>
                  New chat
                </button>
              </p>
            ) : (
              <p className="hint">
                {turns.length && task?.chat !== newestChat(state.tasks)
                  ? "Ghost remembers only the newest chat: this starts a new one, without this chat."
                  : "This starts a new chat, without the tasks before it."}
              </p>
            )}
          </div>
        )}
      </div>
      <Activity
        task={shown}
        open={activity}
        onClose={() => setActivity(false)}
        overview={<Overview settings={state.settings} tasks={state.tasks} onSettings={openSettings} />}
      />
      <button
        type="button"
        className="scrim"
        aria-label="Close panels"
        tabIndex={-1}
        onClick={() => {
          setSidebar(null);
          setActivity(null);
        }}
      />
    </div>
  );
}
