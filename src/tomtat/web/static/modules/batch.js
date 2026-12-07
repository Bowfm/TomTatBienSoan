// Tải lên file .docx, chạy AI hàng loạt, và theo dõi tiến độ qua SSE (kèm fallback polling)
import {
  STEP_NAMES_VI,
  applyRerunOutcome,
  flushPendingAutoSave,
  registerEnsureTrackingHandler,
  selectFile,
  syncRerunButtonsState,
} from "./editor.js";
import {
  isApprovedStatus,
  isRowNeedsJudge,
  isRowStaleAbstract,
  isRowSuspiciousBlocked,
  isRowUnprocessed,
  loadFileList,
  pendingFiles,
  registerStopJudgeBatchHandler,
  renderFileList,
  renderRpdStatus,
  sortFiles,
  syncPoolScalingUI,
  syncRunningProgressBar,
} from "./sidebar.js";
import { renderProxyLiveAccounts, renderProxyModelOutages, syncProJudgeBackfillUI } from "./provider.js";
import { formatPauseVi, isStemBusy, store } from "./state.js";
import { $, api, showToast } from "./utils.js";

let BATCH_POLL_TIMER = null; // dự phòng polling khi trình duyệt/kết nối không hỗ trợ SSE
let BATCH_EVENTS = null;     // EventSource đang mở tới /api/batch/events
let POLL_IN_FLIGHT = false;
let LAST_BATCH_DONE = -1;
let LAST_BATCH_ERR = -1;
let LAST_JUDGE_DONE = -1;
let LAST_JUDGE_ERR = -1;
let LAST_CURRENT_UPDATED = "";
let LAST_RUNNING_KEY = "";
let LAST_QUEUED_KEY = "";
let LAST_OUTAGE_TICK_KEY = "";
let WAS_BATCH_ACTIVE = false;
let WAS_PIPELINE_ACTIVE = false;
let WAS_JUDGE_ACTIVE = false;
let LAST_ACTIVE_BATCH_MODE = "pipeline";
let SEEN_PIPELINE_FINISH_SEQ = 0;
let SEEN_JUDGE_FINISH_SEQ = 0;

export async function uploadFiles(fileList, overwrite = false) {
  const filesArr = Array.from(fileList || []);
  if (!filesArr.length) return;
  filesArr.sort((a, b) => {
    const cmp = (a.name || "").localeCompare(b.name || "", undefined, { numeric: true, sensitivity: "base" });
    return store.SORT_ORDER === "desc" ? -cmp : cmp;
  });
  $("file-upload-input").value = "";

  const runNow = $("chk-run-on-upload") ? $("chk-run-on-upload").checked : false;
  const useMock = $("chk-mock") ? $("chk-mock").checked : false;

  const fd = new FormData();
  for (const f of filesArr) {
    fd.append("files", f);
  }
  fd.append("run_now", "false");
  fd.append("mock", useMock ? "true" : "false");
  fd.append("overwrite", overwrite ? "true" : "false");

  showToast(`Đang thêm ${filesArr.length} file vào danh sách...`);
  try {
    const res = await fetch("/api/upload", { method: "POST", body: fd });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.error || `Lỗi HTTP ${res.status}`);
    }
    if (data.need_overwrite) {
      if (window.confirm(data.message)) {
        await uploadFiles(filesArr, true);
      } else {
        await loadFileList(true);
      }
      return;
    }

    await loadFileList(true);
    const suspSet = new Set(data.suspicious_stems || []);
    const rowByStem = new Map(
      (store.FILES || []).map((r) => [r.file.replace(/\.docx$/i, ""), r])
    );
    const isUploadedSuspBlocked = (s) => suspSet.has(s) || isRowSuspiciousBlocked(rowByStem.get(s));

    if (data.stems && data.stems.length > 0) {
      const allPendingRows = sortFiles((store.FILES || []).filter((r) => !isApprovedStatus(r.status)));
      const orderedStems = allPendingRows
        .map((r) => r.file.replace(/\.docx$/i, ""))
        .filter((s) => data.stems.includes(s));
      const allOrdered = orderedStems.length
        ? orderedStems
        : [...data.stems].sort((a, b) => {
          const cmp = a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" });
          return store.SORT_ORDER === "desc" ? -cmp : cmp;
        });
      const runnableStems = allOrdered.filter((s) => !isUploadedSuspBlocked(s));
      const heldSuspStems = allOrdered.filter((s) => isUploadedSuspBlocked(s));

      const focusStem = heldSuspStems.length > 0 && runnableStems.length === 0
        ? heldSuspStems[0]
        : data.stems[0];
      await selectFile(focusStem);

      if (runNow) {
        if (runnableStems.length > 0) {
          await runBatchOnServer(allOrdered, useMock);
          if (heldSuspStems.length > 0) {
            showToast(
              `⚠️ Đã bỏ qua tự động chạy AI cho ${heldSuspStems.length} file nghi hủy (${heldSuspStems.map((s) => `${s}.docx`).join(", ")}). Khi bạn xem và chọn Hợp lệ, file sẽ tự chạy luôn!`,
              "warn"
            );
          }
        } else if (heldSuspStems.length > 0) {
          showToast(
            `⚠️ ${heldSuspStems.length} file vừa thêm có dấu hiệu NGHI HỦY nên KHÔNG tự động chạy AI. Vui lòng xem nội dung và quyết định có hợp lệ để chạy không!`,
            "warn"
          );
        }
      } else if (heldSuspStems.length > 0) {
        showToast(
          `⚠️ Đã thêm ${data.added.length} file, trong đó có ${heldSuspStems.length} file nghi hủy (sẽ không chạy tự động khi chưa xác nhận hợp lệ).`,
          "warn"
        );
      } else if (data.errors && data.errors.length > 0) {
        showToast(`Đã thêm (${data.added.length} file), có lưu ý: ${data.errors[0]}`, true);
      } else {
        showToast(`Đã thêm ${data.added.length} file vào cột Chờ duyệt.`);
      }
    } else if (data.errors && data.errors.length > 0) {
      showToast(`Đã thêm (${data.added.length} file), có lưu ý: ${data.errors[0]}`, true);
    } else {
      showToast(`Đã thêm ${data.added.length} file vào cột Chờ duyệt.`);
    }
  } catch (err) {
    showToast(err.message, true);
  }
}

export function setBatchProgress(text, judgeText = "") {
  syncRunningProgressBar(text || "", judgeText || "");
}

export async function runBatchOnServer(stems, useMock, opts = {}) {
  if (!stems || !stems.length) return;
  const selEl = $("sel-concurrency");
  const rawVal = selEl ? selEl.value : "auto";
  const concurrencyVal = rawVal === "auto" ? "auto" : Number(rawVal) || "auto";
  const body = {
    stems,
    concurrency: concurrencyVal,
    mock: useMock,
  };
  if (Array.isArray(opts.priorityStems) && opts.priorityStems.length > 0) {
    body.priority_stems = opts.priorityStems;
  }

  try {
    const res = await api("/api/batch/start", {
      method: "POST",
      body: JSON.stringify(body),
    });
    if (!res.ok) {
      showToast(res.message || "Không thể khởi động batch", res.already_in_batch ? false : true);
      return;
    }
    WAS_BATCH_ACTIVE = true;
    WAS_PIPELINE_ACTIVE = true;
    store.PIPELINE_BATCH_ACTIVE = true;
    store.BATCH_ACTIVE = true;
    if (res.merged_into_active_batch) {
      if (Array.isArray(res.enqueued) && res.enqueued.length > 0) {
        if (!(store.BATCH_PENDING_STEMS instanceof Set)) {
          store.BATCH_PENDING_STEMS = new Set();
        }
        for (const s of res.enqueued) {
          store.BATCH_PENDING_STEMS.add(s);
        }
      }
      showToast(res.message);
      syncRunningProgressBar();
      if (!BATCH_EVENTS && !BATCH_POLL_TIMER) {
        startBatchPolling();
      }
      return;
    }
    showToast(res.message);
    if (!BATCH_EVENTS && !BATCH_POLL_TIMER) {
      startBatchPolling();
    } else {
      syncRunningProgressBar();
    }
  } catch (err) {
    showToast(err.message, true);
  }
}

export async function stopJudgeBatch() {
  store.JUDGE_BATCH_STOPPED = true;
  syncRunningProgressBar();
  try {
    const res = await api("/api/batch/judge-stop", { method: "POST" });
    showToast(res.message || "⏹ Đã gửi yêu cầu dừng riêng đợt chấm bù G-Eval.", "warn");
  } catch (err) {
    store.JUDGE_BATCH_STOPPED = false;
    syncRunningProgressBar();
    showToast(err.message, true);
  }
}

export async function stopBatch() {
  for (const s of store.RUNNING_STEMS) {
    store.STOPPING_STEMS.add(s);
  }
  for (const s of store.QUEUED_STEMS) {
    store.STOPPING_STEMS.add(s);
  }
  if (store.BATCH_ACTIVE) {
    store.BATCH_STOPPED = true;
  }
  if (store.JUDGE_BATCH_ACTIVE) {
    store.JUDGE_BATCH_STOPPED = true;
  }
  renderFileList();
  syncRunningProgressBar();
  syncRerunButtonsState();
  try {
    const res = await api("/api/batch/stop", { method: "POST" });
    showToast(res.message || "Đã gửi yêu cầu dừng.", "warn");
  } catch (err) {
    for (const s of Array.from(store.STOPPING_STEMS)) {
      store.STOPPING_STEMS.delete(s);
    }
    store.BATCH_STOPPED = false;
    store.JUDGE_BATCH_STOPPED = false;
    renderFileList();
    syncRunningProgressBar();
    syncRerunButtonsState();
    showToast(err.message, true);
  }
}

export function stopBatchTracking() {
  if (BATCH_EVENTS) {
    BATCH_EVENTS.close();
    BATCH_EVENTS = null;
  }
  if (BATCH_POLL_TIMER) {
    clearInterval(BATCH_POLL_TIMER);
    BATCH_POLL_TIMER = null;
  }
  POLL_IN_FLIGHT = false;
}

export function ensureBatchStatusTracking() {
  if (BATCH_EVENTS || BATCH_POLL_TIMER) return;
  startBatchPollingFallback();
}

registerEnsureTrackingHandler(ensureBatchStatusTracking);
registerStopJudgeBatchHandler(stopJudgeBatch);

export async function handleBatchStatus(st) {
  if (!st) return;

  if (st.pool_scaling) {
    syncPoolScalingUI(st.pool_scaling, { preserveAllowedWorkers: Boolean(st.allowed_workers) });
  }
  if (st.allowed_workers) {
    store.ALLOWED_WORKERS = Number(st.allowed_workers);
  }
  if (st.rpd_status) {
    renderRpdStatus(st.rpd_status);
  }

  const prevRunning = new Set(store.RUNNING_STEMS);
  const prevQueued = new Set(store.QUEUED_STEMS);
  const prevOutageQueued = new Set(store.QUEUED_OUTAGE_STEMS);
  const wasCurrentRunning = Boolean(store.CURRENT_STEM && store.RUNNING_STEMS.has(store.CURRENT_STEM));
  const wasCurrentBusy = Boolean(store.CURRENT_STEM && isStemBusy(store.CURRENT_STEM));

  const serverRunning = [...(st.running || []), ...(st.rerun_running || [])];
  const serverSteps = { ...(st.rerun_steps || {}), ...(st.running_steps || {}) };
  store.RUNNING_STEMS = new Set([...serverRunning, ...store.LOCAL_RERUN_STEMS]);
  const srvQueued = Array.isArray(st.queued_rerun_stems) ? st.queued_rerun_stems : [];
  const srvQueuedSteps = st.queued_rerun_steps || {};
  const srvQueuedPos = st.queued_rerun_positions || {};
  const srvQueuedOutage = new Set(Array.isArray(st.queued_rerun_outage_stems) ? st.queued_rerun_outage_stems : []);
  const srvQueuedOutageS = st.queued_rerun_outage_s || {};
  const srvQueuedProxyLock = new Set(
    (Array.isArray(st.queued_reruns) ? st.queued_reruns : [])
      .filter((q) => q && q.proxy_lock_waiting)
      .map((q) => q.stem)
  );
  store.QUEUED_STEMS = new Set(
    [...srvQueued, ...store.LOCAL_QUEUED_STEMS].filter((s) => !store.RUNNING_STEMS.has(s))
  );
  const nextQueuedSteps = {};
  const nextQueuedPos = {};
  const nextQueuedOutage = new Set();
  const nextQueuedProxyLock = new Set();
  const nextQueuedOutageS = {};
  for (const s of store.QUEUED_STEMS) {
    nextQueuedSteps[s] = srvQueuedSteps[s] || store.QUEUED_STEPS[s] || "";
    if (srvQueuedPos[s]) nextQueuedPos[s] = Number(srvQueuedPos[s]);
    if (srvQueuedOutage.has(s)) {
      nextQueuedOutage.add(s);
      nextQueuedOutageS[s] = Number(srvQueuedOutageS[s] || 0);
    }
    if (srvQueuedProxyLock.has(s)) {
      nextQueuedProxyLock.add(s);
      nextQueuedOutage.add(s);
      nextQueuedOutageS[s] = Number(srvQueuedOutageS[s] || 0);
    }
  }
  store.QUEUED_STEPS = nextQueuedSteps;
  store.QUEUED_POSITIONS = nextQueuedPos;
  store.QUEUED_OUTAGE_STEMS = nextQueuedOutage;
  store.QUEUED_PROXY_LOCK_STEMS = nextQueuedProxyLock;
  store.QUEUED_OUTAGE_S = nextQueuedOutageS;
  store.OUTAGE_PAUSE_REMAINING_S = Number(st.outage_pause_remaining_s || 0);
  store.OUTAGE_PAUSE_REASON = st.outage_pause_reason || "";
  store.PROXY_LOCK_PAUSE_REMAINING_S = Number(st.proxy_lock_pause_remaining_s || 0);
  store.PROXY_LOCK_PAUSE_REASON = st.proxy_lock_pause_reason || "";
  store.PROXY_LOCK_PAUSE_LABEL = st.proxy_lock_pause_label || "";
  store.PROXY_LOCK_PAUSE_UNTIL_VI = st.proxy_lock_pause_until_vi || "";

  const srvStopping = new Set(st.stopping_stems || []);
  for (const s of Array.from(store.STOPPING_STEMS)) {
    if (!store.RUNNING_STEMS.has(s) && !store.QUEUED_STEMS.has(s)) store.STOPPING_STEMS.delete(s);
  }
  for (const s of srvStopping) {
    if (store.RUNNING_STEMS.has(s) || store.QUEUED_STEMS.has(s)) store.STOPPING_STEMS.add(s);
  }
  const nextSteps = {};
  for (const s of store.RUNNING_STEMS) {
    nextSteps[s] = serverSteps[s] || store.RUNNING_STEPS[s] || "";
  }
  store.RUNNING_STEPS = nextSteps;
  const serverEndpoints = st.running_endpoints || {};
  const nextEndpoints = {};
  for (const s of store.RUNNING_STEMS) {
    if (serverEndpoints[s]) nextEndpoints[s] = serverEndpoints[s];
  }
  store.RUNNING_ENDPOINTS = nextEndpoints;
  if (st.provider_info) {
    store.PROVIDER_INFO = st.provider_info;
    syncProJudgeBackfillUI(store.PROVIDER_INFO, st.proxy_endpoints || store.PROXY_ENDPOINTS);
  }
  if (Array.isArray(st.proxy_endpoints)) {
    store.PROXY_ENDPOINTS = st.proxy_endpoints;
    renderProxyLiveAccounts(store.PROXY_ENDPOINTS);
  }
  if (Array.isArray(st.proxy_model_outages)) {
    store.PROXY_MODEL_OUTAGES = st.proxy_model_outages;
    renderProxyModelOutages(store.PROXY_MODEL_OUTAGES);
  }
  const pipeActive =
    st.pipeline_active !== undefined
      ? Boolean(st.pipeline_active)
      : Boolean(st.active && String(st.mode || "pipeline") !== "judge");
  const judgeActive =
    st.judge_active !== undefined
      ? Boolean(st.judge_active)
      : Boolean(st.active && String(st.mode || "pipeline") === "judge");
  const jb = st.judge_batch && typeof st.judge_batch === "object" ? st.judge_batch : null;
  const pb = st.pipeline_batch && typeof st.pipeline_batch === "object" ? st.pipeline_batch : null;

  const prevPipeActive = WAS_PIPELINE_ACTIVE;
  const prevJudgeActive = WAS_JUDGE_ACTIVE;

  store.BATCH_ACTIVE = Boolean(st.active);
  store.PIPELINE_BATCH_ACTIVE = pipeActive;
  store.JUDGE_BATCH_ACTIVE = judgeActive;
  store.BATCH_MODE = st.active ? String(st.mode || "pipeline") : "pipeline";
  if (st.active) {
    LAST_ACTIVE_BATCH_MODE = store.BATCH_MODE;
  }
  store.BATCH_STOPPED = Boolean(st.active && st.stopped);
  store.JUDGE_BATCH_STOPPED = Boolean(judgeActive && jb && jb.stopped);
  store.BATCH_PENDING_STEMS = st.active
    ? new Set(Array.isArray(st.batch_pending_stems) ? st.batch_pending_stems : [])
    : new Set();
  store.JUDGE_PENDING_STEMS = judgeActive
    ? new Set(
        Array.isArray(st.judge_pending_stems)
          ? st.judge_pending_stems
          : jb && Array.isArray(jb.pending_stems)
            ? jb.pending_stems
            : []
      )
    : new Set();

  // Thông báo ngay khi 1 trong 2 làn vừa hoàn tất trong lúc làn còn lại vẫn tiếp tục chạy (BUG-139)
  let laneFinishedWhileOtherActive = false;
  if (st.active && prevPipeActive && !pipeActive && pb && pb.last_finished) {
    const fin = pb.last_finished;
    const seq = Number(fin.run_seq || 0);
    if (!seq || seq !== SEEN_PIPELINE_FINISH_SEQ) {
      SEEN_PIPELINE_FINISH_SEQ = seq;
      laneFinishedWhileOtherActive = true;
      const skippedSusp = Array.isArray(fin.skipped_suspicious) ? fin.skipped_suspicious : [];
      const suspNote = skippedSusp.length
        ? ` (bỏ qua ${skippedSusp.length} file nghi hủy chờ bạn xem & quyết định)`
        : "";
      if (fin.stopped) {
        showToast(
          `⏹ Đã dừng đợt Chạy AI (đã xong ${fin.done_count}/${fin.total} file)${suspNote}.`,
          "warn"
        );
      } else if (fin.proxy_lock_stopped_reason) {
        showToast(
          `⚠️ ${fin.proxy_lock_stopped_reason} (đã xong ${fin.done_count}/${fin.total} file)${suspNote}`,
          "warn"
        );
      } else if (Number(fin.total || 0) > 0) {
        const autoCnt = Number(fin.auto_judge_count || 0);
        const tailNote = fin.auto_started_judge
          ? ` — tự động huy động toàn bộ tài khoản mở chấm bù G-Eval${autoCnt > 0 ? ` (${autoCnt} bài)` : ""}!`
          : fin.auto_judge_handoff
            ? " — mở rộng toàn bộ tài khoản mở tiếp tục Chấm bù G-Eval!"
            : " — đang tiếp tục Chấm bù G-Eval!";
        showToast(
          `Hoàn tất chạy AI: thành công ${fin.done_count}/${fin.total} file` +
            (fin.err_count ? ` (${fin.err_count} file lỗi)` : "") +
            `${suspNote}${tailNote}`
        );
      }
    }
  }
  if (st.active && prevJudgeActive && !judgeActive && jb && jb.last_finished) {
    const fin = jb.last_finished;
    const seq = Number(fin.run_seq || 0);
    if (!seq || seq !== SEEN_JUDGE_FINISH_SEQ) {
      SEEN_JUDGE_FINISH_SEQ = seq;
      laneFinishedWhileOtherActive = true;
      if (fin.stopped) {
        showToast(
          `⏹ Đã dừng riêng chấm bù G-Eval (đã chấm ${fin.done_count}/${fin.total} bài).`,
          "warn"
        );
      } else if (fin.stopped_reason) {
        showToast(
          `⚠️ ${fin.stopped_reason} (đã chấm ${fin.done_count}/${fin.total} bài).`,
          "warn"
        );
      } else if (Number(fin.total || 0) > 0) {
        showToast(
          `🎯 Hoàn tất chấm bù G-Eval: đã chấm ${fin.done_count}/${fin.total} bài` +
            (fin.err_count ? ` (${fin.err_count} bài bỏ qua/lỗi).` : "!")
        );
      }
    }
  }
  WAS_PIPELINE_ACTIVE = pipeActive;
  WAS_JUDGE_ACTIVE = judgeActive;
  if (!judgeActive) {
    LAST_JUDGE_DONE = -1;
    LAST_JUDGE_ERR = -1;
  }

  // Thông báo khi một file đang chạy gặp bão 503 tự lùi vào hàng chờ, hoặc khi hết hạ nhiệt bắt đầu thăm dò lại
  for (const [rStem, pend] of store.PENDING_RERUN_JOBS.entries()) {
    if (!pend) continue;
    if (prevRunning.has(rStem) && store.QUEUED_OUTAGE_STEMS.has(rStem)) {
      pend.notifiedStart = false;
      if (!pend.notifiedOutage) {
        pend.notifiedOutage = true;
        const remS = Number(store.QUEUED_OUTAGE_S[rStem] || store.OUTAGE_PAUSE_REMAINING_S || 0);
        showToast(
          `⏸ Gặp bão 503 Google — '${pend.labelVi}' cho ${rStem}.docx đã tự vào hàng chờ${remS > 0 ? ` (còn ${formatPauseVi(remS)})` : ""} và sẽ tự thăm dò lại khi hết hạ nhiệt!`,
          "warn"
        );
      }
    } else if (
      !pend.notifiedStart &&
      prevQueued.has(rStem) &&
      store.RUNNING_STEMS.has(rStem)
    ) {
      pend.notifiedStart = true;
      pend.notifiedOutage = false;
      if (prevOutageQueued.has(rStem)) {
        showToast(`▶ Hết hạ nhiệt bão 503: Đang tự thăm dò lại '${pend.labelVi}' cho ${rStem}.docx...`);
      } else {
        showToast(`▶ Đến lượt: Đang chạy '${pend.labelVi}' cho ${rStem}.docx...`);
      }
    }
  }

  // Thu nhận kết quả các lượt chạy lại AI đơn lẻ vừa hoàn tất / bị hủy
  const recentResults = st.recent_rerun_results || {};
  const completedReruns = [];
  for (const [rStem, res] of Object.entries(recentResults)) {
    if (!res || !res.job_id || store.SEEN_RERUN_JOB_IDS.has(res.job_id)) continue;
    if (store.RUNNING_STEMS.has(rStem) || store.QUEUED_STEMS.has(rStem)) continue;
    const pend = store.PENDING_RERUN_JOBS.get(rStem);
    if (pend && pend.jobId === res.job_id) {
      store.SEEN_RERUN_JOB_IDS.add(res.job_id);
      store.PENDING_RERUN_JOBS.delete(rStem);
      completedReruns.push({ stem: rStem, pend, res });
    }
  }

  const runningKey = Array.from(store.RUNNING_STEMS)
    .map((s) => `${s}:${store.RUNNING_STEPS[s] || ""}:${store.RUNNING_ENDPOINTS[s] || ""}`)
    .sort()
    .join("|");
  const queuedKey = Array.from(store.QUEUED_STEMS)
    .map((s) => `${s}:${store.QUEUED_POSITIONS[s] || ""}:${store.QUEUED_STEPS[s] || ""}:${store.QUEUED_OUTAGE_STEMS.has(s) ? "1" : "0"}`)
    .sort()
    .join("|");
  const outageTickKey = Array.from(store.QUEUED_OUTAGE_STEMS)
    .map((s) => `${s}:${store.QUEUED_OUTAGE_S[s] || 0}`)
    .sort()
    .join("|");

  if (st.active) {
    WAS_BATCH_ACTIVE = true;
    const activeAll = st.all_running && st.all_running.length ? st.all_running : (st.running || []);
    const activeSteps = st.all_running_steps || st.running_steps || {};
    const formatActiveItems = (stems) =>
      stems
        .map((s) => {
          const sc = activeSteps[s];
          const sv = STEP_NAMES_VI[sc] || sc || "";
          const epTag = (st.running_endpoints || store.RUNNING_ENDPOINTS || {})[s] || "";
          const meta = [sv, epTag].filter(Boolean).join(" · ");
          return meta ? `${s}.docx (${meta})` : `${s}.docx`;
        })
        .join(", ");
    const activeList = formatActiveItems(activeAll);
    const queuedList = (st.queued_reruns || [])
      .map((q) => {
        const sv = STEP_NAMES_VI[q.step] || q.step || "";
        const oRem = q.proxy_lock_waiting && Number(q.outage_remaining_s || 0) > 0
          ? `chờ mở khóa Proxy ${formatPauseVi(q.outage_remaining_s)}`
          : q.outage_waiting && Number(q.outage_remaining_s || 0) > 0
            ? `chờ 503 ${formatPauseVi(q.outage_remaining_s)}`
            : q.outage_waiting
              ? "chờ thăm dò 503"
              : "";
        const meta = [sv, oRem].filter(Boolean).join(", ");
        return meta ? `${q.stem}.docx (${meta})` : `${q.stem}.docx`;
      })
      .join(", ");
    const maxW = Number(st.allowed_workers ?? store.ALLOWED_WORKERS ?? 0);
    const slotText = maxW > 0 ? `${store.RUNNING_STEMS.size}/${maxW}` : `${store.RUNNING_STEMS.size}`;
    const queuedSuffix = queuedList ? ` · Chờ lượt: ${queuedList}` : "";
    const outagePauseS = Number(st.outage_pause_remaining_s || 0);
    const proxyLockPauseS = Number(st.proxy_lock_pause_remaining_s || 0);
    const proxyLockLbl = st.proxy_lock_pause_label || "Proxy";
    const proxyLockUntil = st.proxy_lock_pause_until_vi || "";
    const retryPauseS = Number(st.retry_pause_remaining_s || 0);
    const retryRound = Number(st.retry_round || 0);
    const retryUntilDraft = Boolean(st.retry_until_draft);
    const pendingRetryCnt = Number(st.pending_retry_count || 0);
    const retryingCnt = Array.isArray(st.retrying_stems) ? st.retrying_stems.length : 0;
    const retryModeTag = retryUntilDraft ? " (đến khi đủ nháp)" : "";
    const retrySuffix =
      retryRound > 0
        ? ` · Tự chạy bù lỗi vòng ${retryRound}${retryModeTag}`
        : pendingRetryCnt > 0
          ? ` · Sẽ tự chạy bù ${pendingRetryCnt} file lỗi${retryModeTag}`
          : "";
    const isJudgeMode = String(st.mode || "pipeline") === "judge";
    const isDualActive = Boolean(pipeActive && judgeActive && jb);
    let dualJudgeLine = "";
    if (isDualActive) {
      const jbRunning = Array.isArray(jb.running) ? jb.running : [];
      const jbDone = Number(jb.done_count || 0) + Number(jb.err_count || 0);
      const jbTotal = Number(jb.total || 0);
      const jbPauseS = Number(jb.pause_remaining_s || 0);
      const jbBaseLabel = jb.auto_triggered ? "Chấm G-Eval song song" : "Chấm bù G-Eval song song";
      const jbLabel = jb.all_accounts ? `${jbBaseLabel} (gồm TK Pro rảnh)` : jbBaseLabel;
      if (jbPauseS > 0 && jbRunning.length === 0) {
        const reason = jb.pause_reason || `${jbLabel} tạm nghỉ chờ ${jb.pause_label || "Proxy"}`;
        dualJudgeLine = `⏸🎯 ${reason} (còn ${formatPauseVi(jbPauseS)} · ${jbDone}/${jbTotal} xong)`;
      } else if (jb.waiting_state === "waiting_pipeline_done" && jbRunning.length === 0) {
        const pCnt = Number(jb.pending_count || Math.max(0, jbTotal - jbDone));
        dualJudgeLine = `⏳🎯 Chờ TK Pro rảnh/xong bài: Chấm bù G-Eval (${jbDone}/${jbTotal} xong · ${pCnt} bài chờ)`;
      } else if (jb.waiting_state === "waiting_next_draft" && jbRunning.length === 0) {
        dualJudgeLine = `🎯 ${jbLabel} (${jbDone}/${jbTotal} xong) — Chờ bài nháp tiếp theo...`;
      } else if (jb.waiting_state === "yielding_to_pipeline" && jbRunning.length === 0) {
        dualJudgeLine = `🎯 ${jbLabel} (${jbDone}/${jbTotal} xong) — Nhường TK chuyên chấm cho bài chính...`;
      } else {
        const jbList = formatActiveItems(jbRunning);
        dualJudgeLine = `🎯 ${jbLabel} (${jbDone}/${jbTotal} xong) — Đang chấm: ${jbList || "..."}`;
      }
    }
    const pipeDisplayStems = isDualActive
      ? activeAll.filter((s) => !(Array.isArray(jb.running) && jb.running.includes(s)))
      : activeAll;
    const pipeDisplayList = isDualActive ? formatActiveItems(pipeDisplayStems) : activeList;

    if (proxyLockPauseS > 0 && pipeDisplayStems.length === 0) {
      if (isJudgeMode && st.proxy_lock_pause_reason) {
        setBatchProgress(
          `⏸🎯 ${st.proxy_lock_pause_reason} (còn ${formatPauseVi(proxyLockPauseS)} · ${st.done_count + st.err_count}/${st.total} xong)...${queuedSuffix}`
        );
      } else {
        const whenTxt = proxyLockUntil ? ` lúc ${proxyLockUntil}` : "";
        setBatchProgress(
          `⏸🔒 Tất cả tài khoản Proxy đang khóa tạm — chờ ${proxyLockLbl} tự mở${whenTxt} (còn ${formatPauseVi(proxyLockPauseS)} · ${st.done_count + st.err_count}/${st.total} xong)...${queuedSuffix}`,
          dualJudgeLine
        );
      }
    } else if (outagePauseS > 0 && pipeDisplayStems.length === 0) {
      setBatchProgress(
        `⏸ Tạm nghỉ bão 503 Google (còn ${formatPauseVi(outagePauseS)}) để bảo toàn RPD (${st.done_count + st.err_count}/${st.total} xong) — sẽ tự thăm dò lại khi hết hạ nhiệt...${queuedSuffix}`,
        dualJudgeLine
      );
    } else if (retryPauseS > 0 && pipeDisplayStems.length === 0) {
      const waitCnt = Math.max(pendingRetryCnt, retryingCnt);
      setBatchProgress(
        `🔁 Nghỉ ${formatPauseVi(retryPauseS)} trước vòng tự chạy lại #${Math.max(1, retryRound)} (${st.done_count}/${st.total} đã có nháp · còn ${waitCnt} file lỗi chờ chạy lại${retryModeTag})...${queuedSuffix}`,
        dualJudgeLine
      );
    } else if (isJudgeMode) {
      const judgeStems = Array.isArray(st.running) ? st.running : [];
      const rerunStems = Array.isArray(st.rerun_running)
        ? st.rerun_running.filter((s) => !judgeStems.includes(s))
        : [];
      const allAccountsTag = Boolean(jb && jb.all_accounts) ? " toàn cụm" : "";
      if (rerunStems.length > 0) {
        const judgeList = formatActiveItems(judgeStems);
        const rerunList = formatActiveItems(rerunStems);
        const judgePauseNote =
          proxyLockPauseS > 0 && judgeStems.length === 0
            ? ` · ⏸ chờ ${proxyLockLbl} còn ${formatPauseVi(proxyLockPauseS)}`
            : "";
        const parts = [];
        if (judgeList) parts.push(`Đang chấm: ${judgeList}`);
        parts.push(`Chạy lại: ${rerunList}`);
        setBatchProgress(
          `🎯 Chấm bù G-Eval${allAccountsTag} (${st.done_count + st.err_count}/${st.total} xong · ${slotText} luồng${judgePauseNote}) — ${parts.join(" · ")}${queuedSuffix}`
        );
      } else {
        const slotSuffix = Boolean(jb && jb.all_accounts) && maxW > 1 ? ` · ${slotText} luồng` : "";
        setBatchProgress(
          `🎯 Chấm bù G-Eval${allAccountsTag} (${st.done_count + st.err_count}/${st.total} xong${slotSuffix}) — Đang chấm: ${activeList || "..."}${queuedSuffix}`
        );
      }
    } else {
      const proxyPauseSuffix = proxyLockPauseS > 0
        ? ` · ⏸🔒 Sẽ tạm nghỉ chờ ${proxyLockLbl} mở${proxyLockUntil ? ` lúc ${proxyLockUntil}` : ""} (còn ${formatPauseVi(proxyLockPauseS)})`
        : "";
      const outageSuffix = outagePauseS > 0 ? ` · ⏸ Nghỉ bão 503: còn ${formatPauseVi(outagePauseS)}` : "";
      setBatchProgress(
        `⏳ Đang chạy song song ${slotText} luồng (${st.done_count + st.err_count}/${st.total} xong)${retrySuffix}${proxyPauseSuffix}${outageSuffix} — Đang xử lý: ${pipeDisplayList || "..."}${queuedSuffix}`,
        dualJudgeLine
      );
    }
    syncRerunButtonsState();

    const curUpdated = store.CURRENT_STEM ? ((st.running_updated || {})[store.CURRENT_STEM] || "") : "";
    const isCurrentRunning = Boolean(store.CURRENT_STEM && store.RUNNING_STEMS.has(store.CURRENT_STEM));
    const isCurrentBusy = Boolean(store.CURRENT_STEM && isStemBusy(store.CURRENT_STEM));
    const jbDoneNow = jb ? Number(jb.done_count || 0) : -1;
    const jbErrNow = jb ? Number(jb.err_count || 0) : -1;
    const judgeCountsChanged = Boolean(
      judgeActive && (jbDoneNow !== LAST_JUDGE_DONE || jbErrNow !== LAST_JUDGE_ERR)
    );
    const countsChanged =
      st.done_count !== LAST_BATCH_DONE ||
      st.err_count !== LAST_BATCH_ERR ||
      judgeCountsChanged ||
      laneFinishedWhileOtherActive;
    const currentStepUpdated = Boolean(curUpdated && curUpdated !== LAST_CURRENT_UPDATED);
    const currentFinishedJustNow = (wasCurrentRunning && !isCurrentRunning) || (wasCurrentBusy && !isCurrentBusy);
    const currentRerunFinished = Boolean(
      store.CURRENT_STEM && completedReruns.some((item) => item.stem === store.CURRENT_STEM)
    );

    if (curUpdated) {
      LAST_CURRENT_UPDATED = curUpdated;
    }

    if (countsChanged || currentStepUpdated || currentFinishedJustNow || completedReruns.length > 0) {
      LAST_BATCH_DONE = st.done_count;
      LAST_BATCH_ERR = st.err_count;
      if (judgeActive) {
        LAST_JUDGE_DONE = jbDoneNow;
        LAST_JUDGE_ERR = jbErrNow;
      }
      LAST_RUNNING_KEY = runningKey;
      LAST_QUEUED_KEY = queuedKey;
      LAST_OUTAGE_TICK_KEY = outageTickKey;
      await loadFileList(true);
      if (store.CURRENT_STEM && (currentStepUpdated || currentFinishedJustNow || currentRerunFinished)) {
        await selectFile(store.CURRENT_STEM, {
          silent: true,
          onlyIfCurrent: true,
          skipSidebarRender: true,
        });
      }
    } else if (runningKey !== LAST_RUNNING_KEY || queuedKey !== LAST_QUEUED_KEY || outageTickKey !== LAST_OUTAGE_TICK_KEY) {
      LAST_RUNNING_KEY = runningKey;
      LAST_QUEUED_KEY = queuedKey;
      LAST_OUTAGE_TICK_KEY = outageTickKey;
      renderFileList();
    }
    for (const item of completedReruns) {
      applyRerunOutcome(item.stem, item.pend.step, item.pend.labelVi, item.res);
    }
    return;
  }

  const batchJustFinished = WAS_BATCH_ACTIVE;
  if (batchJustFinished) {
    WAS_BATCH_ACTIVE = false;
  }
  const hasServerRunning =
    (st.all_running || []).length > 0 ||
    (st.queued_rerun_stems || []).length > 0 ||
    store.PENDING_RERUN_JOBS.size > 0;
  if (!hasServerRunning) {
    stopBatchTracking();
  } else if (BATCH_EVENTS) {
    BATCH_EVENTS.close();
    BATCH_EVENTS = null;
  }
  setBatchProgress("");

  const curUpdated = store.CURRENT_STEM ? ((st.running_updated || {})[store.CURRENT_STEM] || "") : "";
  const isCurrentRunning = Boolean(store.CURRENT_STEM && store.RUNNING_STEMS.has(store.CURRENT_STEM));
  const isCurrentBusy = Boolean(store.CURRENT_STEM && isStemBusy(store.CURRENT_STEM));
  const currentStepUpdated = Boolean(curUpdated && curUpdated !== LAST_CURRENT_UPDATED);
  const currentFinishedJustNow =
    (wasCurrentRunning && !isCurrentRunning) || (wasCurrentBusy && !isCurrentBusy);
  const currentRerunFinished = Boolean(
    store.CURRENT_STEM && completedReruns.some((item) => item.stem === store.CURRENT_STEM)
  );
  if (curUpdated) {
    LAST_CURRENT_UPDATED = curUpdated;
  }

  if (
    batchJustFinished ||
    !hasServerRunning ||
    completedReruns.length > 0 ||
    currentStepUpdated ||
    currentFinishedJustNow ||
    runningKey !== LAST_RUNNING_KEY ||
    queuedKey !== LAST_QUEUED_KEY
  ) {
    LAST_RUNNING_KEY = runningKey;
    LAST_QUEUED_KEY = queuedKey;
    LAST_OUTAGE_TICK_KEY = outageTickKey;
    await loadFileList(true);
  } else if (outageTickKey !== LAST_OUTAGE_TICK_KEY) {
    LAST_OUTAGE_TICK_KEY = outageTickKey;
    renderFileList();
  }
  if (
    store.CURRENT_STEM &&
    (currentStepUpdated ||
      currentFinishedJustNow ||
      currentRerunFinished ||
      (batchJustFinished &&
        ((st.stems || []).includes(store.CURRENT_STEM) ||
          (st.completed || []).includes(store.CURRENT_STEM) ||
          (st.cancelled || []).includes(store.CURRENT_STEM) ||
          Boolean((st.errors || {})[store.CURRENT_STEM]))))
  ) {
    await selectFile(store.CURRENT_STEM, {
      silent: true,
      onlyIfCurrent: true,
      skipSidebarRender: true,
    });
  }
  syncRerunButtonsState();
  for (const item of completedReruns) {
    applyRerunOutcome(item.stem, item.pend.step, item.pend.labelVi, item.res);
  }
  if (batchJustFinished) {
    const finishedJudgeMode = LAST_ACTIVE_BATCH_MODE === "judge";
    LAST_ACTIVE_BATCH_MODE = "pipeline";
    const skippedSusp = Array.isArray(st.skipped_suspicious) ? st.skipped_suspicious : [];
    const suspNote = skippedSusp.length
      ? ` (bỏ qua ${skippedSusp.length} file nghi hủy chờ bạn xem & quyết định)`
      : "";
    if (st.stopped) {
      showToast(
        finishedJudgeMode
          ? `⏹ Đã dừng chấm bù G-Eval (đã chấm ${st.done_count}/${st.total} bài).`
          : `⏹ Đã dừng theo yêu cầu (đã xong ${st.done_count}/${st.total} file)${suspNote}.`,
        "warn"
      );
    } else if (st.proxy_lock_stopped_reason) {
      showToast(
        `⚠️ ${st.proxy_lock_stopped_reason} (đã xong ${st.done_count}/${st.total} file)${suspNote}`,
        "warn"
      );
    } else if (st.total > 0) {
      showToast(
        (finishedJudgeMode
          ? `🎯 Hoàn tất chấm bù G-Eval: đã chấm ${st.done_count}/${st.total} bài`
          : `Hoàn tất chạy AI: thành công ${st.done_count}/${st.total} file`) +
        (st.err_count ? ` (${st.err_count} file bỏ qua/lỗi)` : "") +
        `${suspNote}${!st.err_count && !skippedSusp.length ? "!" : "."}`
      );
    } else if (skippedSusp.length > 0) {
      showToast(`⚠️ Đã bỏ qua ${skippedSusp.length} file nghi hủy (chờ bạn xem và xác nhận hợp lệ).`, "warn");
    }
  }
  if (hasServerRunning && !BATCH_POLL_TIMER && !BATCH_EVENTS) {
    startBatchPollingFallback();
  }
}

export function startBatchPollingFallback() {
  stopBatchTracking();
  const poll = async () => {
    if (POLL_IN_FLIGHT) return;
    POLL_IN_FLIGHT = true;
    try {
      await handleBatchStatus(await api("/api/batch/status"));
    } catch (err) {
      console.warn("Lỗi poll batch status:", err);
    } finally {
      POLL_IN_FLIGHT = false;
    }
  };
  BATCH_POLL_TIMER = setInterval(poll, 600);
  poll();
}

export function startBatchPolling() {
  stopBatchTracking();
  LAST_BATCH_DONE = -1;
  LAST_BATCH_ERR = -1;
  LAST_CURRENT_UPDATED = "";
  LAST_RUNNING_KEY = "";
  LAST_QUEUED_KEY = "";
  LAST_OUTAGE_TICK_KEY = "";

  if (typeof EventSource === "undefined") {
    startBatchPollingFallback();
    return;
  }

  const es = new EventSource("/api/batch/events");
  BATCH_EVENTS = es;
  let latest = null;
  let busy = false;

  const drain = async () => {
    if (busy) return;
    busy = true;
    try {
      while (latest) {
        const st = latest;
        latest = null;
        await handleBatchStatus(st);
      }
    } catch (err) {
      console.warn("Lỗi xử lý SSE batch:", err);
    } finally {
      busy = false;
    }
  };

  es.onmessage = (ev) => {
    try {
      latest = JSON.parse(ev.data);
    } catch (err) {
      console.warn("SSE batch: dữ liệu không hợp lệ", err);
      return;
    }
    if (!latest.active) {
      es.close();
      if (BATCH_EVENTS === es) BATCH_EVENTS = null;
    }
    drain();
  };

  es.onerror = () => {
    if (BATCH_EVENTS !== es) return;
    console.warn("SSE batch bị ngắt, chuyển sang polling.");
    startBatchPollingFallback();
  };
}

export async function runPendingFiles() {
  const useMock = $("chk-mock") ? $("chk-mock").checked : false;
  await flushPendingAutoSave();
  await loadFileList(true);
  // Quét toàn bộ file chưa duyệt (không bị giới hạn bởi bộ lọc #filter-status hiện tại trên sidebar)
  const allUnapproved = sortFiles((store.FILES || []).filter((r) => !isApprovedStatus(r.status)));
  // Ưu tiên chạy các file 'Cần biên soạn lại' (sửa phong cách chức năng hoặc Bản trích chọn) trước,
  // sau đó mới tới các file chưa xử lý / lỗi theo đúng thứ tự cột trái.
  const staleRows = allUnapproved.filter((r) => isRowStaleAbstract(r));
  const staleFileSet = new Set(staleRows.map((r) => r.file));
  const unprocessed = allUnapproved.filter((r) => !staleFileSet.has(r.file) && isRowUnprocessed(r));
  const actionable = [...staleRows, ...unprocessed];
  const suspBlocked = actionable.filter((r) => isRowSuspiciousBlocked(r));
  const priorityCandidates = staleRows
    .filter((r) => !isRowSuspiciousBlocked(r))
    .map((r) => r.file.replace(/\.docx$/i, ""));
  const normalCandidates = unprocessed
    .filter((r) => !isRowSuspiciousBlocked(r))
    .map((r) => r.file.replace(/\.docx$/i, ""));
  const candidates = [...priorityCandidates, ...normalCandidates];

  if (!candidates.length) {
    if (suspBlocked.length > 0) {
      showToast(
        `⚠️ Có ${suspBlocked.length} file nghi hủy chưa được xác nhận hợp lệ (sẽ không chạy AI tự động). Hãy bấm vào từng file để xem nội dung và quyết định!`,
        "warn"
      );
    } else {
      showToast("Tất cả các file trong danh sách đều đã ở trạng thái 'đã có nháp' hoặc 'đã duyệt'!");
    }
    return;
  }
  const activePendingSet =
    store.PIPELINE_BATCH_ACTIVE && store.BATCH_PENDING_STEMS instanceof Set
      ? store.BATCH_PENDING_STEMS
      : new Set();
  const prioritySet = new Set(priorityCandidates);
  const todo = candidates.filter((s) => {
    if (isStemBusy(s)) return false;
    if (store.PIPELINE_BATCH_ACTIVE && activePendingSet.has(s) && !prioritySet.has(s)) return false;
    return true;
  });
  if (!todo.length) {
    showToast("Các file chưa xử lý và cần biên soạn lại đều đang chạy hoặc đã có trong hàng đợi AI!");
    return;
  }
  const priorityTodo = priorityCandidates.filter((s) => todo.includes(s));
  const suspBlockedStems = suspBlocked.map((r) => r.file.replace(/\.docx$/i, ""));
  const batchTargets = [...todo, ...suspBlockedStems.filter((s) => !todo.includes(s))];
  await runBatchOnServer(batchTargets, useMock, { priorityStems: priorityTodo });
  if (suspBlocked.length > 0) {
    showToast(
      `⚠️ Đã giữ lại ${suspBlocked.length} file nghi hủy chưa chạy AI tự động — khi bạn xem và bấm Hợp lệ, file sẽ tự chạy luôn!`,
      "warn"
    );
  }
}

export async function runPendingJudgeFiles() {
  const useMock = $("chk-mock") ? $("chk-mock").checked : false;
  await flushPendingAutoSave();
  await loadFileList(true);
  const allEligible = sortFiles((store.FILES || []).filter((r) => isRowNeedsJudge(r)));
  const activeJudgePendingSet =
    store.JUDGE_BATCH_ACTIVE && store.JUDGE_PENDING_STEMS instanceof Set
      ? store.JUDGE_PENDING_STEMS
      : new Set();
  const activePipePendingSet =
    store.PIPELINE_BATCH_ACTIVE && store.BATCH_PENDING_STEMS instanceof Set
      ? store.BATCH_PENDING_STEMS
      : new Set();
  const stems = allEligible
    .map((r) => String(r.file || "").replace(/\.docx$/i, ""))
    .filter((s) => s && !isStemBusy(s) && !activeJudgePendingSet.has(s) && !activePipePendingSet.has(s));
  if (!stems.length) {
    showToast("Tất cả các bài 'Đã có nháp' hợp lệ đều đã có điểm G-Eval (hoặc đang nằm trong hàng đợi xử lý)!");
    return;
  }
  try {
    const res = await api("/api/batch/judge-start", {
      method: "POST",
      body: JSON.stringify({ stems, mock: useMock }),
    });
    if (!res.ok) {
      showToast(res.message || "Không thể khởi động chấm bù G-Eval.", res.already_in_batch ? false : true);
      return;
    }
    WAS_BATCH_ACTIVE = true;
    WAS_JUDGE_ACTIVE = true;
    store.JUDGE_BATCH_ACTIVE = true;
    store.JUDGE_BATCH_STOPPED = false;
    store.BATCH_ACTIVE = true;
    if (!store.PIPELINE_BATCH_ACTIVE) {
      LAST_ACTIVE_BATCH_MODE = "judge";
      store.BATCH_MODE = "judge";
    }
    if (Array.isArray(res.enqueued) && res.enqueued.length > 0) {
      if (!(store.JUDGE_PENDING_STEMS instanceof Set)) {
        store.JUDGE_PENDING_STEMS = new Set();
      }
      for (const s of res.enqueued) {
        store.JUDGE_PENDING_STEMS.add(s);
      }
    }
    showToast(res.message || `🎯 Đã bắt đầu chấm bù G-Eval cho ${stems.length} bài.`);
    if (!BATCH_EVENTS && !BATCH_POLL_TIMER) {
      startBatchPolling();
    } else {
      syncRunningProgressBar();
    }
  } catch (err) {
    showToast(err.message, true);
  }
}
