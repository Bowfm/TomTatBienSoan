// Điều khiển 4 nút AI chạy lại, chọn model/ghi chú, hàng chờ luồng và dừng chạy file
import {
  getEffectiveAllowedWorkers,
  loadFileList,
  renderFileList,
  renderRpdStatus,
  syncRunningProgressBar,
} from "../sidebar.js";
import { formatPauseVi, isStemBusy, isStemOutageQueued, isStemQueued, isStemRunning, store } from "../state.js";
import { $, api, showToast } from "../utils.js";
import { STALE_PART_NAMES_VI, STEP_NAMES_VI, editorCtx } from "./context.js";
import { initSelectionsFromState, renderEditor, selectFile } from "./core.js";
import { selectionsPayload } from "./checks.js";
import { excerptsPayload } from "./excerpt.js";
import { isCurrentSuspiciousBlocked } from "./suspicious.js";
import { syncVersionControls } from "./versions.js";

export function applyRerunOutcome(stem, step, labelVi, data) {
  if (!data) return;
  if (data.cancelled) {
    showToast(`⏹ Đã dừng '${labelVi}' cho ${stem}.docx.`, "warn");
  } else if (data.error) {
    showToast(data.error, true);
  } else if (step === "label") {
    const stale = (data.state && data.state.stale_steps) || data.stale_steps || [];
    if (data.label_changed && stale.length) {
      const partNames = stale.map((s) => STALE_PART_NAMES_VI[s] || STEP_NAMES_VI[s] || s);
      const prevLb = data.previous_label || "(trống)";
      const newLb = data.new_label || ((data.state && data.state.label && data.state.label.value) || "");
      showToast(
        `⚠️ Nhãn đổi từ '${prevLb}' sang '${newLb}' — cần chỉnh sửa lại: ${partNames.join(", ")}!`,
        "warn"
      );
    } else if (!data.label_changed) {
      const curLb = data.new_label || ((data.state && data.state.label && data.state.label.value) || "");
      showToast(
        curLb
          ? `✓ Đã chạy xong 'Gán nhãn' cho ${stem}.docx (nhãn không đổi: '${curLb}').`
          : `✓ Đã chạy xong '${labelVi}' cho ${stem}.docx!`
      );
    } else {
      showToast(`✓ Đã chạy xong '${labelVi}' cho ${stem}.docx!`);
    }
  } else if (data.judge_skipped_reason) {
    showToast(`✓ Đã chạy xong '${labelVi}' cho ${stem}.docx — ⚠️ ${data.judge_skipped_reason}`, "warn");
  } else {
    showToast(`✓ Đã chạy xong '${labelVi}' cho ${stem}.docx!`);
  }
}

export function syncAiRerunControlsUI() {
  const modelSel = $("sel-rerun-model");
  const resetBtn = $("btn-reset-rerun-model");
  if (modelSel) {
    const isLocked = Boolean(modelSel.value && modelSel.value !== "auto");
    if (modelSel.classList) modelSel.classList.toggle("is-locked", isLocked);
    if (resetBtn && resetBtn.classList) resetBtn.classList.toggle("hidden", !isLocked);
  }
  const noteInput = $("ai-note");
  const clearBtn = $("btn-clear-ai-note");
  if (noteInput) {
    const hasNote = Boolean(String(noteInput.value || "").trim());
    if (noteInput.classList) noteInput.classList.toggle("has-note", hasNote);
    if (clearBtn && clearBtn.classList) clearBtn.classList.toggle("hidden", !hasNote);
  }
}

export function syncRerunButtonsState() {
  const isRunning = isStemRunning(store.CURRENT_STEM);
  const isQueued = isStemQueued(store.CURRENT_STEM);
  const isBusy = isRunning || isQueued;
  const isStopping = Boolean(store.CURRENT_STEM && isBusy && store.STOPPING_STEMS.has(store.CURRENT_STEM));
  const suspBlocked = isCurrentSuspiciousBlocked(store.CURRENT_STATE);
  const suspInvalid = Boolean(store.CURRENT_STATE && store.CURRENT_STATE.suspicious_decision === "invalid");

  document.querySelectorAll("button[data-rerun]").forEach((b) => {
    if (b.dataset.defaultTitle === undefined) {
      b.dataset.defaultTitle = b.title || "";
    }
    b.disabled = isBusy || suspBlocked;
    if (suspBlocked) {
      b.title = "File đang ở trạng thái Nghi hủy — hãy xem file và xác nhận 'Hợp lệ' ở khung cảnh báo phía trên trước khi chạy AI.";
    } else if (b.dataset.defaultTitle) {
      b.title = b.dataset.defaultTitle;
    } else {
      b.removeAttribute("title");
    }
  });
  for (const ctrlId of ["sel-rerun-model", "btn-reset-rerun-model", "ai-note", "btn-clear-ai-note"]) {
    const ctrlEl = $(ctrlId);
    if (ctrlEl) ctrlEl.disabled = isBusy || suspBlocked;
  }
  syncAiRerunControlsUI();
  document.querySelectorAll("button[data-stale-rerun], button[data-stale-dismiss]").forEach((b) => {
    b.disabled = isBusy || suspBlocked;
  });
  document.querySelectorAll("#suspicious-review-banner button[data-susp-act]").forEach((b) => {
    b.disabled = isBusy;
  });
  const manualDiscardBtn = $("btn-manual-discard");
  if (manualDiscardBtn) {
    const stCur = store.CURRENT_STATE;
    const isSuspCur = Boolean(stCur && stCur.is_suspicious);
    const decCur = (stCur && stCur.suspicious_decision) || "";
    manualDiscardBtn.classList.toggle("hidden", !stCur || decCur === "invalid" || (isSuspCur && !decCur));
    manualDiscardBtn.disabled = isBusy;
  }
  const resplitBtn = $("btn-resplit-units");
  if (resplitBtn) {
    resplitBtn.disabled = isBusy;
  }
  document.querySelectorAll(".btn-unit-split, .btn-unit-full, .btn-unit-excerpt").forEach((b) => {
    b.disabled = isBusy;
  });
  const stopFileBtn = $("btn-stop-file-ai");
  if (stopFileBtn) {
    stopFileBtn.classList.toggle("hidden", !isBusy);
    stopFileBtn.disabled = !isBusy || isStopping;
    stopFileBtn.textContent = isStopping ? "⏳ Đang dừng..." : isQueued ? "⏹ Hủy chờ AI" : "⏹ Dừng AI";
  }
  const approveBtn = $("btn-approve");
  if (approveBtn && store.CURRENT_STATE) {
    const nErr = ((store.CURRENT_STATE.checks || {}).n_errors || 0);
    approveBtn.disabled = isBusy || nErr > 0 || suspInvalid;
  }
  syncRunningProgressBar();
  syncVersionControls();
  const pill = $("cur-status");
  if (!pill) return;
  if (isRunning) {
    if (isStopping) {
      pill.textContent = "⏳ Đang dừng...";
    } else {
      const curStep =
        (store.RUNNING_STEPS && store.RUNNING_STEPS[store.CURRENT_STEM]) ||
        (store.CURRENT_STATE && store.CURRENT_STATE.current_step) ||
        "";
      const stepVi = STEP_NAMES_VI[curStep] || "";
      pill.textContent = stepVi ? `⏳ Đang chạy (${stepVi})...` : "⏳ Đang chạy AI...";
    }
    pill.className = "status-pill st-running";
  } else if (isQueued) {
    if (isStopping) {
      pill.textContent = "⏳ Đang dừng...";
    } else if (isStemOutageQueued(store.CURRENT_STEM)) {
      const qStep = (store.QUEUED_STEPS && store.QUEUED_STEPS[store.CURRENT_STEM]) || "";
      const stepVi = STEP_NAMES_VI[qStep] || "";
      const remS = Number((store.QUEUED_OUTAGE_S || {})[store.CURRENT_STEM] || 0);
      const remText = remS > 0 ? formatPauseVi(remS) : "sắp thăm dò";
      pill.textContent = stepVi
        ? `⏸ Chờ bão 503 (${remText}) — ${stepVi}`
        : `⏸ Chờ bão 503 (${remText})...`;
    } else {
      const qStep = (store.QUEUED_STEPS && store.QUEUED_STEPS[store.CURRENT_STEM]) || "";
      const stepVi = STEP_NAMES_VI[qStep] || "";
      const qPos = store.QUEUED_POSITIONS ? store.QUEUED_POSITIONS[store.CURRENT_STEM] : 0;
      pill.textContent = stepVi
        ? `⏳ Đang chờ lượt${qPos ? ` #${qPos}` : ""} (${stepVi})...`
        : `⏳ Đang chờ lượt${qPos ? ` #${qPos}` : ""}...`;
    }
    pill.className = "status-pill st-queued";
  } else if (store.CURRENT_STATE) {
    pill.textContent = store.CURRENT_STATE.status_vi;
    pill.className = `status-pill st-${store.CURRENT_STATE.status}`;
  }
}

export async function stopFileAI(targetStem = null) {
  const stem = typeof targetStem === "string" && targetStem ? targetStem : store.CURRENT_STEM;
  if (!stem) return;
  if (store.STOPPING_STEMS.has(stem)) return;
  store.STOPPING_STEMS.add(stem);
  renderFileList();
  syncRerunButtonsState();
  try {
    const res = await api(`/api/file/${encodeURIComponent(stem)}/stop`, { method: "POST" });
    if (res && res.was_queued) {
      const pend = store.PENDING_RERUN_JOBS.get(stem);
      if (pend && pend.jobId) store.SEEN_RERUN_JOB_IDS.add(pend.jobId);
      store.PENDING_RERUN_JOBS.delete(stem);
      store.STOPPING_STEMS.delete(stem);
      store.LOCAL_QUEUED_STEMS.delete(stem);
      store.QUEUED_STEMS.delete(stem);
      store.QUEUED_OUTAGE_STEMS.delete(stem);
      delete store.QUEUED_OUTAGE_S[stem];
      delete store.QUEUED_STEPS[stem];
      delete store.QUEUED_POSITIONS[stem];
      await loadFileList(true);
      if (store.CURRENT_STEM === stem) {
        await selectFile(stem, { silent: true });
      }
      showToast(res.message || `Đã hủy chờ lượt chạy AI cho ${stem}.docx.`, "warn");
    } else if (res && res.stopped) {
      showToast(res.message || `Đã gửi yêu cầu dừng chạy AI cho ${stem}.docx.`, "warn");
    } else {
      const pend = store.PENDING_RERUN_JOBS.get(stem);
      if (pend && pend.jobId) store.SEEN_RERUN_JOB_IDS.add(pend.jobId);
      store.PENDING_RERUN_JOBS.delete(stem);
      store.STOPPING_STEMS.delete(stem);
      store.LOCAL_RERUN_STEMS.delete(stem);
      store.LOCAL_QUEUED_STEMS.delete(stem);
      store.RUNNING_STEMS.delete(stem);
      store.QUEUED_STEMS.delete(stem);
      store.QUEUED_OUTAGE_STEMS.delete(stem);
      delete store.QUEUED_OUTAGE_S[stem];
      delete store.RUNNING_STEPS[stem];
      delete store.QUEUED_STEPS[stem];
      delete store.QUEUED_POSITIONS[stem];
      await loadFileList(true);
      if (store.CURRENT_STEM === stem) {
        await selectFile(stem, { silent: true });
      }
      showToast((res && res.message) || `File ${stem}.docx hiện không còn chạy AI.`);
    }
  } catch (err) {
    store.STOPPING_STEMS.delete(stem);
    showToast(err.message, true);
  } finally {
    renderFileList();
    syncRerunButtonsState();
  }
}

export async function rerunStep(step, targetStem = null) {
  const skipAiControls = editorCtx.skipNextAiControls;
  editorCtx.skipNextAiControls = false;
  const stem = typeof targetStem === "string" && targetStem ? targetStem : store.CURRENT_STEM;
  if (!stem) return;
  const isCurrentFile = stem === store.CURRENT_STEM;
  if (isStemBusy(stem)) {
    showToast(`File ${stem}.docx đang chạy hoặc đang chờ lượt AI, vui lòng đợi hoàn tất.`, true);
    return;
  }
  if (step !== "inspect" && isCurrentFile && isCurrentSuspiciousBlocked(store.CURRENT_STATE)) {
    showToast(
      `⚠️ File ${stem}.docx đang nghi hủy và chưa được xác nhận hợp lệ. Hãy xem nội dung và chọn 'Hợp lệ' ở khung cảnh báo phía trên trước khi chạy AI!`,
      "warn"
    );
    return;
  }
  const curStyleVal = isCurrentFile && $("sel-style") ? $("sel-style").value.trim() : "";
  const curExtractVal = isCurrentFile && $("txt-extract") ? $("txt-extract").value.trim() : "";
  if (step === "from_extract" && !curStyleVal) {
    showToast(
      "⚠️ Chưa có nhãn phong cách để chạy từ bước Trích chọn. Hãy chọn phong cách hoặc chạy AI Gán nhãn trước!",
      "warn"
    );
    return;
  }
  if (step === "from_abstract") {
    if (!curStyleVal) {
      showToast(
        "⚠️ Chưa có nhãn phong cách để chạy từ bước Biên soạn. Hãy chọn phong cách hoặc chạy AI Gán nhãn trước!",
        "warn"
      );
      return;
    }
    if (!curExtractVal) {
      showToast(
        "⚠️ Chưa có Bản trích chọn để chạy từ bước Biên soạn. Hãy chọn câu hoặc chạy bước Trích chọn trước!",
        "warn"
      );
      return;
    }
  }
  if (isCurrentFile) {
    clearTimeout(editorCtx.checkTimer);
    editorCtx.checkTimer = null;
    ++editorCtx.autoSaveSeq;
  }
  const labelVi = STEP_NAMES_VI[step] || step;

  const chkMock = $("chk-mock");
  const selConc = $("sel-concurrency");
  const rawConc = selConc ? selConc.value : "auto";
  const concurrencyVal = rawConc === "auto" ? "auto" : Number(rawConc) || "auto";
  const reqPayload = {
    step,
    restart: step === "all",
    async: true,
    concurrency: concurrencyVal,
    mock: chkMock ? chkMock.checked : false,
    ignore_mismatch: true,
  };
  let lockedModelVal = "";
  if (isCurrentFile) {
    if ($("sel-style")) reqPayload.style = $("sel-style").value;
    if ($("txt-extract")) reqPayload.extract = $("txt-extract").value;
    if ($("txt-abstract")) reqPayload.abstract = $("txt-abstract").value;
    if (step === "abstract" || step === "from_abstract" || step === "judge") {
      reqPayload.selections = selectionsPayload();
      reqPayload.excerpts = excerptsPayload();
      reqPayload.custom_edited = store.CUSTOM_EDITED;
    }
    if (!skipAiControls) {
      const noteEl = $("ai-note");
      const noteVal = noteEl ? String(noteEl.value || "").trim() : "";
      if (noteVal) {
        reqPayload.note = noteVal;
      }
      const modelEl = $("sel-rerun-model");
      const modelVal = modelEl ? String(modelEl.value || "auto").trim() : "auto";
      if (modelVal && modelVal !== "auto") {
        reqPayload.model = modelVal;
        lockedModelVal = modelVal;
      }
    }
  }
  const modelTag = lockedModelVal ? ` [🔒 ${lockedModelVal}]` : "";

  const maxAllowed = Math.max(1, getEffectiveAllowedWorkers() || 3);
  const looksOutagePaused =
    !lockedModelVal &&
    step !== "inspect" &&
    step !== "judge" &&
    Number(store.OUTAGE_PAUSE_REMAINING_S || 0) > 0;
  const looksFull =
    looksOutagePaused ||
    store.RUNNING_STEMS.size >= maxAllowed ||
    store.QUEUED_STEMS.size > 0;
  const initStep =
    step === "all"
      ? "inspect"
      : step === "extract_abstract" || step === "from_extract"
        ? "extract"
        : step === "from_abstract"
          ? "abstract"
          : step;

  store.STOPPING_STEMS.delete(stem);
  if (looksFull) {
    store.LOCAL_QUEUED_STEMS.add(stem);
    store.QUEUED_STEMS.add(stem);
    store.QUEUED_STEPS[stem] = step;
    store.QUEUED_POSITIONS[stem] = store.QUEUED_STEMS.size;
    if (looksOutagePaused) {
      store.QUEUED_OUTAGE_STEMS.add(stem);
      store.QUEUED_OUTAGE_S[stem] = Number(store.OUTAGE_PAUSE_REMAINING_S || 0);
    }
  } else {
    store.LOCAL_RERUN_STEMS.add(stem);
    store.RUNNING_STEMS.add(stem);
    store.RUNNING_STEPS[stem] = initStep;
  }
  renderFileList();
  syncRunningProgressBar();
  syncRerunButtonsState();

  try {
    const data = await api(`/api/file/${encodeURIComponent(stem)}/rerun`, {
      method: "POST",
      body: JSON.stringify(reqPayload),
    });
    store.LOCAL_RERUN_STEMS.delete(stem);
    store.LOCAL_QUEUED_STEMS.delete(stem);

    if (data && data.accepted) {
      if (data.allowed_workers) {
        store.ALLOWED_WORKERS = Number(data.allowed_workers);
      }
      const recent = data.batch_status && data.batch_status.recent_rerun_results
        ? data.batch_status.recent_rerun_results[stem]
        : null;
      if (recent && recent.job_id === data.job_id) {
        store.SEEN_RERUN_JOB_IDS.add(data.job_id);
        store.RUNNING_STEMS.delete(stem);
        store.QUEUED_STEMS.delete(stem);
        store.QUEUED_OUTAGE_STEMS.delete(stem);
        delete store.QUEUED_OUTAGE_S[stem];
        delete store.RUNNING_STEPS[stem];
        delete store.QUEUED_STEPS[stem];
        delete store.QUEUED_POSITIONS[stem];
        if (data.batch_status && data.batch_status.rpd_status) {
          renderRpdStatus(data.batch_status.rpd_status);
        }
        await loadFileList(true);
        if (store.CURRENT_STEM === stem) {
          await selectFile(stem, { silent: true, onlyIfCurrent: true, skipSidebarRender: true });
        }
        applyRerunOutcome(stem, step, labelVi, recent);
        return;
      }

      store.PENDING_RERUN_JOBS.set(stem, {
        jobId: data.job_id,
        step,
        labelVi,
        notifiedStart: !data.queued,
        notifiedOutage: Boolean(data.outage_paused),
      });
      if (data.queued) {
        store.RUNNING_STEMS.delete(stem);
        delete store.RUNNING_STEPS[stem];
        store.QUEUED_STEMS.add(stem);
        store.QUEUED_STEPS[stem] = step;
        store.QUEUED_POSITIONS[stem] = data.queue_position || 1;
        if (data.outage_paused) {
          const remS = Number(data.outage_pause_remaining_s || 0);
          store.QUEUED_OUTAGE_STEMS.add(stem);
          store.QUEUED_OUTAGE_S[stem] = remS;
          if (!store.BATCH_ACTIVE && remS > 0) {
            store.OUTAGE_PAUSE_REMAINING_S =
              store.OUTAGE_PAUSE_REMAINING_S > 0
                ? Math.min(store.OUTAGE_PAUSE_REMAINING_S, remS)
                : remS;
          }
          showToast(
            `⏸ Đang tạm nghỉ bão 503 Google${remS > 0 ? ` (còn ${formatPauseVi(remS)})` : ""} — '${labelVi}' cho ${stem}.docx đã vào hàng chờ (#${store.QUEUED_POSITIONS[stem]}) và sẽ tự thăm dò lại khi hết hạ nhiệt.`,
            "warn"
          );
        } else {
          store.QUEUED_OUTAGE_STEMS.delete(stem);
          delete store.QUEUED_OUTAGE_S[stem];
          const activeW = Number(data.active_workers || store.ALLOWED_WORKERS || 3);
          const allowW = Number(data.allowed_workers || store.ALLOWED_WORKERS || 3);
          const customQueueReason = String(data.queue_reason || "").trim();
          const capPrefix = customQueueReason || `Đang chạy đủ ${activeW}/${allowW} luồng AI`;
          showToast(
            `⏳ ${capPrefix} — '${labelVi}'${modelTag} cho ${stem}.docx đã vào hàng chờ (#${store.QUEUED_POSITIONS[stem]}) và sẽ tự chạy khi có luồng rảnh.`,
            "warn"
          );
        }
      } else {
        store.QUEUED_STEMS.delete(stem);
        store.QUEUED_OUTAGE_STEMS.delete(stem);
        delete store.QUEUED_OUTAGE_S[stem];
        delete store.QUEUED_STEPS[stem];
        delete store.QUEUED_POSITIONS[stem];
        store.RUNNING_STEMS.add(stem);
        store.RUNNING_STEPS[stem] = initStep;
        showToast(`⏳ Đang chạy '${labelVi}'${modelTag} cho ${stem}.docx...`);
      }
      renderFileList();
      syncRunningProgressBar();
      syncRerunButtonsState();
      if (editorCtx.ensureTrackingHandler) {
        editorCtx.ensureTrackingHandler();
      }
      return;
    }

    // Fallback xử lý đồng bộ (giữ tương thích nếu server trả về trực tiếp kết quả)
    if (data.rpd_status) {
      renderRpdStatus(data.rpd_status);
    }
    store.STOPPING_STEMS.delete(stem);
    store.RUNNING_STEMS.delete(stem);
    store.QUEUED_STEMS.delete(stem);
    store.QUEUED_OUTAGE_STEMS.delete(stem);
    delete store.QUEUED_OUTAGE_S[stem];
    delete store.RUNNING_STEPS[stem];
    delete store.QUEUED_STEPS[stem];
    delete store.QUEUED_POSITIONS[stem];
    if (store.CURRENT_STEM === stem && data.state) {
      store.CURRENT_STATE = data.state;
      store.CURRENT_UNITS = data.units || store.CURRENT_UNITS;
      store.CUSTOM_EDITED = Boolean((store.CURRENT_STATE.extract || {}).custom_edited);
      initSelectionsFromState();
      renderEditor(data.versions || []);
    }
    await loadFileList(true);
    applyRerunOutcome(stem, step, labelVi, data);
  } catch (err) {
    store.STOPPING_STEMS.delete(stem);
    store.LOCAL_RERUN_STEMS.delete(stem);
    store.LOCAL_QUEUED_STEMS.delete(stem);
    const alreadyRunning = err && (err.status === 409 || (err.data && err.data.already_running));
    if (!alreadyRunning) {
      store.RUNNING_STEMS.delete(stem);
      store.QUEUED_STEMS.delete(stem);
      store.QUEUED_OUTAGE_STEMS.delete(stem);
      delete store.QUEUED_OUTAGE_S[stem];
      delete store.RUNNING_STEPS[stem];
      delete store.QUEUED_STEPS[stem];
      delete store.QUEUED_POSITIONS[stem];
    }
    await loadFileList(true);
    if (store.CURRENT_STEM === stem) {
      await selectFile(stem, { silent: true });
    }
    showToast(err.message, true);
  } finally {
    syncRerunButtonsState();
  }
}

