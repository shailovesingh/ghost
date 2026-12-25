import { Fragment, useEffect, useState, type ReactNode } from "react";

// Formatting for the model's words (D61): code blocks, inline code, bold, headings and lists, and
// nothing else. The text is untrusted, so there are no links, no images and no HTML; whatever is
// not one of these stays plain text, and React escapes all of it. The unformatted text is always
// in the full report.

function inline(text: string): ReactNode[] {
  return text.split(/(`[^`]+`|\*\*[^*]+\*\*)/).map((part, i) => {
    if (i % 2 === 0) return part;
    return part.startsWith("`") ? <code key={i}>{part.slice(1, -1)}</code> : <strong key={i}>{part.slice(2, -2)}</strong>;
  });
}

const FENCE = /^\s*```/;
const HEADING = /^#{1,4}\s+(.*)$/;
const BULLET = /^\s*[-*•]\s+(.*)$/;
const NUMBER = /^\s*(\d{1,4})[.)]\s+(.*)$/;
const isText = (l: string) => l.trim() !== "" && ![FENCE, HEADING, BULLET, NUMBER].some((r) => r.test(l));

const TYPING_MS = 1500; // at most, whatever the length
const typed = new WeakSet<object>(); // answers already revealed: never again

/** An answer that has just arrived, revealed a few words at a time (the page only: the whole text
 * is here already). The full copy lies underneath, unseen, so it holds the height and a screen
 * reader gets it once; the growing copy on top is hidden from it. A click shows everything. */
export function Arriving({ text, id, at }: { text: string; id: object; at: number }) {
  const [share, setShare] = useState(() =>
    typed.has(id) || Date.now() - at > 1000 || matchMedia("(prefers-reduced-motion: reduce)").matches ? 1 : 0,
  );
  const done = share >= 1;
  useEffect(() => {
    typed.add(id);
    if (done) return;
    const from = Date.now();
    const ms = Math.min(TYPING_MS, text.length * 15);
    const timer = setInterval(() => setShare((s) => Math.max(s, (Date.now() - from) / ms)), 30);
    return () => clearInterval(timer);
  }, [id, text, done]);
  const words = text.split(/(?<=\s)/);
  return (
    <div className={done ? undefined : "typing"} onClick={() => setShare(1)}>
      <RichText text={text} />
      {!done && (
        <div className="typing-top" aria-hidden="true">
          <RichText text={words.slice(0, Math.ceil(words.length * share)).join("")} />
        </div>
      )}
    </div>
  );
}

export function RichText({ text }: { text: string }) {
  const lines = text.split("\n");
  const out: ReactNode[] = [];
  let i = 0;
  /** The lines from here on that match, moving past them. */
  const take = (test: (l: string) => boolean): string[] => {
    const from = i;
    while (i < lines.length && test(lines[i])) i++;
    return lines.slice(from, i);
  };
  while (i < lines.length) {
    const line = lines[i];
    const key = i;
    if (FENCE.test(line)) {
      i++;
      const code = take((l) => !FENCE.test(l));
      i++; // the closing fence, if there is one
      out.push(<pre key={key} className="code">{code.join("\n")}</pre>);
    } else if (HEADING.test(line)) {
      i++;
      out.push(<p key={key} className="rich-heading">{inline(HEADING.exec(line)?.[1] ?? "")}</p>);
    } else if (BULLET.test(line)) {
      const items = take((l) => BULLET.test(l));
      out.push(<ul key={key}>{items.map((l, n) => <li key={n}>{inline(BULLET.exec(l)?.[1] ?? "")}</li>)}</ul>);
    } else if (NUMBER.test(line)) {
      const items = take((l) => NUMBER.test(l)).map((l) => NUMBER.exec(l) ?? ["", "1", ""]);
      out.push(
        <ol key={key} start={Number(items[0][1])}>
          {items.map((m, n) => <li key={n}>{inline(m[2])}</li>)}
        </ol>,
      );
    } else if (isText(line)) {
      const para = take(isText);
      out.push(
        <p key={key}>
          {para.map((l, n) => <Fragment key={n}>{n > 0 && <br />}{inline(l)}</Fragment>)}
        </p>,
      );
    } else i++;
  }
  return <div className="rich">{out}</div>;
}
