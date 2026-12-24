import { useEffect, useRef, useState } from "react";
import type { Approval } from "../state";
import { riskWords, toolTitle } from "../words";
import { Icon } from "./Icon";

// A click that was meant for something else (a button that was under the pointer a moment ago)
// must not approve: the buttons work only after the card has been on screen for a moment.
const ARM_MS = 600;

export function ApprovalCard({ approval, onAnswer }: { approval: Approval; onAnswer: (approve: boolean) => void }) {
  const [armed, setArmed] = useState(false);
  const [sent, setSent] = useState(false);
  const [now, setNow] = useState(Date.now());
  const card = useRef<HTMLElement | null>(null);

  useEffect(() => {
    setArmed(false);
    setSent(false);
    card.current?.scrollIntoView({ block: "nearest" });
    const arm = window.setTimeout(() => setArmed(true), ARM_MS);
    const tick = window.setInterval(() => setNow(Date.now()), 250);
    return () => {
      window.clearTimeout(arm);
      window.clearInterval(tick);
    };
  }, [approval.id]);

  const left = Math.max(0, Math.ceil((approval.deadline - now) / 1000));
  const answer = (approve: boolean) => {
    setSent(true);
    onAnswer(approve);
  };
  const risk = riskWords(approval.risk);
  const many = approval.operations > 1;

  return (
    <section ref={card} className="approval" aria-labelledby="approval-title">
      <header>
        <Icon name="shield" />
        <h2 id="approval-title">
          Approval needed{approval.source ? `, requested by ${approval.source}` : ""}
        </h2>
        <span className="countdown" role="timer">
          {left}s left
        </span>
      </header>
      <progress max={approval.totalSeconds} value={left} aria-hidden="true" />
      <p className="approval-what">{toolTitle(approval.tool)}</p>
      <p className="approval-meta">
        <code>{approval.tool}</code>
        <span className={`risk risk-${approval.risk === "R3" ? "high" : "normal"}`}>
          {approval.risk} · {risk.name}
        </span>
      </p>
      {/* Every line, never shortened: the approval covers exactly these. */}
      <h3>{many ? `Exactly these ${approval.operations} operations` : "Exactly this"}</h3>
      <pre className="lines">{approval.lines.join("\n")}</pre>
      <p className="approval-why">{risk.why}</p>
      {/* After a long text the file and the warning have scrolled away: say them again. */}
      {approval.reminder.length > 0 && <pre className="lines">{approval.reminder.join("\n")}</pre>}
      <footer>
        <button type="button" className="approve" disabled={!armed || sent} onClick={() => answer(true)}>
          {many ? `Approve all ${approval.operations}` : "Approve"}
        </button>
        <button type="button" className="deny" disabled={!armed || sent} onClick={() => answer(false)}>
          Reject
        </button>
        <span className="hint">No answer counts as a rejection.</span>
      </footer>
    </section>
  );
}
