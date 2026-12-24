import { useEffect, useRef } from "react";
import type { Settings } from "../protocol";
import type { Phase } from "../state";
import { baseName } from "../words";
import { Icon } from "./Icon";

const MAX_TASK = 2000; // the server refuses more

export interface ComposerProps {
  draft: string;
  setDraft: (text: string) => void;
  live: boolean; // connected
  running: boolean;
  phase: Phase; // of the running task
  settings: Settings | null;
  replyTo: string | null; // the task a reply would continue
  onStart: () => void;
  onStop: () => void;
  onReview: () => void; // show the open question
  onSettings: () => void;
}

export function Composer(p: ComposerProps) {
  const box = useRef<HTMLTextAreaElement | null>(null);
  useEffect(() => box.current?.focus(), []);
  const canStart = p.live && !p.running && p.draft.trim().length > 0;
  const roots = p.settings?.allowed_roots ?? [];

  return (
    <div className={`composer${p.phase === "waiting" ? " composer-waiting" : ""}`}>
      {p.phase === "waiting" && (
        <div className="composer-notice">
          <Icon name="shield" />
          <span>Ghost is paused until you answer its request.</span>
          <button type="button" className="link" onClick={p.onReview}>
            Review request
          </button>
        </div>
      )}
      <label htmlFor="task" className="sr-only">
        What should Ghost do?
      </label>
      <textarea
        ref={box}
        id="task"
        rows={2}
        maxLength={MAX_TASK}
        value={p.draft}
        placeholder={p.replyTo === null ? "Tell Ghost what to do..." : "Reply to continue"}
        aria-describedby="task-keys"
        onChange={(e) => p.setDraft(e.target.value)}
        onKeyDown={(e) => {
          if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing) return;
          e.preventDefault();
          if (canStart) p.onStart();
        }}
      />
      <div className="composer-bar">
        {p.settings && (
          <button type="button" className="scope" title={roots.join("\n")} onClick={p.onSettings}>
            <Icon name="folder" />
            <span>
              {roots.length === 0 ? "No folders allowed" : baseName(roots[0])}
              {roots.length > 1 && ` and ${roots.length - 1} more`}
            </span>
          </button>
        )}
        <span id="task-keys" className="hint">
          {p.draft.length > MAX_TASK - 200 ? (
            `${MAX_TASK - p.draft.length} characters left`
          ) : p.running ? (
            "You can write the next task meanwhile"
          ) : (
            <>
              <kbd>Enter</kbd> to send, <kbd>Shift Enter</kbd> for a new line
            </>
          )}
        </span>
        {p.running ? (
          <button type="button" className="stop" disabled={!p.live || p.phase === "stopping"} onClick={p.onStop}>
            <Icon name="stop" />
            Stop
          </button>
        ) : (
          <button type="button" className="send" aria-label="Start" title="Start" disabled={!canStart} onClick={p.onStart}>
            <Icon name="arrowUp" />
          </button>
        )}
      </div>
    </div>
  );
}
