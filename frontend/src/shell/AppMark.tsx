/**
 * The app's mark: the window icon's artwork (`src-tauri/icons/app-icon.svg`, which is also the favicon), the "bento"
 * grid the user picked on 2026-11-15: one tall violet block and two stacked cyan blocks, like the dashboard's cards.
 * Decorative.
 */
export function AppMark({ size = 18 }: { size?: number }) {
  return (
    <svg viewBox="0 0 64 64" width={size} height={size} aria-hidden="true" focusable="false">
      <rect x="0.5" y="0.5" width="63" height="63" rx="15" fill="#0B0F17" stroke="#1f2937" />
      <rect x="13" y="13" width="19" height="38" rx="4" fill="#a78bfa" />
      <rect x="35" y="13" width="16" height="22" rx="4" fill="#22d3ee" />
      <rect x="35" y="38" width="16" height="13" rx="4" fill="#0e7490" />
    </svg>
  );
}
