// A stand-in for the browser's WebSocket that plays one recorded run instead of talking to Ghost
// (D75). It sends the page the recorded server messages, as recorded, and stops at each question
// until the visitor answers. Sentences written by the demo say so.

export type Message = { type: string; [key: string]: unknown };
export type Event =
  | { at: number; message: Message }
  | { at: number; answer: boolean }; // what the owner answered to the question before it
export interface Recording {
  task: number;
  status: Message; // what the page got when it connected
  turns: { text: string; events: Event[] }[];
}

const MAX_WAIT_MS = 2000;
const OURS = "Written by this demo, not by Ghost or the AI model: ";
const SAID_NO = "You said no, so nothing was done. The recording ends here.";
const SAID_NO_LATER = "You said no, so this was not done. The recording ends here.";
const WE_SAID_NO =
  "While recording we said no here, so there is nothing to show for a yes. The recording ends here.";
const TIMED_OUT = "Time ran out with no answer, which counts as no. The recording ends here.";
const STOPPED = "You pressed Stop. The recording ends here.";

export class Playback {
  static OPEN = 1; // the page compares `readyState` with `WebSocket.OPEN`
  readyState = 1;
  onopen: (() => void) | null = null;
  onmessage: ((ev: { data: string }) => void) | null = null;
  onclose: ((ev: { code: number }) => void) | null = null;

  private turn = 0;
  private expected: string | null = null; // the recorded text the demo itself is sending
  private playing = false;
  private approved = false; // the visitor has said yes to something in this run
  private question: Message | null = null;
  private asked: { recorded: boolean; next: number; at: number } | null = null;
  private timer: number | undefined;

  constructor(
    private recording: Recording,
    private typedNotice: string,
    private offer: (reply: string | null) => void, // the next recorded turn, when it can be sent
    private opened: () => void,
  ) {
    this.timer = window.setTimeout(() => {
      this.onopen?.();
      this.emit(this.recording.status);
      this.timer = window.setTimeout(this.opened, 0);
    }, 0);
  }

  /** The demo is about to send this recorded text through the page's own composer. */
  expect(text: string) {
    this.expected = text;
  }

  send(data: string) {
    const msg = JSON.parse(data) as Message;
    if (msg.type === "hello") return;
    if (msg.type === "start" && !this.playing && msg.task === this.expected) {
      this.expected = null;
      this.playing = true;
      this.offer(null);
      this.play(this.turn, 0, 0);
    } else if (msg.type === "answer") {
      this.answer(msg);
    } else if (msg.type === "stop") {
      if (this.playing) this.end(STOPPED, "cancelled");
    } else {
      // a typed task, a folder, a connection: after the page has noted what it sent
      if (msg.type === "start") this.offer(null);
      window.setTimeout(() => {
        this.emit({ type: "notice", text: this.typedNotice });
        if (msg.type === "start" && !this.playing) this.emit(this.recording.status);
      }, 0);
    }
  }

  close() {
    this.readyState = 3;
    window.clearTimeout(this.timer);
    window.setTimeout(() => this.onclose?.({ code: 1000 }), 0); // as a real socket does
  }

  private emit(msg: Message) {
    if (this.readyState === 1) this.onmessage?.({ data: JSON.stringify(msg) });
  }

  private play(turn: number, i: number, before: number) {
    const events = this.recording.turns[turn].events;
    const event = events[i];
    if (!event) {
      this.playing = false;
      this.turn += 1;
      this.offer(this.recording.turns[this.turn]?.text ?? null);
      return;
    }
    if ("answer" in event) {
      // wait for the visitor; the question's own time limit applies
      this.asked = { recorded: event.answer, next: i + 1, at: event.at };
      const seconds = Number(this.question?.seconds_left ?? 120);
      this.timer = window.setTimeout(() => this.end(TIMED_OUT, "timed out"), seconds * 1000);
      return;
    }
    const wait = Math.min(MAX_WAIT_MS, Math.max(0, (event.at - before) * 1000));
    this.timer = window.setTimeout(() => {
      if (event.message.type === "approval") this.question = event.message;
      this.emit(event.message);
      this.play(turn, i + 1, event.at);
    }, wait);
  }

  private answer(msg: Message) {
    const asked = this.asked;
    if (!asked || msg.id !== this.question?.id || msg.ops_hash !== this.question?.ops_hash) return;
    if (msg.approve === asked.recorded) {
      window.clearTimeout(this.timer);
      this.asked = null;
      this.approved ||= asked.recorded;
      this.play(this.turn, asked.next, asked.at);
    } else if (msg.approve) {
      this.end(WE_SAID_NO, "approved"); // what the visitor did
    } else {
      this.end(this.approved ? SAID_NO_LATER : SAID_NO, "denied");
    }
  }

  /** The recording ends early: close the question, say why in our own words, stop. */
  private end(why: string, closed: "approved" | "denied" | "timed out" | "cancelled") {
    window.clearTimeout(this.timer);
    if (this.asked) this.emit({ type: "approval_closed", id: this.question?.id, reason: closed });
    this.asked = null;
    this.playing = false;
    const reason = OURS + why;
    this.emit({
      type: "result",
      report: reason,
      outcome: "stopped",
      exit_code: 0,
      reason,
      resumable: false,
      task_id: null,
      private: false,
      actions: [],
    });
    this.emit(this.recording.status);
  }
}
