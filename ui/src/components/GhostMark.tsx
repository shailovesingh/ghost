import type { Phase } from "../state";

const MOOD: Partial<Record<Phase, string>> = {
  understanding: "busy",
  planning: "busy",
  executing: "busy",
  stopping: "busy",
  waiting: "asking",
  needs: "asking",
  completed: "happy",
  failed: "down",
  unfinished: "down",
  lost: "down",
};

/** Ghost itself. Its eyes show the state of the task; the state is always written in words too. */
export function GhostMark({ phase = "idle", size = "small" }: { phase?: Phase; size?: "small" | "large" }) {
  const mood = MOOD[phase] ?? "calm";
  return (
    <svg className={`ghost ghost-${size} ghost-${mood}`} viewBox="0 0 32 32" aria-hidden="true">
      <path
        className="ghost-body"
        d="M5.5 27.6V14.5a10.5 10.5 0 0 1 21 0v13.1c0 .9-1 1.3-1.7.8l-2-1.6a1.5 1.5 0 0 0-1.9 0l-2.3 1.9a1.5 1.5 0 0 1-1.9 0l-.7-.6-.7.6a1.5 1.5 0 0 1-1.9 0l-2.3-1.9a1.5 1.5 0 0 0-1.9 0l-2 1.6c-.7.5-1.7.1-1.7-.8Z"
      />
      <rect className="ghost-visor" x="8.2" y="9" width="15.6" height="10.8" rx="5.2" />
      {mood === "happy" ? (
        <path className="ghost-smile" d="M10.8 15.2c.6-1.6 2.6-1.6 3.2 0M18 15.2c.6-1.6 2.6-1.6 3.2 0" />
      ) : (
        <g className="ghost-eyes">
          <ellipse cx="12.4" cy="14.5" rx="1.6" ry={mood === "down" ? "0.7" : "2.2"} />
          <ellipse cx="19.6" cy="14.5" rx="1.6" ry={mood === "down" ? "0.7" : "2.2"} />
        </g>
      )}
    </svg>
  );
}
