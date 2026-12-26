// Line icons on a 20x20 grid, drawn here: no icon package (D49).

const PATHS = {
  alert: "M10 3.5 17 16H3l7-12.5ZM10 8.5v3.5M10 14v.1",
  arrowUp: "M10 16V4.5M5 9.5l5-5 5 5",
  bookmark: "M6 3.5h8v13l-4-3-4 3v-13Z",
  check: "m4.5 10.5 3.5 3.5 7.5-8",
  chevron: "m7.5 5 5 5-5 5",
  clock: "M10 3a7 7 0 1 0 0 14 7 7 0 0 0 0-14ZM10 6.5V10l2.5 1.5",
  computer: "M3 4.5h14v9H3zM7.5 16.5h5M10 13.5v3",
  copy: "M7 7h9.5v9.5H7zM13 7V3.5H3.5V13H7",
  cross: "m5.5 5.5 9 9M14.5 5.5l-9 9",
  dot: "M10 8a2 2 0 1 0 0 4 2 2 0 0 0 0-4Z",
  eye: "M2.5 10s2.7-5 7.5-5 7.5 5 7.5 5-2.7 5-7.5 5-7.5-5-7.5-5ZM10 7.7a2.3 2.3 0 1 0 0 4.6 2.3 2.3 0 0 0 0-4.6Z",
  moon: "M16.5 11.8A7 7 0 0 1 8.2 3.5a7 7 0 1 0 8.3 8.3Z",
  folder: "M2.5 5h5l1.5 2h8.5v9h-15V5Z",
  globe: "M10 3a7 7 0 1 0 0 14 7 7 0 0 0 0-14ZM3 10h14M10 3c2.5 2 3.5 4.3 3.5 7s-1 5-3.5 7c-2.5-2-3.5-4.3-3.5-7s1-5 3.5-7Z",
  gear: "M3 6h7M14 6h3M3 14h3M10 14h7M12 4.2a1.8 1.8 0 1 0 0 3.6 1.8 1.8 0 0 0 0-3.6ZM8 12.2a1.8 1.8 0 1 0 0 3.6 1.8 1.8 0 0 0 0-3.6Z",
  panelLeft: "M3 4h14v12H3zM8 4v12",
  panelRight: "M3 4h14v12H3zM12 4v12",
  plus: "M10 4v12M4 10h12",
  search: "M9 3.5a5.5 5.5 0 1 0 0 11 5.5 5.5 0 0 0 0-11ZM13 13l4 4",
  shield: "M10 2.8 16 5v4.5c0 3.7-2.4 6.3-6 7.7-3.6-1.4-6-4-6-7.7V5l6-2.2Z",
  spinner: "M10 3.5a6.5 6.5 0 1 1-6.5 6.5",
  stop: "M6 6h8v8H6z",
  tidy: "M4 5h12M4 10h8M4 15h5",
  window: "M3 4h14v12H3zM3 7.5h14",
} as const;

export type IconName = keyof typeof PATHS;

export function Icon({ name }: { name: IconName }) {
  return (
    <svg className={`icon icon-${name}`} viewBox="0 0 20 20" aria-hidden="true">
      <path d={PATHS[name]} />
    </svg>
  );
}
