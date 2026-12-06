/**
 * The option an arrow key (or Home / End) moves to, wrapping at the ends; null for any other key. A radio group selects
 * as the arrow moves focus, so Segmented and SwatchGroup choose this option at the same moment Radix moves the focus.
 */
export function arrowTarget(key: string, index: number, length: number): number | null {
  switch (key) {
    case "ArrowRight":
    case "ArrowDown":
      return (index + 1) % length;
    case "ArrowLeft":
    case "ArrowUp":
      return (index - 1 + length) % length;
    case "Home":
      return 0;
    case "End":
      return length - 1;
    default:
      return null;
  }
}

/** The option to choose for a keydown on option `index`, or undefined (other keys, or a modifier held: Radix ignores those too). */
export function arrowChoice<T>(
  event: { key: string; shiftKey: boolean; ctrlKey: boolean; altKey: boolean; metaKey: boolean },
  index: number,
  options: readonly T[],
): T | undefined {
  if (event.shiftKey || event.ctrlKey || event.altKey || event.metaKey) return undefined;
  const target = arrowTarget(event.key, index, options.length);
  return target === null ? undefined : options[target];
}
