import { useQueryClient } from "@tanstack/react-query";
import { createContext, useContext } from "react";
import { layoutActionsFor } from "@/layout/actions";
import { useEditStore } from "@/layout/edit/store";
import { AGENTS_LAYOUT_ID } from "@/layout/presets";
import { useLayoutStore } from "@/layout/store";
import { useCard } from "../card";

/*
 * C8: where an overnight report line takes you. The Agents page is the shell's own view (kept in its local state), so a
 * card can open it only through an opener the shell provides here (a request to the planner: Shell.tsx would wrap the
 * dashboard in this context). Until then the Agents lines open the Agents grid layout, and the test line the layout that
 * holds a Build and test health card. A line with nowhere to go (or while a layout is being edited) stays plain text.
 */

export const OpenAgentsPageContext = createContext<(() => void) | null>(null);

export interface Openers {
  agents: (() => void) | null;
  tests: (() => void) | null;
  /** the Agents lines open the shell's Agents page (else the Agents grid layout) */
  agentsIsPage: boolean;
}

export function useOpeners(): Openers {
  const client = useQueryClient();
  const openPage = useContext(OpenAgentsPageContext);
  const card = useCard();
  const layouts = useLayoutStore((s) => s.layouts);
  const setActive = useLayoutStore((s) => s.setActive);
  const editing = useEditStore((s) => s.editing);
  const here = card?.layoutId ?? null;

  const layoutOpener = (id: string | undefined): (() => void) | null => {
    if (id === undefined || id === here || editing) return null;
    return () => {
      if (!layoutActionsFor(client).activate(id).ok) setActive(id);
    };
  };

  const agentsLayout = layouts.find((l) => l.id === AGENTS_LAYOUT_ID)?.id;
  const holdsTests = (layout: (typeof layouts)[number]): boolean =>
    layout.items.some((item) => item.widget === "tests");
  // a test card on this layout already: nowhere to go (the line stays text)
  const testsLayout = layouts.find((l) => l.id === here && holdsTests(l))?.id ?? layouts.find(holdsTests)?.id;
  return {
    agents: openPage ?? layoutOpener(agentsLayout),
    tests: layoutOpener(testsLayout),
    agentsIsPage: openPage !== null,
  };
}
