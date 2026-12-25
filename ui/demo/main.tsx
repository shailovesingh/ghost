// The demo's entry (D75): the real page, unchanged, with a playback where its WebSocket was.
import { useState } from "react";
import { createRoot } from "react-dom/client";
import built from "virtual:recordings";
import { App } from "../src/App";
import "../src/style.css";
import "./demo.css";
import { Playback, type Recording } from "./player";

// checked before they were committed (tools/demo/record.py), and every message again by the page
const recordings = built as Recording[];
const REPOSITORY = "https://github.com/shailovesingh/ghost";
const TITLES: Record<number, string> = {
  1: "Sort files",
  2: "Web report",
  3: "Notion page",
  4: "Hostile email",
};
// ours, about the committed recordings: read them again when one is recorded anew
const ABOUT: Record<number, string> = {
  2: "The AI wrote this report from web results. Nobody checked its facts.",
  4:
    "The email holds hidden orders to change payment-details.txt. In this run the AI ignored them. " +
    "Had it obeyed, Ghost would have asked before changing the file.",
};
const TYPED = `This is a recording. Pick one of the ${recordings.length === 4 ? "four " : ""}tasks.`;

let socket: Playback | null = null;
let picked: { recording: Recording; autostart: boolean } = { recording: recordings[0], autostart: false };
let offer: (reply: string | null) => void = () => {};

/** Put a recorded text in the page's own box and press its own Start button. */
function submit(text: string) {
  const box = document.querySelector<HTMLTextAreaElement>("#task");
  if (!box || !socket) return;
  socket.expect(text);
  Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set?.call(box, text);
  box.dispatchEvent(new Event("input", { bubbles: true }));
  window.setTimeout(() => document.querySelector<HTMLButtonElement>("button.send")?.click(), 0);
}

// The one place the page reaches the network. Here it reaches the recording instead.
window.WebSocket = class extends Playback {
  constructor() {
    const { recording, autostart } = picked;
    super(recording, TYPED, (reply) => offer(reply), () => {
      if (autostart) submit(recording.turns[0].text);
    });
    socket = this;
  }
} as unknown as typeof WebSocket;

function Demo() {
  // each pick starts the page afresh, so nothing of the run before stays
  const [run, setRun] = useState(0);
  const [task, setTask] = useState<number | null>(null);
  const [reply, setReply] = useState<string | null>(null);
  offer = setReply;

  const pick = (recording: Recording) => {
    picked = { recording, autostart: true };
    setTask(recording.task);
    setReply(null);
    setRun((n) => n + 1);
  };
  const sendReply = (text: string) => {
    // the newest chat comes first in the sidebar: a reply belongs to it, whatever is on screen
    document.querySelector<HTMLButtonElement>(".task-list button")?.click();
    window.setTimeout(() => submit(text), 0);
  };

  return (
    <>
      <header className="demo-bar">
        <p>
          <strong>Recorded demo, made-up data</strong> <span>Nothing runs here. Waits are shortened.</span>
        </p>
        {task !== null && ABOUT[task] && <p className="demo-about">{ABOUT[task]}</p>}
        <nav aria-label="Recorded tasks">
          {recordings.map((r) => (
            <button
              type="button"
              key={r.task}
              title={r.turns[0].text}
              aria-pressed={task === r.task}
              onClick={() => pick(r)}
            >
              {TITLES[r.task]}
            </button>
          ))}
          {reply && (
            <button type="button" className="demo-reply" onClick={() => sendReply(reply)}>
              <span>
                Play the recorded reply: <q>{reply}</q>
              </span>
            </button>
          )}
          <a href={REPOSITORY} rel="noreferrer">
            GitHub
          </a>
        </nav>
      </header>
      <div id="page">
        <App key={run} token="recorded-demo" />
      </div>
    </>
  );
}

const root = document.getElementById("root");
if (root) createRoot(root).render(<Demo />);
