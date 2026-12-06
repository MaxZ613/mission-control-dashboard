/** Small stroke icons for the layout management UI (decorative: the control carries the name). */
const base = {
  viewBox: "0 0 24 24",
  width: 18,
  height: 18,
  fill: "none",
  stroke: "currentColor",
  strokeWidth: 1.8,
  strokeLinecap: "round",
  strokeLinejoin: "round",
  "aria-hidden": true,
  focusable: false,
} as const;

export const MoreIcon = () => (
  <svg {...base} fill="currentColor" stroke="none">
    <circle cx="5.5" cy="12" r="1.7" />
    <circle cx="12" cy="12" r="1.7" />
    <circle cx="18.5" cy="12" r="1.7" />
  </svg>
);

export const PlusIcon = () => (
  <svg {...base} width={20} height={20}>
    <path d="M12 5v14M5 12h14" />
  </svg>
);

export const ManageIcon = () => (
  <svg {...base} width={20} height={20}>
    <path d="M4 7h16M4 12h16M4 17h10" />
  </svg>
);
