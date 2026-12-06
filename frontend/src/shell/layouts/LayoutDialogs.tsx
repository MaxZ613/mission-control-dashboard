import * as Dialog from "@radix-ui/react-dialog";
import { useState, type SyntheticEvent } from "react";
import {
  checkName,
  newPresetCards,
  recordIsSure,
  useLayoutNotice,
  usePresetVersions,
  type Layout,
} from "@/layout";
import { Button } from "@/ui";
import { LayoutList } from "./LayoutList";
import styles from "./layouts.module.css";
import type { LayoutsUi } from "./useLayoutsUi";

interface NewProps {
  ui: LayoutsUi;
  layouts: readonly Layout[];
  /** The layout showing now: "Start from: current layout" copies it. */
  current: Layout;
}

/** "+ New layout": a name, and whether to start blank or from a copy of the current layout. */
function NewLayoutFormInner({ ui, layouts, current, onDone }: NewProps & { onDone: () => void }) {
  const [name, setName] = useState("");
  const [from, setFrom] = useState<"blank" | "current">("current");
  const [problem, setProblem] = useState<string | null>(null);
  const submit = (event: SyntheticEvent): void => {
    event.preventDefault();
    const found = checkName(name, layouts);
    if (found !== null) {
      setProblem(found);
      return;
    }
    const result = ui.create(name, from === "current" ? current.id : undefined);
    if (result.ok) onDone();
    else setProblem(result.error);
  };
  return (
    <form className={styles["form"]} onSubmit={submit} noValidate>
      <label className={styles["field"]}>
        <span className={styles["legend"]}>Name</span>
        <input
          className={styles["input"]}
          value={name}
          // eslint-disable-next-line jsx-a11y/no-autofocus
          autoFocus
          autoComplete="off"
          aria-invalid={problem !== null}
          aria-describedby={problem === null ? undefined : "new-layout-error"}
          onChange={(event) => {
            setName(event.target.value);
            setProblem(null);
          }}
        />
      </label>
      <fieldset className={styles["field"]}>
        <legend className={styles["legend"]}>Start from</legend>
        <label className={styles["choice"]}>
          <input
            type="radio"
            name="new-layout-from"
            checked={from === "blank"}
            onChange={() => {
              setFrom("blank");
            }}
          />
          Blank
        </label>
        <label className={styles["choice"]}>
          <input
            type="radio"
            name="new-layout-from"
            checked={from === "current"}
            onChange={() => {
              setFrom("current");
            }}
          />
          Current layout ({current.name})
        </label>
      </fieldset>
      {problem !== null && (
        <p id="new-layout-error" role="alert" className={styles["inlineError"]}>
          {problem}
        </p>
      )}
      <div className={styles["buttons"]}>
        <Dialog.Close asChild>
          <Button>Cancel</Button>
        </Dialog.Close>
        <Button type="submit" variant="primary">
          Create
        </Button>
      </div>
    </form>
  );
}

/** The New layout dialog (Radix: focus is trapped, Esc and Cancel close it and focus goes back to where it was opened). */
export function NewLayoutDialog({ ui, layouts, current }: NewProps) {
  return (
    <Dialog.Root open={ui.newOpen} onOpenChange={ui.setNewOpen}>
      <Dialog.Portal>
        <Dialog.Overlay className={styles["overlay"]} />
        <Dialog.Content className={styles["content"]} onCloseAutoFocus={ui.returnFocus}>
          <Dialog.Title className={styles["title"]}>New layout</Dialog.Title>
          <Dialog.Description className={styles["description"]}>
            Your layouts are saved on this computer.
          </Dialog.Description>
          <NewLayoutFormInner
            ui={ui}
            layouts={layouts}
            current={current}
            onDone={() => {
              ui.setNewOpen(false);
            }}
          />
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

interface ManageProps {
  ui: LayoutsUi;
  layouts: readonly Layout[];
  activeLayoutId: string;
  showActive: boolean;
}

const cards = (n: number): string => `${String(n)} ${n === 1 ? "card" : "cards"}`;

/**
 * SS: under a preset's saved copy in the manager, when the built-in has cards the copy lacks and that are new to it (see
 * `presetVersions.ts`): one plain line, "Add new cards" (adds only those, in free space; nothing removed or moved), Reset,
 * and "Keep as is" (stops offering these cards). A copy saved before versions were recorded says "may have changed"
 * until one of the three is pressed.
 */
function PresetChanges({ ui, layout }: { ui: LayoutsUi; layout: Layout }) {
  const known = usePresetVersions((s) => s.known[layout.id]);
  // review finding 2: a record made from an old copy is not a version: "may have changed" until you answer
  const sure = usePresetVersions((s) => recordIsSure(s, layout.id));
  const fresh = newPresetCards(layout, known);
  const [busy, setBusy] = useState(false);
  if (fresh.length === 0) return null;
  const id = `layout-changes-${layout.id}`;
  const text = !sure
    ? `The default may have changed: ${cards(fresh.length)} yours doesn't have`
    : `The default has changed: ${String(fresh.length)} new ${fresh.length === 1 ? "card" : "cards"}`;
  const disabled = !ui.canManage || busy;
  // review finding 4: the line goes away with the button pressed, so focus moves to the preset's own row
  const focusRow = (): void => {
    document
      .querySelector<HTMLElement>(`[role="dialog"] [data-layout-focus="${layout.id}"]`)
      ?.focus({ preventScroll: true });
  };
  return (
    <div className={styles["changes"]} role="group" aria-labelledby={id}>
      <p id={id} className={styles["changesText"]}>
        {text}
      </p>
      <div className={styles["changesButtons"]}>
        <Button
          variant="primary"
          disabled={disabled}
          onClick={() => {
            setBusy(true);
            void ui.actions.addPresetCards(layout.id).then((result) => {
              setBusy(false);
              if (result.ok) focusRow();
              else useLayoutNotice.getState().setError(result.error);
            });
          }}
        >
          Add new cards
        </Button>
        <Button
          disabled={disabled}
          onClick={() => {
            ui.actions.reset(layout.id);
            focusRow();
          }}
        >
          Reset
        </Button>
        <Button
          disabled={disabled}
          onClick={() => {
            usePresetVersions.getState().record(layout.id);
            focusRow();
          }}
        >
          Keep as is
        </Button>
      </div>
    </div>
  );
}

/** The same list as the sidebar's, in a dialog: where the collapsed sidebar and the top bar manage layouts. */
export function ManageLayoutsDialog({ ui, layouts, activeLayoutId, showActive }: ManageProps) {
  return (
    <Dialog.Root open={ui.manageOpen} onOpenChange={ui.setManageOpen}>
      <Dialog.Portal>
        <Dialog.Overlay className={styles["overlay"]} />
        <Dialog.Content
          className={styles["content"]}
          onCloseAutoFocus={ui.returnFocus}
          onEscapeKeyDown={(event) => {
            // Esc in the rename field cancels the rename only.
            if ((event.target as HTMLElement).hasAttribute("data-rename")) event.preventDefault();
          }}
        >
          <Dialog.Title className={styles["title"]}>Layouts</Dialog.Title>
          <Dialog.Description className={styles["description"]}>
            Open, rename, duplicate, reorder or delete your layouts.
          </Dialog.Description>
          <LayoutList
            ui={ui}
            layouts={layouts}
            activeLayoutId={activeLayoutId}
            showActive={showActive}
            scope="dialog"
            collapsed={false}
            onPick={(id) => {
              ui.select(id);
              ui.setManageOpen(false);
            }}
            rowExtra={(layout) =>
              layout.builtin === undefined ? null : <PresetChanges ui={ui} layout={layout} />
            }
          />
          {/* The page is hidden from assistive tech while a modal dialog is open: the Undo bar must be inside it. */}
          <LayoutNotices ui={ui} inline />
          <div className={styles["buttons"]}>
            <Dialog.Close asChild>
              <Button>Close</Button>
            </Dialog.Close>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

/** The Undo bar (a live region that is always there, so a screen reader hears it) and the error note. */
export function LayoutNotices({ ui, inline = false }: { ui: LayoutsUi; inline?: boolean }) {
  return (
    <div className={styles["notices"]} data-inline={inline ? "true" : undefined}>
      <div role="status" aria-label="Layout changes" className={styles["noticeRegion"]}>
        {ui.undo !== null && (
          <div className={styles["notice"]}>
            <span>{`Deleted “${ui.undo.name}”`}</span>
            <Button variant="primary" onClick={ui.undoRemove}>
              Undo
            </Button>
          </div>
        )}
      </div>
      {ui.error !== null && (
        <div role="alert" className={`${styles["notice"] ?? ""} ${styles["noticeError"] ?? ""}`}>
          <span>{ui.error}</span>
          <Button onClick={ui.dismissError}>Dismiss</Button>
        </div>
      )}
    </div>
  );
}
