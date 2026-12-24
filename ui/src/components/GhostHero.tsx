import { useEffect, useRef } from "react";

/** The large Ghost of the start screen. Its eyes follow the pointer. Decoration only. */
export function GhostHero() {
  const svg = useRef<SVGSVGElement | null>(null);
  const eyes = useRef<SVGGElement | null>(null);
  useEffect(() => {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const look = (e: PointerEvent) => {
      const box = svg.current?.getBoundingClientRect();
      if (!box) return;
      const dx = e.clientX - (box.left + box.width / 2);
      const dy = e.clientY - (box.top + box.height * 0.42);
      const far = Math.hypot(dx, dy) || 1;
      const reach = Math.min(1, far / 260);
      eyes.current?.setAttribute("transform", `translate(${(dx / far) * reach * 11} ${(dy / far) * reach * 7})`);
    };
    window.addEventListener("pointermove", look);
    return () => window.removeEventListener("pointermove", look);
  }, []);

  return (
    <svg ref={svg} className="hero" viewBox="0 0 320 300" aria-hidden="true">
      <defs>
        <radialGradient id="hero-glow">
          <stop className="glow-in" offset="0" />
          <stop className="glow-out" offset="1" />
        </radialGradient>
        <linearGradient id="hero-ring" x1="0" y1="0" x2="0" y2="1">
          <stop className="ring-top" offset="0" />
          <stop className="ring-end" offset="0.85" />
        </linearGradient>
        <radialGradient id="hero-body" cx="0.38" cy="0.2" r="0.95">
          <stop className="body-light" offset="0" />
          <stop className="body-mid" offset="0.5" />
          <stop className="body-dark" offset="1" />
        </radialGradient>
        <linearGradient id="hero-visor" x1="0" y1="0" x2="0.4" y2="1">
          <stop className="visor-top" offset="0" />
          <stop className="visor-end" offset="1" />
        </linearGradient>
      </defs>
      <circle cx="160" cy="150" r="150" fill="url(#hero-glow)" />
      <circle cx="160" cy="146" r="128" fill="none" stroke="url(#hero-ring)" strokeWidth="1.5" />
      <g className="hero-orbit">
        <circle cx="160" cy="18" r="3.5" />
      </g>
      <ellipse className="hero-shadow" cx="160" cy="286" rx="62" ry="7" />
      <g className="hero-float">
        <ellipse cx="74" cy="184" rx="15" ry="31" transform="rotate(26 74 184)" fill="url(#hero-body)" />
        <ellipse cx="246" cy="184" rx="15" ry="31" transform="rotate(-26 246 184)" fill="url(#hero-body)" />
        <path
          d="M82 232V122a78 78 0 0 1 156 0v110c0 27-44 31-52 6-5 23-47 23-52 0-8 25-52 21-52-6Z"
          fill="url(#hero-body)"
        />
        <path className="hero-rim" d="M96 118a64 64 0 0 1 42-58" />
        <rect x="100" y="84" width="120" height="82" rx="39" fill="url(#hero-visor)" className="hero-visor" />
        <path className="hero-shine" d="M116 112c4-10 11-15 21-17" />
        <g ref={eyes}>
          <g className="hero-eyes">
            <ellipse cx="139" cy="121" rx="8.5" ry="12" />
            <ellipse cx="181" cy="121" rx="8.5" ry="12" />
          </g>
          <path className="hero-smile" d="M152 143c4 5 12 5 16 0" />
        </g>
      </g>
    </svg>
  );
}
