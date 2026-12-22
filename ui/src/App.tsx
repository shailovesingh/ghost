import { useCallback, useEffect, useRef, useState } from "react";
import { ApprovalCard, type OpenApproval } from "./Approval";
import {
  parseServerMessage,
  type ClientMessage,
  type ServerMessage,
  type Settings,
} from "./protocol";

type Result = Extract<ServerMessage, { type: "result" }>;
type Connection = "connecting" | "open" | "closed";

const MAX_TASK = 2000; // the server refuses more
const MAX_STEPS = 2000; // lines kept on screen

const CLOSED_WHY: Record<number, string> = {
  4001: "Another page took over this Ghost session.",
  1012: "Ghost was stopped.",
};

export function App({ token }: { token: string | null }) {
  const [conn, setConn] = useState<Connection>(token ? "connecting" : "closed");
  const [why, setWhy] = useState(
    token ? "" : "No launch token in the address. Open the address that `ghost ui` printed.",
  );
  const [settings, setSettings] = useState<Settings | null>(null);
  const [running, setRunning] = useState(false);
  const [task, setTask] = useState("");
  const [steps, setSteps] = useState<string[]>([]);
  const [approval, setApproval] = useState<OpenApproval | null>(null);
  const [result, setResult] = useState<Result | null>(null);
  const [notice, setNotice] = useState("");
  const socket = useRef<WebSocket | null>(null);
  const stepsEnd = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!token) return;
    const ws = new WebSocket(`ws://${window.location.host}/ws`);
    socket.current = ws;
    ws.onopen = () => {
      ws.send(JSON.stringify({ type: "hello", token } satisfies ClientMessage));
      setConn("open");
    };
    ws.onmessage = (ev) => {
      const msg = typeof ev.data === "string" ? parseServerMessage(ev.data) : null;
      if (msg === null) {
        setWhy("The server sent something unexpected, so the page closed the connection.");
        ws.close();
        return;
      }
      switch (msg.type) {
        case "status":
          setSettings(msg.settings);
          setRunning(msg.running);
          break;
        case "step":
          setSteps((old) => [...old.slice(-(MAX_STEPS - 1)), msg.line]);
          break;
        case "approval":
          setApproval({
            id: msg.id,
            tool: msg.tool,
            risk: msg.risk,
            source: msg.source,
            lines: msg.lines,
            operations: msg.operations,
            opsHash: msg.ops_hash,
            deadline: Date.now() + msg.seconds_left * 1000,
          });
          break;
        case "approval_closed":
          setApproval((open) => (open && open.id === msg.id ? null : open));
          break;
        case "result":
          setResult(msg);
          setApproval(null);
          break;
        case "notice":
          setNotice(msg.text);
          break;
      }
    };
    ws.onclose = (ev) => {
      setConn("closed");
      setRunning(false);
      setApproval(null);
      setWhy((old) => old || CLOSED_WHY[ev.code] || "The connection to Ghost closed.");
    };
    return () => ws.close();
  }, [token]);

  useEffect(() => {
    stepsEnd.current?.scrollIntoView?.({ block: "end" });
  }, [steps]);

  const send = useCallback((msg: ClientMessage) => {
    const ws = socket.current;
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(msg));
  }, []);

  const start = () => {
    setSteps([]);
    setResult(null);
    setNotice("");
    setApproval(null);
    setRunning(true);
    send({ type: "start", task });
  };

  const live = conn === "open";
  const canStart = live && !running && task.trim().length > 0;

  return (
    <main>
      <h1>Ghost</h1>
      {conn === "connecting" && <p>Connecting...</p>}
      {conn === "closed" && (
        <p className="problem" role="alert">
          {why} To continue, open the address that `ghost ui` printed in its console.
        </p>
      )}
      {notice && (
        <p className="problem" role="status">
          {notice}
        </p>
      )}
      {settings && (
        <details className="settings">
          <summary>Settings (read-only)</summary>
          <dl>
            <dt>Model</dt>
            <dd>
              {settings.agent_model} at {settings.llm_host}
            </dd>
            <dt>Folders</dt>
            <dd>{settings.allowed_roots.join(", ") || "none"}</dd>
            <dt>Desktop apps</dt>
            <dd>{settings.desktop_apps.join(", ") || "none"}</dd>
            <dt>Browser</dt>
            <dd>{settings.browser ? "on" : "off"}</dd>
            <dt>Vision</dt>
            <dd>{settings.vision ? `on (${settings.vision_model})` : "off"}</dd>
          </dl>
        </details>
      )}

      <section className="card">
        <label htmlFor="task">What should Ghost do?</label>
        <textarea
          id="task"
          rows={3}
          maxLength={MAX_TASK}
          value={task}
          disabled={running}
          onChange={(e) => setTask(e.target.value)}
        />
        <div className="buttons">
          <button type="button" disabled={!canStart} onClick={start}>
            Start
          </button>
          <button type="button" className="stop" disabled={!live || !running} onClick={() => send({ type: "stop" })}>
            Stop
          </button>
        </div>
        <p className="hint">
          Ghost asks here before it changes anything or reads a file. This page cannot resume a saved
          task: use `ghost resume` in the console.
        </p>
      </section>

      {approval && (
        <ApprovalCard
          key={approval.id}
          approval={approval}
          onAnswer={(approve) =>
            send({ type: "answer", id: approval.id, ops_hash: approval.opsHash, approve })
          }
        />
      )}

      {(steps.length > 0 || running) && (
        <section className="card" aria-label="Steps">
          <h2>{running ? "Working..." : "Steps"}</h2>
          <pre className="steps">{steps.join("\n")}</pre>
          <div ref={stepsEnd} />
        </section>
      )}

      {result && (
        <section className="card result" aria-label="Report">
          <h2>Report</h2>
          <pre className="report">{result.report}</pre>
          {result.resumable && result.task_id && (
            <p className="hint">To continue it, run `ghost resume {result.task_id}` in the console.</p>
          )}
        </section>
      )}
    </main>
  );
}
