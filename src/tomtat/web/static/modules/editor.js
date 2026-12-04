// Barrel module — gộp export từ các submodule chuyên biệt trong ./editor/
export {
  STEP_NAMES_VI,
  VERSION_SOURCE_VI,
  registerEnsureTrackingHandler,
  registerPreviewVersionHandler,
} from "./editor/context.js";
export {
  approveAndExport,
  autoSaveSilent,
  dismissStalePrompt,
  flushPendingAutoSave,
  initSelectionsFromState,
  onStyleChange,
  onToggleUnit,
  renderDocsUnits,
  renderEditor,
  renderFlagsAndStale,
  renderLabelSection,
  renderSummaryMeta,
  saveDraft,
  selectFile,
} from "./editor/core.js";
export {
  assembleFromSelections,
  renderChecks,
  renderJudge,
  runLiveCheck,
  scheduleCheck,
  selectionsPayload,
  updateUnitHighlights,
} from "./editor/checks.js";
export { openSplitUnitModal, resplitUnitsFromDocx } from "./editor/split.js";
export {
  applyUnitExcerpt,
  describeUnitDisplay,
  excerptsPayload,
  openExcerptModal,
  selectFullUnit,
} from "./editor/excerpt.js";
export {
  openManualDiscardModal,
  renderSuspiciousBanner,
  submitSuspiciousDecision,
} from "./editor/suspicious.js";
export {
  applyRerunOutcome,
  rerunStep,
  stopFileAI,
  syncAiRerunControlsUI,
  syncRerunButtonsState,
} from "./editor/rerun.js";
export {
  computePrevRollbackTarget,
  formatVersionTime,
  hasUnsavedVersionChanges,
  renderVersions,
  restoreVersion,
  rollbackPreviousVersion,
  syncVersionControls,
} from "./editor/versions.js";
