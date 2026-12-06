export { ConfirmDialog, EditBar, EditButton } from "./edit/EditBar";
export { selectDirty, useEditStore } from "./edit/store";
export { LayoutGrid, useColumnMode } from "./LayoutGrid";
export { buildDocument, LAYOUTS_KEY, saveLayouts, useLayoutsSync } from "./api";
export { overlaps, stackedPlacement, stackForNarrow, validateLayout, type ColumnMode } from "./geometry";
export { migrateV1toV2, UNKNOWN_WIDGET_ROWS } from "./migrate";
export { AGENTS_LAYOUT_ID, DEFAULT_LAYOUT_ID, OVERVIEW, PRESETS } from "./presets";
export {
  layoutItemSchema,
  layoutItemV2Schema,
  layoutSchema,
  layoutsDocumentSchema,
  layoutV2Schema,
  toWireLayout,
  type Layout,
  type LayoutItem,
  type LayoutItemV1,
  type LayoutsDocument,
  type LayoutV1,
  type LayoutV2,
} from "./schema";
export {
  createLayoutStore,
  loadLayouts,
  mergeSavedLayouts,
  presetIdMoves,
  selectActiveLayout,
  useLayoutStore,
  type LayoutState,
} from "./store";
export {
  createLayoutActions,
  layoutActionsFor,
  layoutSaveError,
  useLayoutNotice,
  type LayoutActions,
  type Saver,
} from "./actions";
export { PRESET_VERSIONS_KEY, recordIsSure, usePresetVersions } from "./presetVersions";
export { presetVersion } from "./presets";
export {
  checkName,
  isEdited,
  newPresetCards,
  MAX_LAYOUTS,
  MAX_NAME,
  savableLayouts,
  userLayouts,
  type LayoutsState,
  type OpResult,
  type Removed,
} from "./manage";
