// Điểm khởi chạy giao diện duyệt bài (ES Module Entry Point)
import { runPendingFiles, runPendingJudgeFiles, startBatchPolling, startBatchPollingFallback, stopBatch, uploadFiles } from "./modules/batch.js";
import {
  approveAndExport,
  onStyleChange,
  openManualDiscardModal,
  rerunStep,
  resplitUnitsFromDocx,
  rollbackPreviousVersion,
  saveDraft,
  scheduleCheck,
  stopFileAI,
  syncAiRerunControlsUI,
  syncVersionControls,
} from "./modules/editor.js";
import {
  closePreviewModal,
  initUpdateChecker,
  openArchiveModal,
  openEvalOptModal,
  openLogsModal,
  openMemoryModal,
  openPreviewModal,
  openRpdModal,
  openVersionsModal,
} from "./modules/modals.js";
import {
  openProxyConfigModal,
  probeProxyStatus,
  registerProxyLockChangedHandler,
  switchLLMProvider,
  syncProxyChromeDbsc,
  toggleProJudgeBackfill,
} from "./modules/provider.js";
import {
  approvedFiles,
  deleteFiles,
  isApprovedStatus,
  loadFileList,
  moveFile,
  renderFileList,
  syncPoolScalingUI,
  syncRunningProgressBar,
} from "./modules/sidebar.js";
import { store } from "./modules/state.js";
import { $, api } from "./modules/utils.js";

window.addEventListener("DOMContentLoaded", () => {
  $("btn-add-files").addEventListener("click", () => $("file-upload-input").click());
  $("file-upload-input").addEventListener("change", (e) => uploadFiles(e.target.files, false));
  $("btn-run-pending").addEventListener("click", runPendingFiles);
  if ($("btn-run-judge-pending")) {
    $("btn-run-judge-pending").addEventListener("click", runPendingJudgeFiles);
  }
  if ($("chk-pro-judge-backfill")) {
    $("chk-pro-judge-backfill").addEventListener("change", (e) => {
      toggleProJudgeBackfill(Boolean(e.target.checked));
    });
  }

  if ($("btn-clear-all")) {
    $("btn-clear-all").addEventListener("click", () => {
      if (!store.FILES.length) return;
      deleteFiles(
        "all",
        [],
        `Bạn có chắc muốn XÓA TẤT CẢ ${store.FILES.length} file (cả Chờ duyệt và Đã duyệt) để bắt đầu ngày làm việc mới?\n\n(An toàn: các file đã duyệt/đã có nháp sẽ được tự động sao lưu vào archive/YYYY-MM-DD-[số file]file/ trước khi xóa.)`
      );
    });
  }
  if ($("btn-clear-pending")) {
    $("btn-clear-pending").addEventListener("click", () => {
      const n = store.FILES.filter((r) => !isApprovedStatus(r.status)).length;
      if (!n) return;
      deleteFiles(
        "pending",
        [],
        `Bạn có chắc muốn xóa tất cả ${n} file trong cột Chờ duyệt?\n\n(Các file đã có nháp sẽ được tự động sao lưu vào archive/YYYY-MM-DD-[số file]file/ trước khi xóa.)`
      );
    });
  }
  if ($("btn-clear-approved")) {
    $("btn-clear-approved").addEventListener("click", () => {
      const n = approvedFiles().length;
      if (!n) return;
      deleteFiles(
        "approved",
        [],
        `Bạn có chắc muốn xóa tất cả ${n} file trong cột Đã duyệt (sẽ xóa khỏi workspace/output/ sau khi tự động sao lưu vào archive/YYYY-MM-DD-[số file]file/)?`
      );
    });
  }
  if ($("btn-stop-batch")) {
    $("btn-stop-batch").addEventListener("click", stopBatch);
  }
  if ($("btn-stop-file-ai")) {
    $("btn-stop-file-ai").addEventListener("click", () => stopFileAI());
  }
  $("filter-status").addEventListener("change", renderFileList);
  if ($("sel-concurrency")) {
    $("sel-concurrency").addEventListener("change", () => syncRunningProgressBar());
  }
  const btnSort = $("btn-toggle-sort");
  if (btnSort) {
    btnSort.addEventListener("click", () => {
      store.SORT_ORDER = store.SORT_ORDER === "desc" ? "asc" : "desc";
      btnSort.textContent = store.SORT_ORDER === "desc" ? "🔻 Cuối lên đầu" : "🔺 Đầu lên trước";
      btnSort.title = store.SORT_ORDER === "desc"
        ? "Đang hiển thị file cuối lên đầu (nhấn để đổi sang đầu lên trước)"
        : "Đang hiển thị file đầu lên trước (nhấn để đổi sang cuối lên đầu)";
      renderFileList();
    });
  }
  $("sel-style").addEventListener("change", onStyleChange);
  $("txt-extract").addEventListener("input", () => {
    store.CUSTOM_EDITED = true;
    syncVersionControls();
    scheduleCheck();
  });
  $("txt-abstract").addEventListener("input", () => {
    syncVersionControls();
    scheduleCheck();
  });
  if ($("btn-save")) $("btn-save").addEventListener("click", saveDraft);
  if ($("btn-resplit-units")) $("btn-resplit-units").addEventListener("click", resplitUnitsFromDocx);
  if ($("btn-rollback-prev")) $("btn-rollback-prev").addEventListener("click", rollbackPreviousVersion);
  if ($("btn-versions-modal")) $("btn-versions-modal").addEventListener("click", () => openVersionsModal(null));
  if ($("version-note")) {
    $("version-note").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        saveDraft();
      }
    });
  }
  $("btn-approve").addEventListener("click", () => approveAndExport(false));
  if ($("btn-manual-discard")) $("btn-manual-discard").addEventListener("click", openManualDiscardModal);
  if ($("btn-memory-modal")) $("btn-memory-modal").addEventListener("click", openMemoryModal);
  if ($("btn-eval-opt-modal")) $("btn-eval-opt-modal").addEventListener("click", () => openEvalOptModal("overview"));
  if ($("btn-archive-modal")) $("btn-archive-modal").addEventListener("click", () => openArchiveModal("batches"));
  if ($("btn-quick-archive")) $("btn-quick-archive").addEventListener("click", () => openArchiveModal("batches"));
  if ($("mode-badge")) {
    $("mode-badge").addEventListener("click", openMemoryModal);
    $("mode-badge").addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        openMemoryModal();
      }
    });
  }
  if ($("btn-logs")) $("btn-logs").addEventListener("click", () => openLogsModal());
  if ($("btn-rpd-details")) $("btn-rpd-details").addEventListener("click", () => openRpdModal("ALL"));
  if ($("btn-provider-gemini")) {
    $("btn-provider-gemini").addEventListener("click", () =>
      switchLLMProvider("gemini", () => loadFileList(true))
    );
  }
  if ($("btn-provider-proxy")) {
    $("btn-provider-proxy").addEventListener("click", () =>
      switchLLMProvider("openai_compat", () => loadFileList(true))
    );
  }
  if ($("btn-proxy-sync-chrome")) {
    $("btn-proxy-sync-chrome").addEventListener("click", () =>
      syncProxyChromeDbsc($("btn-proxy-sync-chrome"))
    );
  }
  if ($("btn-proxy-probe")) {
    $("btn-proxy-probe").addEventListener("click", () => probeProxyStatus(false));
  }
  if ($("btn-proxy-config")) {
    $("btn-proxy-config").addEventListener("click", () =>
      openProxyConfigModal(() => loadFileList(true))
    );
  }
  registerProxyLockChangedHandler((res) => {
    if (res && res.pool_scaling) {
      syncPoolScalingUI(res.pool_scaling, { preserveAllowedWorkers: res.allowed_workers != null });
    }
    if (res && res.allowed_workers != null) {
      store.ALLOWED_WORKERS = Number(res.allowed_workers);
    }
    syncRunningProgressBar();
  });
  if ($("rpd-models-list")) {
    $("rpd-models-list").addEventListener("click", (e) => {
      const pill = e.target.closest(".rpd-pill[data-model]");
      if (pill) openRpdModal(pill.dataset.model);
    });
    $("rpd-models-list").addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        const pill = e.target.closest(".rpd-pill[data-model]");
        if (pill) {
          e.preventDefault();
          openRpdModal(pill.dataset.model);
        }
      }
    });
  }

  initUpdateChecker();
  $("btn-preview").addEventListener("click", openPreviewModal);
  $("btn-close-preview").addEventListener("click", closePreviewModal);
  $("preview-close-bg").addEventListener("click", closePreviewModal);

  document.querySelectorAll("button[data-rerun]").forEach((btn) => {
    btn.addEventListener("click", () => rerunStep(btn.dataset.rerun));
  });
  if ($("sel-rerun-model")) {
    $("sel-rerun-model").addEventListener("change", syncAiRerunControlsUI);
  }
  if ($("btn-reset-rerun-model")) {
    $("btn-reset-rerun-model").addEventListener("click", () => {
      if ($("sel-rerun-model")) $("sel-rerun-model").value = "auto";
      syncAiRerunControlsUI();
    });
  }
  if ($("ai-note")) {
    $("ai-note").addEventListener("input", syncAiRerunControlsUI);
  }
  if ($("btn-clear-ai-note")) {
    $("btn-clear-ai-note").addEventListener("click", () => {
      const el = $("ai-note");
      if (el) {
        el.value = "";
        el.focus();
      }
      syncAiRerunControlsUI();
    });
  }
  syncAiRerunControlsUI();

  window.addEventListener("keydown", (e) => {
    if (e.altKey && e.key === "ArrowDown") {
      e.preventDefault();
      moveFile(1);
    } else if (e.altKey && e.key === "ArrowUp") {
      e.preventDefault();
      moveFile(-1);
    }
  });

  loadFileList(false).then(() => {
    if (store.LLM_PROVIDER === "openai_compat") {
      probeProxyStatus(true);
    }
  });
  api("/api/batch/status")
    .then((st) => {
      if (st && st.active) {
        startBatchPolling();
      } else if (
        st &&
        ((Array.isArray(st.all_running) && st.all_running.length > 0) ||
          (Array.isArray(st.queued_rerun_stems) && st.queued_rerun_stems.length > 0))
      ) {
        startBatchPollingFallback();
      }
    })
    .catch(() => {});
});
