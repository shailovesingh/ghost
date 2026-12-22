import { useEffect, useState } from "react";

export interface OpenApproval {
  id: string;
  tool: string;
  risk: string;
  source: string;
  lines: string[];
  operations: number;
  opsHash: string;
  deadline: number; // Date.now() value at which the server denies it
}

// A click that was meant for something else (a button that was under the pointer a moment ago)
// must not approve: the buttons work only after the card has been on screen for a moment.
const ARM_MS = 600;

export function ApprovalCard(props: {
  approval: OpenApproval;
  onAnswer: (approve: boolean) => void;
}) {
  const { approval, onAnswer } = props;
  const [armed, setArmed] = useState(false);
  const [sent, setSent] = useState(false);
  const [now, setNow] = useState(Date.now());

  useEffect(() => {
    setArmed(false);
    setSent(false);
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
  const all = approval.operations > 1 ? `Approve all ${approval.operations} operations` : "Approve";

  return (
    <section className="card approval" aria-labelledby="approval-title">
      <h2 id="approval-title">
        Approval required{approval.source ? ` (requested by ${approval.source})` : ""}
      </h2>
      <p>
        <strong>{approval.tool}</strong> <span className="risk">{approval.risk}</span>
      </p>
      <pre className="lines">{approval.lines.join("\n")}</pre>
      <p className="countdown" role="timer">
        Denied automatically in {left} s
      </p>
      <div className="buttons">
        <button type="button" className="approve" disabled={!armed || sent} onClick={() => answer(true)}>
          {all}
        </button>
        <button type="button" className="deny" disabled={!armed || sent} onClick={() => answer(false)}>
          Deny
        </button>
      </div>
    </section>
  );
}
