# Writing a widget

For W1–W4 (and every widget after). Plan: `docs/v2-frontend-plan.md` §5 and §6. The working example is `__example__/` (a finance list that uses both privacy kinds; its test is `Panel.test.tsx`).

**You never edit a shared file.** The registry finds your folder by glob, and every preset in `src/layout/presets.ts` already lists your widget's id. Until your folder exists the layout shows a "Widget not available" placeholder; when it exists the same slot shows your widget.

## 1. Add a widget

1. Create `src/widgets/<id>/`. The id is one of the preset ids: `system`, `weather`, `markets`, `deadlines`, `hn`, `log`, `news`. The folder name **is** the id (the registry refuses a mismatch).
2. `src/widgets/<id>/index.ts` default-exports the definition made with `defineWidget`:

   ```ts
   import { defineWidget } from "../types";
   import { MarketsBody } from "./Markets";

   export default defineWidget({
     id: "markets",
     title: "Markets",
     category: "markets-news", // required: the Add widget picker tab it is listed under (below)
     description: "Prices and daily change for the symbols you follow", // one sentence, at most 80 characters: the Add widget picker shows it
     sources: ["finance"], // the FIRST key drives the Panel's states (below)
     defaultSize: { w: 4, h: 4 }, // w: 12-column units (1..12); h: grid rows (see "Card heights" below)
     minSize: { w: 3, h: 3 }, // <= defaultSize; the smallest card the editor will let a user make
     privacy: "names+amounts", // "none" | "names" | "names+amounts": what you mask (table below)
     Component: MarketsBody,
     meta: (data) => "2 symbols", // optional, text or a node (may use <Private>); the default is the age "58 s ago"
     reason: (error) => null, // optional: map a known backend error to a friendly sentence (see "Source errors" below)
     cardSource: (source) => source, // optional: this card's own view of a shared source (Weather: its place's freshness); may call hooks
   });
   ```

3. The component renders the **body only**. The Panel draws the card, the title, the meta text, the refresh button, the loading skeleton, "Not available yet", the Stale pill and the crash screen. Your component is mounted only when the source has data:

   ```tsx
   export function MarketsBody({ source, privacy, size }: WidgetProps<"finance">) {
     const tickers = Object.values(source.data.tickers); // source.data is never null here
     ...
   }
   ```

   `WidgetProps<K>` = `{ source, privacy, size }`. `source` is `useSource(key)`'s result with `status: "ok"` and a non-null, typed `data` (`stale`, `error`, `fetchedAt`, `receivedAt` are there too). `size` is `{ w, h }` from the layout item.

4. **Do not** fetch, poll or build URLs. Data comes only through `source` (or `useSource` for a second key). If you need the time (deadline countdowns), use `useNow()` from `../clock` (the shared 1 s tick; tests pin it to `TEST_NOW`) and compute from `source.receivedAt`, never `Date.now()` in render.

5. **A second source key.** List it in `sources` (after the first) and call `useSource("weather")` inside your component (hooks work anywhere in it). The Panel's loading / unavailable / stale / age follow the **first** key only, so handle the second key's own `status` yourself (a small muted "—" is enough). Deadlines and the pipeline log are polled keys (`"deadlines"`, `"pipeline-log"`), read the same way.

6. **Refresh.** The Panel shows a refresh button for `weather`, `finance`, `hn` and `news` as the first key (`POST /api/<key>/refresh`). `system` has none. You write nothing for it.

### How a widget appears in the Add widget picker (stage 2)

Nothing to register: the picker lists every widget the registry holds, so a new folder with a valid `index.ts` shows up in it by itself, in the registry's order (sorted by folder name). Each card shows:

- the `title` and the `description` (optional, but give one: a single sentence of at most 80 characters, checked by the registry; a longer or empty one makes the whole widget refused with a message in the console);
- a **static preview**: a small icon in a tone from `src/layout/picker/icons.tsx` (any widget without an entry there gets a plain four-square icon in the accent colour; add a line to `TONES` and `PATHS` for a nicer one) and the `defaultSize` drawn on the 12-column strip ("5×4 cells"). The preview is never a live render: live widgets need data and would leak private data at higher privacy levels;
- "On this layout" when the layout being edited already holds one (adding a second is allowed).

Adding puts the card in the first free spot at `defaultSize`, so choose a `defaultSize` that looks right on its own. With more than 8 widgets the picker shows a search box (it filters the title and the description).

**Category (wi-j4, required).** The picker has tabs: **All** (every widget, the flat list) and then one per category that has a widget, in this order. Declare yours with `category` in `index.ts` (`WIDGET_CATEGORIES` in `types.ts`; a missing one is a compile error and the registry refuses an unknown one):

| `category`     | Tab              | For                                                                        |
| -------------- | ---------------- | -------------------------------------------------------------------------- |
| `agents`       | Agents           | what agents do, cost and wait on (`agents-*`, AI spend, overnight, launch) |
| `projects`     | Projects         | the user's own work and its health (deadlines, git, stages, tests, log)    |
| `markets-news` | Markets and news | prices and headlines (markets, news, Hacker News)                          |
| `system`       | System           | the machine, the place, and anything that fits nowhere else                |

An unknown category (a typo that got past the type, say through a cast) makes the registry refuse the whole widget with a message in the console: it disappears from the picker and the grid, like any other invalid field. A search always looks through every widget, whatever tab is chosen (All shows as chosen while it lasts).

### Card heights (stage 2: the grid has a fixed row unit)

A card is a block of cells: `w` columns of 12 and `h` rows. A row is **80 px** at comfortable density and **64 px** at compact, with the density's gap between cards (20 px / 14 px), so `h` rows are `h × 80 + (h − 1) × 20` px (380 px for 4 rows) or `h × 64 + (h − 1) × 14` px (298 px). `defaultSize.h` and `minSize.h` are real constraints: the grid sizes the card, not your content.

- **Choose `defaultSize.h` so the content fits at the default size in both densities** (the card's chrome takes about 73 px comfortable and 55 px compact: padding, the header and its gap). `e2e/grid.spec.ts` checks that no card body scrolls at its default size.
- **Content that does not fit scrolls inside the card body** while the header stays: the Panel does this for you (`Card scrollBody`). Do not set your own `height` or `max-height` on the body; a body that should take the spare height uses `flex: 1 1 0; min-height: 0` (the Log's list does).
- `minSize.h` is the smallest card whose main content is still readable (some scrolling is fine there).

| Widget    | defaultSize (w × h rows) | minSize | Why                                                                                                   |
| --------- | ------------------------ | ------- | ----------------------------------------------------------------------------------------------------- |
| system    | 5 × 4                    | 3 × 3   | three gauges and two bars: about 220 px of content                                                    |
| weather   | 3 × 4                    | 2 × 3   | matches System's row; content about 120 px                                                            |
| markets   | 4 × 4                    | 3 × 3   | matches System's row; two symbols need about 150 px (more symbols scroll)                             |
| deadlines | 3 × 7                    | 2 × 3   | six or seven tasks, about 470 px; a longer list scrolls                                               |
| hn        | 4 × 7                    | 3 × 3   | five stories, about 330 px; shares a row with Deadlines                                               |
| log       | 12 × 4                   | 4 × 2   | the list fills the card and scrolls inside it                                                         |
| news      | 12 × 2                   | 6 × 1   | the ticker is one 26 px line but a card with a header needs about 90 px: one 80 px row cannot hold it |

Deadlines (add, edit, remove): V1's prune rewrites deadlines.txt without a change check, so a task added or edited in V2 at that same moment can be lost; deadlines.txt.bak holds the state before the change.

## 2. Privacy (V1's three tiers)

`PrivacyLevel` is `"off" | "semi" | "full"`. The header button and the **P** key cycle it.

```tsx
import { Private, maskName, maskAmount } from "../privacy";

<Private level="names">{ticker.symbol}</Private>            // text, or a redaction bar
<Private level="amounts">{money(ticker.price)}</Private>
const label = maskName(project, privacy);                    // a plain string, for chart labels etc.
```

- `names` are masked at semi and full; `amounts` at full only.
- A masked `<Private>` renders a bar (accessible name "hidden") and the real text is **absent from the DOM**: not hidden by CSS, not in `title`, not in `aria-label`. The helpers return `█` runs. Never put a private string in an attribute, a tooltip, a `key` that is shown, or an SVG `<title>`.
- `<Private level="alias">` is for the deadline alias: shown at semi (as V1), masked at full.
- `<Private>` takes a **string**: format first (`money(price)`), then wrap.
- Never branch on `privacy` to hide text yourself; the only legitimate branches are the ones the table below says the V1 widget makes (for example Markets shows only percentages at full).

### The confirmed V1 rules (read from V1's code, 2026-11-14)

The plan's §5.3 table was checked against `modules/markets_module.py` (`set_privacy`, `_render_display`, the chart), `modules/deadline_tracker_module.py` (~line 244) and `modules/pipeline_log_module.py` (~line 72). Two rows differ from the plan; the **Rule** column is what W steps implement.

| Widget                        | semi                                                                                                                                                                                                                                               | full                                                                                                                                                                                                                                                              | V1 source                                                           | vs plan                                                                                                                                                                                                                                                         |
| ----------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Markets**                   | Symbol and name masked (`EQTY-A` / `CORE BROAD INDEX FUND` in V1; V2 shows a redaction bar). Price, `$` change, percent, previous close, chart axis and the HI / LO badges stay.                                                                   | Adds: price (`$***.**`), the `$` change, previous close (`$***.**`), the chart's HI / LO as percentages and the hover price. **The percent change stays visible** (`▲ +0.8%  [MASKED]`), and the chart's baseline label reads "BASELINE" instead of "PREV CLOSE". | `markets_module.py` `_render_display`, chart lines ~120, ~169, ~239 | **Correction:** at full the _percent_ change is not masked, only dollar amounts. Plan said "prices and changes in $": same thing, but do not mask percents.                                                                                                     |
| **Deadlines**                 | The task name is replaced by its **alias** (the second `\|` field of `deadlines.txt`) when it has one. V1 shows the real name when there is no alias.                                                                                              | The name becomes `█` × max(12, length of the name). The `[✓]` prefix of a completed task is dropped at full. Times, bars and countdowns are never masked.                                                                                                         | `deadline_tracker_module.py` ~244                                   | **Correction + decision:** V1's semi falls back to the real name when there is no alias, which leaks it. **V2: with no alias, mask the name at semi** (`<Private level="names">`). The alias, being the semi-private name, shows at semi and is masked at full. |
| **Pipeline log**              | Every line's message text is masked; the `[HH:MM:SS] [tag] [level]` prefix stays. A line that does not match the prefix has every letter and digit replaced by `█`. V1 replaces the message with `██████████ [ REDACTED FOR PRIVACY ] ██████████`. | Same as semi (V1 masks at both tiers).                                                                                                                                                                                                                            | `pipeline_log_module.py` ~72 (`privacy_mode > 0`)                   | Matches the plan.                                                                                                                                                                                                                                               |
| **System, Weather, HN, News** | Nothing.                                                                                                                                                                                                                                           | Nothing.                                                                                                                                                                                                                                                          | none in V1                                                          | Matches the plan.                                                                                                                                                                                                                                               |

Test scans (`e2e/helpers/privacy.ts`) use the demo server's private strings: at semi and full none of the deadline names, log words, finance names or ticker symbols may appear anywhere in the page text or any attribute value; at full the deadline aliases must be gone too.

### Source errors (F5)

The Panel prints a source's error in the Stale pill (text, `aria-label`, tooltip) and as the reason under "Not available yet". Real errors can name private things (finance: "VOO: last_price invalid"), so **for a widget whose `privacy` is not `"none"`, from `semi` up the Panel replaces the raw error with a generic text** ("Source error" in the pill, "Data unavailable" as the reason); at `off` it shows the raw text. A definition may add `reason: (error) => string | null`: a known error maps to a fixed friendly sentence that is shown at every level (so return only text that names nothing private), and `null` leaves the generic rule in force.

`cardSource` is for a source that carries several cards' worth of data (Weather: one reading per place): the Panel draws the card from the source it returns, so the Stale pill follows this card's own data rather than the payload's first problem. It may use hooks (it runs on every render of the card), and must return a source in the same shape.

`meta` may return a node: the Panel renders it inside the privacy provider, so a header can read `Title · <Private level="names">{name}</Private>`.

For a long list of masked values (the pipeline log) pass `decorative` to `<Private>`: the bar is `aria-hidden` and the widget says "hidden" once itself, instead of one `role="img"` per line.

## 3. Look

- Tokens only, never a raw colour: `var(--text)`, `var(--muted)`, `var(--card-border)`, `var(--accent)`, `var(--accent2)`, `var(--green)`, `var(--amber)`, `var(--red)`, `var(--track)`, `var(--gap)`. The full list is `src/theme/tokens.css` and the gallery at `/gallery.html`. JS needs (SVG): `import { themeColors, accentColors } from "@/theme/tokens"` with `useResolvedTheme()`.
- Per-widget CSS is a CSS Module next to the component (`Markets.module.css`).
- Components: `import { Card, Chip, Row, StatusPill, Tooltip, ... } from "@/ui"`. Do not make a `Card`: the Panel did.
- Charts: `import { Ring, ArcGauge, Sparkline, MiniBars, ProgressBar } from "@/charts"` (visx for axis charts, W2 only).
- Formatters and V1's tone rules: `import { bytesRate, compact, percent, money, signedPercent, timeAgo, countdown } from "@/lib/format"` and `@/lib/tone`. Every number gets the `mono` class.
- No animation unless it respects `prefers-reduced-motion` and the "Animations" setting (`useSettings((s) => s.animateNumbers)` from `@/settings`; the stored key kept its old name, the label is "Animations").
- The Panel's card is a flex column: a body may set `flex: 1` to take spare height (Weather centres its content, Markets spreads its rows).

## 4. Testing a widget

Component test (Vitest + RTL), one table for every Panel state × privacy level. `src/widgets/test-utils.tsx` provides:

- `renderWidget(definition, { state, data, error?, ageSeconds? }, privacy?)`: the widget in its real Panel, in the given state, with a fixed clock (`TEST_NOW`, also for `useNow()` inside the widget) and a DataProvider, so a second `useSource(key)` works (drive it with the returned `source`: `source.open(); source.send(key, { version, available, body, error })`).
- `privateLeaks(strings)`: scans the whole document (portals and tooltips included) for private strings in text and attributes; use it instead of `container.innerHTML`. `state` is `"loading" | "unavailable" | "ok" | "stale"`.
- `PANEL_MATRIX`: all 12 `[state, privacy]` pairs for `it.each`.
- `fetchedAtAgo(seconds)`, `makeSource(...)`, `TEST_NOW`. (The `ResizeObserver` stub Radix tooltips need in jsdom is installed for every test by `src/test/setup.ts`.)

```tsx
import def from "./index";
import { PANEL_MATRIX, renderWidget } from "../test-utils";

it.each(PANEL_MATRIX)("%s at privacy %s", (state, privacy) => {
  const { container } = renderWidget(def, { state, data: body }, privacy);
  // loading: skeleton + aria-busy; unavailable: "Not available yet"; ok / stale: your body
  // privacy: expect(privateLeaks(["<private string>"])).toEqual([])
});
```

Query by role and label, no DOM snapshots, no class-name assertions. Test your own rules (thresholds, formats, masking) next to that table. For live behaviour (a streamed update reaching the screen) use `renderWithData` from `src/test/render.tsx` with `<Panel definition={def} privacy="off" size={...} />` inside a `Tooltip.Provider`, and drive `harness.source.send("finance", { version, available, body, error })`. A `console.error` or `console.warn` in a test fails it. An intentional crash test must drain the log with `takeConsoleCalls()` (see `Panel.test.tsx`).

Coverage: widgets need ≥ 80% lines (`src/widgets/**`), and the Panel ≥ 90% branches; explain any uncovered line in your report.

## 5. End-to-end and screenshots

- Your spec is `e2e/<id>.spec.ts`; helpers are in `e2e/helpers/`.
- **Privacy scan:** `import { expectNoPrivateText, setPrivacy } from "./helpers/privacy"`. `await setPrivacy(page, "semi")` presses the header button until the level is reached; `await expectNoPrivateText(page, "semi")` fails if any private string is in the page text or in any attribute value (it asks the demo server's `PRIVATE_STRINGS`, so it follows the demo data).
- **axe:** `new AxeBuilder({ page }).analyze()`, zero `serious` or `critical`, in dark and light (`shell.spec.ts` shows how).
- **Screenshots:** `await page.screenshot({ path: path.join(shotsDir("fe1-0N"), "<name>.png") })` (`shotsDir` from `e2e/helpers/shots.ts` writes to the untracked `test-results/shots/fe1-0N/`; run with `SHOTS_TO_DOCS=1` to write `docs/briefs/fe1-0N-shots/` for your own step), at 1440, 1100 and 720 px in both themes (`page.setViewportSize`). Settings are in `localStorage` (`mc.settings.v1`); `e2e/helpers/app.ts` has `openApp(page, { theme, layout })`.
- The restart spec runs last in its own Playwright project; do not add specs that depend on a running demo server after it.

## 7. Widget settings (a gear and a dialog, with no code of your own)

Plan §5.4. A widget that has choices declares them; the Panel then shows a gear ("<Title> settings") and opens the generic dialog. You write **no dialog code**: only a zod schema and a list of fields in `index.ts`.

```ts
export default defineWidget({
  id: "markets",
  ...
  settings: {
    schema: marketsSettingsSchema, // zod, mirrors the backend model (src/api/schemas.ts); Save is disabled while it fails
    fields: [{ kind: "symbolList", key: "symbols", label: "Symbols", max: 8, validate: checkSymbol }],
  },
});
```

Field kinds (`FieldSpec` in `types.ts`; `key` is the property of the settings object):

| kind         | spec                                                                                         | value                                                                     |
| ------------ | -------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------- |
| `symbolList` | `max`, optional `validate(symbol, signal)`: a promise of null, or a sentence that refuses it | `string[]`                                                                |
| `location`   |                                                                                              | `{ name, latitude, longitude, station? }` (the backend picks the station) |
| `text`       | optional `maxLength`, `placeholder`                                                          | `string`                                                                  |
| `number`     | optional `min`, `max`, `step`                                                                | `number` (an empty box is `undefined`, so the schema decides)             |
| `select`     | `options: { value, label }[]`                                                                | `string`                                                                  |
| `toggle`     |                                                                                              | `boolean`                                                                 |

**Per card (stage 2 G5):** a card's settings live in its layout item (`items[].settings`); the type-level settings are only the defaults a card without settings follows. A widget reads its own with `useCardSettings(id, schema)` (`src/widgets/card.tsx`: `none` off a layout, `loading`, `error` or `ok` with the card's value or the type-level one) and filters the shared payload to them (Markets picks its symbols from `finance`, Weather its place from `weather.locations`). The dialog, the layouts save, the migration and the 16-symbol / 4-place caps are generic (`layout/cardSettings.ts`, `layout/limits.ts`); a new limited widget adds its cap to `limitMessage` and the backend's `core/union.py`.

To give a new widget settings you also need the backend side: a pydantic model and a default in `core/widget_settings.py` (`WIDGETS`), the widget id in `server.WIDGET_SOURCES` (which source to invalidate and refresh when it changes), and the source's fetcher taking the settings as its one parameter. Settings are per widget id, held by the backend and shared by every layout; the widget sees their effect through its source (Weather's payload carries `location_name`), never by reading the settings itself.

- **Privacy:** from `semi` up the dialog masks the _current values_ of `symbolList` and `location` until "Show values" is pressed (button names say "item 2", never the symbol). If your widget shows a saved value (Weather's place), wrap it in `<Private level="names">`. A new field kind that shows a saved personal value must honour the `masked` prop it receives.
- **A new kind:** add it to the `FieldSpec` union, a renderer in `settings/fields/`, a `case` in `SettingsFields` (`settings/SettingsForm.tsx`), the kind name in `FIELD_KINDS` (`registry.ts`) and a test. Nothing in the form knows a widget.
- **Tests:** `settings/SettingsForm.test.tsx` shows a made-up widget using every kind; copy its pattern. A dialog test renders the live `Panel` with `renderWithData`, mocks `GET` / `PUT /api/widget-settings` with MSW and clicks the gear (`WidgetSettingsDialog.test.tsx`). The demo server keeps its settings in its temp directory; an e2e spec must put them back (`e2e/widget-settings.spec.ts`, `restore`).

## 6. Numbers that glide

Use `<AnimatedNumber value format mask? duration? />` (or `Ring` / `ArcGauge` with `glideMs`) for a number that changes while it is on screen. The default glide is 500 ms (`GLIDE_MS`). A number that updates every second must pass `FAST_GLIDE_MS` (200 ms), or the next value arrives mid-glide and the number looks restless (System does). Pills (`StatusPill`, the pill `Button`) are rounded rectangles (`--radius-toggle`); only dots use `--radius-pill`.
