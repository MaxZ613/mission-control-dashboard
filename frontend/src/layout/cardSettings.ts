import { useQueryClient } from "@tanstack/react-query";
import { useCallback } from "react";
import { layoutActionsFor } from "./actions";
import { useEditStore } from "./edit/store";
import { useLayoutStore } from "./store";

export interface CardRef {
  layoutId: string;
  itemId: string;
}

export type CardSave = { ok: true } | { ok: false; error: string };

/**
 * Saves one card's own settings. While that card's layout is being edited the change joins the edit draft (one undo step,
 * saved by Done like any other change); otherwise it goes straight to the layout queue: one `PUT /api/layouts`, rolled back
 * (with the reason) if the backend refuses it. Resolves once it is settled.
 */
export function useSaveCardSettings(): (
  card: CardRef,
  settings: Record<string, unknown>,
) => Promise<CardSave> {
  const client = useQueryClient();
  return useCallback(
    async (card, settings) => {
      const edit = useEditStore.getState();
      if (edit.editing && edit.layoutId === card.layoutId) {
        if (edit.saving) return { ok: false, error: "The layout is being saved. Try again in a moment." };
        edit.setItemSettings(card.itemId, settings);
        return { ok: true };
      }
      const layout = useLayoutStore.getState().layouts.find((candidate) => candidate.id === card.layoutId);
      if (layout === undefined) return { ok: false, error: "That layout no longer exists." };
      const items = layout.items.map((item) => (item.id === card.itemId ? { ...item, settings } : item));
      return layoutActionsFor(client).commit({ ...layout, items });
    },
    [client],
  );
}
