import * as RadixTooltip from "@radix-ui/react-tooltip";
import { render, type RenderResult } from "@testing-library/react";
import { onTestFinished } from "vitest";
import { createQueryClient, DataProvider } from "@/api/DataProvider";
import { createStream } from "@/api/stream";
import { FakeEventSource } from "@/test/fake-event-source";
import { CardContext } from "../card";
import { PanelView } from "../Panel";
import type { PrivacyLevel } from "../privacy";
import { WidgetSettingsButton } from "../settings/WidgetSettingsDialog";
import { makeSource, TEST_NOW, type SourceState } from "../test-utils";
import type { WidgetDefinition } from "../types";

/*
 * C8 test support: a widget drawn in its real Panel AS A CARD of a layout (the CardContext the dashboard puts around every
 * card), so its per-card settings are read the way the app reads them. `renderWidget` (test-utils) draws a widget off a
 * layout, where a card has no settings at all.
 */

export interface CardOptions {
  /** the card's own settings (`items[].settings`); undefined: the card holds none (the type-level ones apply) */
  settings?: Record<string, unknown>;
  layoutId?: string;
}

export function renderCard(
  definition: WidgetDefinition,
  sourceState: SourceState,
  privacy: PrivacyLevel = "off",
  { settings, layoutId = "overview" }: CardOptions = {},
): RenderResult {
  const stream = createStream({
    url: "http://127.0.0.1:8000/api/stream",
    EventSource: FakeEventSource,
    now: () => TEST_NOW,
  });
  onTestFinished(() => {
    stream.close();
  });
  const { w, h } = definition.defaultSize;
  const item = { id: "c8-card", widget: definition.id, x: 0, y: 0, w, h, ...(settings && { settings }) };
  // the settings gear, as the connected Panel puts it in the header
  const gear =
    definition.settings === undefined ? undefined : (
      <WidgetSettingsButton definition={definition} spec={definition.settings} privacy={privacy} />
    );
  return render(
    <DataProvider stream={stream} queryClient={createQueryClient()}>
      <CardContext value={{ layoutId, item }}>
        <RadixTooltip.Provider>
          <PanelView
            actions={gear}
            definition={definition}
            source={makeSource(sourceState)}
            privacy={privacy}
            size={definition.defaultSize}
            now={TEST_NOW}
          />
        </RadixTooltip.Provider>
      </CardContext>
    </DataProvider>,
  );
}
