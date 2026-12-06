/*
 * Test support: the plain-words scans of plan §8 over a rendered DOM (text AND attribute values, so a title, an
 * aria-label or a data attribute is checked too). Code names for the splits never appear; raw ids (commits, tree
 * hashes, run and card ids, step keys) appear only inside a details fold.
 */

export const BANNED_WORDS = /\b(train|dev|holdout)\b/i;
export const RAW_ID =
  /\b[0-9a-f]{40}\b|\b[0-9a-f]{64}\b|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b|:card[0-9]+\b|\bw[0-9]+\.[a-z0-9.]+/i;

function everything(root: Element): string[] {
  // each text node on its own (a concatenated textContent glues "commit" to the hash and hides its word boundary)
  const out: string[] = [];
  const walker = root.ownerDocument.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node !== null; node = walker.nextNode()) out.push(node.nodeValue ?? "");
  for (const el of [root, ...root.querySelectorAll("*")])
    for (const attr of el.getAttributeNames()) out.push(`${attr}=${el.getAttribute(attr) ?? ""}`);
  return out;
}

/** Every text and attribute value matching `rx` (empty when clean). */
export function findIn(root: Element, rx: RegExp): string[] {
  return everything(root).filter((s) => rx.test(s));
}

/** The same, with every details fold (and its contents) left out. */
export function findOutsideFolds(root: Element, rx: RegExp): string[] {
  const copy = root.cloneNode(true) as Element;
  copy.querySelectorAll("details").forEach((d) => {
    d.remove();
  });
  return findIn(copy, rx);
}
