// Quản lý cột bên trái: danh sách Chờ duyệt & Đã duyệt, lọc, sắp xếp, xóa file
import { formatProxyBadgeText, renderProxyLiveAccounts, renderProxyModelOutages, syncProviderBarUI } from "./provider.js";
import { formatPauseVi, isStemBusy, isStemOutageQueued, isStemQueued, isStemRunning, store } from "./state.js";
import { $, api, escapeHtml, setText, showToast, withPreservedScroll } from "./utils.js";

let _selectFileHandler = null;
let _syncRerunButtonsHandler = null;
let _stopFileHandler = null;
let _stopJudgeBatchHandler = null;

export const STEP_SHORT_VI = {
  inspect: "Đọc cấu trúc",
  label: "Gán nhãn",
  label_extract: "Gán nhãn & Trích chọn",
  extract: "Trích chọn",
  extract_abstract: "Trích & Biên soạn",
  from_extract: "Từ Trích chọn → hết",
  abstract: "Biên soạn",
  from_abstract: "Từ Biên soạn → hết",
  judge: "Chấm G-Eval",
  all: "Chạy lại cả bài",
};

export function registerSelectFileHandler(fn) {
  _selectFileHandler = fn;
}

export function registerSyncRerunButtonsHandler(fn) {
  _syncRerunButtonsHandler = fn;
}

export function registerStopFileHandler(fn) {
  _stopFileHandler = fn;
}

export function registerStopJudgeBatchHandler(fn) {
  _stopJudgeBatchHandler = fn;
}

export function getEffectiveAllowedWorkers(serverAllowed = null) {
  const srv = Number(serverAllowed || store.ALLOWED_WORKERS || 0);
  if (store.BATCH_ACTIVE) {
    return srv > 0 ? srv : Number(store.MAX_WORKERS || 1);
  }
  const sel = $("sel-concurrency");
  const raw = sel ? String(sel.value || "auto") : "auto";
  if (raw && raw !== "auto") {
    const picked = Number(raw);
    if (Number.isFinite(picked) && picked > 0) {
      const cap = Number(store.MAX_WORKERS || 0);
      return cap > 0 ? Math.min(picked, cap) : picked;
    }
  }
  return srv;
}

export function syncRunPendingButtonUI() {
  const runBtn = $("btn-run-pending");
  if (!runBtn) return;
  const files = Array.isArray(store.FILES) ? store.FILES : [];
  const batchPending = store.BATCH_PENDING_STEMS instanceof Set ? store.BATCH_PENDING_STEMS : new Set();
  const isJudgeBatch = Boolean(
    store.JUDGE_BATCH_ACTIVE || (store.BATCH_ACTIVE && store.BATCH_MODE === "judge")
  );
  const isPipelineBatch = Boolean(
    store.PIPELINE_BATCH_ACTIVE || (store.BATCH_ACTIVE && store.BATCH_MODE !== "judge")
  );
  const pipePending = isPipelineBatch ? batchPending : new Set();
  const judgePending =
    store.JUDGE_PENDING_STEMS instanceof Set && store.JUDGE_PENDING_STEMS.size > 0
      ? store.JUDGE_PENDING_STEMS
      : (isJudgeBatch && !isPipelineBatch ? batchPending : new Set());
  let staleCount = 0;
  let unprocCount = 0;
  let needsJudgeCount = 0;
  for (const r of files) {
    if (!r || isApprovedStatus(r.status) || isRowSuspiciousBlocked(r)) continue;
    const stem = String(r.file || "").replace(/\.docx$/i, "");
    if (!stem || isStemBusy(stem)) continue;
    const isStale = isRowStaleAbstract(r);
    const inPipeQueue = isPipelineBatch && pipePending.has(stem);
    const inJudgeQueue = isJudgeBatch && judgePending.has(stem);
    if (isStale) {
      if (!inPipeQueue) staleCount += 1;
    } else if (isRowUnprocessed(r)) {
      if (!inPipeQueue) unprocCount += 1;
    }
    if (isRowNeedsJudge(r) && !inJudgeQueue && !inPipeQueue) {
      needsJudgeCount += 1;
    }
  }
  const judgeBtn = $("btn-run-judge-pending");
  if (judgeBtn) {
    if (needsJudgeCount > 0) {
      judgeBtn.classList.remove("hidden");
      if (isJudgeBatch) {
        judgeBtn.disabled = Boolean(store.JUDGE_BATCH_STOPPED || (store.BATCH_STOPPED && !isPipelineBatch));
        judgeBtn.textContent = `🎯 G-Eval (+${needsJudgeCount})`;
        judgeBtn.title = `Nạp thêm ${needsJudgeCount} bài Đã có nháp vào đợt chấm bù G-Eval đang chạy`;
      } else if (isPipelineBatch) {
        judgeBtn.disabled = false;
        judgeBtn.textContent = `🎯 G-Eval (${needsJudgeCount})`;
        judgeBtn.title = `Chấm bù G-Eval cho ${needsJudgeCount} bài song song lúc TK chuyên chấm rảnh (ưu tiên đợt Chạy AI chính, hoặc tự nối tiếp ngay sau khi xong)`;
      } else {
        judgeBtn.disabled = false;
        judgeBtn.textContent = `🎯 G-Eval (${needsJudgeCount})`;
        judgeBtn.title = `Chấm bù G-Eval hàng loạt cho ${needsJudgeCount} bài Đã có nháp chưa có điểm hoặc cần chấm lại`;
      }
    } else {
      judgeBtn.classList.add("hidden");
      judgeBtn.disabled = false;
      judgeBtn.textContent = "🎯 Chấm G-Eval";
    }
  }
  const addable = staleCount + unprocCount;
  if (isPipelineBatch) {
    runBtn.disabled = Boolean(store.BATCH_STOPPED);
    runBtn.textContent = addable > 0 ? `▶ Chạy AI (+${addable})` : "▶ Chạy AI";
    if (staleCount > 0 && unprocCount > 0) {
      runBtn.title = `Nạp thêm vào batch đang chạy: ưu tiên ${staleCount} file cần biên soạn lại lên đầu và ${unprocCount} file chưa xử lý/lỗi`;
    } else if (staleCount > 0) {
      runBtn.title = `Nạp thêm ${staleCount} file cần biên soạn lại lên đầu hàng đợi batch đang chạy`;
    } else if (unprocCount > 0) {
      runBtn.title = `Nạp thêm ${unprocCount} file chưa xử lý/lỗi vào hàng đợi batch đang chạy`;
    } else {
      runBtn.title = "Batch AI đang chạy — bấm nếu bạn vừa sửa phong cách hoặc Bản trích chọn để nạp thêm vào đầu hàng đợi";
    }
    return;
  }
  runBtn.disabled = false;
  runBtn.textContent = "▶ Chạy AI";
  const parallelSuffix = isJudgeBatch
    ? " (chạy song song cùng đợt chấm bù G-Eval và ưu tiên TK chuyên chấm cho bài chính)"
    : "";
  if (staleCount > 0 && unprocCount > 0) {
    runBtn.title = `Chạy AI: ưu tiên ${staleCount} file cần biên soạn lại trước, sau đó ${unprocCount} file chưa xử lý/lỗi${parallelSuffix}`;
  } else if (staleCount > 0) {
    runBtn.title = `Chạy AI: chạy lại từ bước Biên soạn cho ${staleCount} file vừa sửa phong cách hoặc Bản trích chọn${parallelSuffix}`;
  } else if (unprocCount > 0) {
    runBtn.title = `Chạy AI cho ${unprocCount} file chưa xử lý/lỗi${parallelSuffix}`;
  } else {
    runBtn.title = `Chạy AI cho các file chưa xử lý và các file cần biên soạn lại${parallelSuffix}`;
  }
}

export function syncRunningProgressBar(batchProgressText = null, judgeProgressText = null) {
  if (batchProgressText !== null) {
    store.BATCH_PROGRESS_TEXT = batchProgressText || "";
  }
  if (judgeProgressText !== null) {
    store.JUDGE_PROGRESS_TEXT = judgeProgressText || "";
  }
  const box = $("batch-progress");
  const stopBtn = $("btn-stop-batch");
  if (!box) return;

  if (store.BATCH_ACTIVE && store.BATCH_PROGRESS_TEXT) {
    if (
      store.JUDGE_PROGRESS_TEXT &&
      typeof document !== "undefined" &&
      typeof document.createElement === "function" &&
      typeof box.replaceChildren === "function"
    ) {
      const line1 = document.createElement("div");
      line1.className = "batch-progress-line";
      line1.textContent = store.BATCH_PROGRESS_TEXT;

      const line2 = document.createElement("div");
      line2.className = "batch-progress-line batch-progress-judge-line";
      const txtSpan = document.createElement("span");
      txtSpan.className = "batch-progress-judge-text";
      txtSpan.textContent = store.JUDGE_PROGRESS_TEXT;
      line2.appendChild(txtSpan);

      const stopJudgeBtn = document.createElement("button");
      stopJudgeBtn.type = "button";
      stopJudgeBtn.id = "btn-stop-judge-batch";
      stopJudgeBtn.className = "btn btn-stop-judge-inline";
      stopJudgeBtn.disabled = Boolean(store.JUDGE_BATCH_STOPPED);
      stopJudgeBtn.textContent = store.JUDGE_BATCH_STOPPED ? "⏳ Đang dừng..." : "⏹ Dừng G-Eval";
      stopJudgeBtn.title = "Dừng riêng đợt chấm bù G-Eval (giữ nguyên đợt Chạy AI chính)";
      stopJudgeBtn.addEventListener("click", () => {
        if (_stopJudgeBatchHandler) _stopJudgeBatchHandler();
      });
      line2.appendChild(stopJudgeBtn);

      box.replaceChildren(line1, line2);
    } else {
      box.textContent = store.JUDGE_PROGRESS_TEXT
        ? `${store.BATCH_PROGRESS_TEXT}\n${store.JUDGE_PROGRESS_TEXT}`
        : store.BATCH_PROGRESS_TEXT;
    }
    box.classList.remove("hidden");
    if (stopBtn) {
      const allStopping = Boolean(
        store.BATCH_STOPPED && (!store.JUDGE_BATCH_ACTIVE || store.JUDGE_BATCH_STOPPED)
      );
      stopBtn.classList.remove("hidden");
      stopBtn.disabled = allStopping;
      stopBtn.textContent = allStopping ? "⏳ Đang dừng..." : "⏹ Dừng";
      stopBtn.title =
        store.PIPELINE_BATCH_ACTIVE && store.JUDGE_BATCH_ACTIVE
          ? "Dừng toàn bộ cả đợt Chạy AI lẫn Chấm bù G-Eval"
          : "Dừng toàn bộ tiến trình AI đang chạy";
    }
    syncRunPendingButtonUI();
    return;
  }

  const runningSet = new Set([...store.RUNNING_STEMS, ...store.LOCAL_RERUN_STEMS]);
  const queuedSet = new Set(
    [...store.QUEUED_STEMS, ...store.LOCAL_QUEUED_STEMS].filter((s) => !runningSet.has(s))
  );

  if (runningSet.size > 0 || queuedSet.size > 0) {
    const runningList = Array.from(runningSet).map((s) => {
      const sc = (store.RUNNING_STEPS || {})[s] || "";
      const sv = STEP_SHORT_VI[sc] || sc || "";
      const epTag = (store.RUNNING_ENDPOINTS || {})[s] || "";
      const meta = [sv, epTag].filter(Boolean).join(" · ");
      return meta ? `${s}.docx (${meta})` : `${s}.docx`;
    });
    const queuedList = Array.from(queuedSet)
      .sort((a, b) => Number((store.QUEUED_POSITIONS || {})[a] || 999) - Number((store.QUEUED_POSITIONS || {})[b] || 999))
      .map((s) => {
        const sc = (store.QUEUED_STEPS || {})[s] || "";
        const sv = STEP_SHORT_VI[sc] || sc || "";
        const pos = (store.QUEUED_POSITIONS || {})[s];
        const isProxyLockQ = store.QUEUED_PROXY_LOCK_STEMS.has(s);
        const isOutQ = store.QUEUED_OUTAGE_STEMS.has(s);
        const remQ = Number((store.QUEUED_OUTAGE_S || {})[s] || 0);
        const outTag = isProxyLockQ
          ? (remQ > 0 ? `chờ mở khóa Proxy ${formatPauseVi(remQ)}` : "chờ mở khóa Proxy")
          : isOutQ
            ? (remQ > 0 ? `chờ 503 ${formatPauseVi(remQ)}` : "chờ thăm dò 503")
            : "";
        const meta = [sv, outTag || (pos ? `#${pos}` : "")].filter(Boolean).join(", ");
        return meta ? `${s}.docx (${meta})` : `${s}.docx`;
      });
    const busyList = [...runningSet, ...queuedSet];
    const allStopping = busyList.length > 0 && busyList.every((s) => store.STOPPING_STEMS.has(s));
    const maxW = getEffectiveAllowedWorkers();
    const slotDesc = maxW > 0 ? `${runningList.length}/${maxW} luồng` : `${runningList.length} file`;
    const hasProxyLockQueued = Array.from(queuedSet).some((s) => store.QUEUED_PROXY_LOCK_STEMS.has(s));
    const hasOutageQueued = Array.from(queuedSet).some((s) => store.QUEUED_OUTAGE_STEMS.has(s) && !store.QUEUED_PROXY_LOCK_STEMS.has(s));
    const proxyLockPauseS = Number(store.PROXY_LOCK_PAUSE_REMAINING_S || 0);
    const outagePauseS = Number(store.OUTAGE_PAUSE_REMAINING_S || 0);
    if (allStopping) {
      box.textContent = `⏳ Đang dừng AI: ${runningList.concat(queuedList).join(", ")}...`;
    } else if (runningList.length === 0 && hasProxyLockQueued) {
      box.textContent = proxyLockPauseS > 0
        ? `⏸🔒 Đang chờ tài khoản Proxy tự mở khóa (còn ${formatPauseVi(proxyLockPauseS)}): ${queuedList.join(", ")}`
        : `⏸🔒 Đang chờ tài khoản Proxy mở khóa: ${queuedList.join(", ")}`;
    } else if (runningList.length === 0 && hasOutageQueued) {
      box.textContent = outagePauseS > 0
        ? `⏸ Tạm nghỉ bão 503 Google (còn ${formatPauseVi(outagePauseS)}) để bảo toàn RPD — sẽ tự thăm dò lại khi hết hạ nhiệt: ${queuedList.join(", ")}`
        : `⏸ Đang chờ tự thăm dò lại sau bão 503 Google: ${queuedList.join(", ")}`;
    } else if (runningList.length > 0 && queuedList.length > 0) {
      box.textContent = `⏳ Đang chạy AI (${slotDesc}): ${runningList.join(", ")} · Chờ lượt: ${queuedList.join(", ")}`;
    } else if (runningList.length > 0) {
      box.textContent = `⏳ Đang chạy AI (${slotDesc}): ${runningList.join(", ")}`;
    } else {
      box.textContent = `⏳ Đang chờ lượt AI: ${queuedList.join(", ")}`;
    }
    box.classList.remove("hidden");
    if (stopBtn) {
      stopBtn.classList.remove("hidden");
      stopBtn.disabled = allStopping;
      stopBtn.textContent = allStopping ? "⏳ Đang dừng..." : "⏹ Dừng";
      stopBtn.title = "Dừng tiến trình AI đang chạy";
    }
    syncRunPendingButtonUI();
    return;
  }

  box.classList.add("hidden");
  if (stopBtn) {
    stopBtn.classList.add("hidden");
    stopBtn.disabled = false;
    stopBtn.textContent = "⏹ Dừng";
  }
  syncRunPendingButtonUI();
}

export function sortFiles(list) {
  return [...list].sort((a, b) => {
    const cmp = (a.file || "").localeCompare(b.file || "", undefined, { numeric: true, sensitivity: "base" });
    return store.SORT_ORDER === "desc" ? -cmp : cmp;
  });
}

export function isApprovedStatus(st) {
  return st === "da_duyet" || st === "da_xuat";
}

export function isRowSuspiciousBlocked(r) {
  return Boolean(r && ((r.is_suspicious && r.suspicious_decision !== "valid") || r.suspicious_decision === "invalid"));
}

export function isRowStaleAbstract(r) {
  if (!r || isApprovedStatus(r.status) || r.suspicious_decision === "invalid") return false;
  return Array.isArray(r.stale_steps) && r.stale_steps.includes("abstract");
}

export function isRowNeedsJudge(r) {
  if (!r || r.status !== "da_co_nhap" || isRowSuspiciousBlocked(r) || isRowStaleAbstract(r)) return false;
  if (Number(r.n_errors || 0) > 0) return false;
  const hasScore = r.geval !== "" && r.geval !== null && r.geval !== undefined;
  const staleJudge = Array.isArray(r.stale_steps) && r.stale_steps.includes("judge");
  return !hasScore || staleJudge;
}

export function isRowUnprocessed(r) {
  if (!r || isApprovedStatus(r.status)) return false;
  return (
    r.status === "chua_xu_ly" ||
    r.status === "loi" ||
    r.status === "dang_lam_do" ||
    r.status === "can_xu_ly_tay"
  );
}

export function isRowEvalHighRisk(r) {
  return Boolean(r && r.eval_risk_level === "high");
}

export function isRowEvalWarnRisk(r) {
  return Boolean(r && (r.eval_risk_level === "high" || r.eval_risk_level === "medium"));
}

export function pendingFiles() {
  const f = $("filter-status") ? $("filter-status").value : "";
  const list = store.FILES.filter((r) => {
    if (isApprovedStatus(r.status)) return false;
    if (!f) return true;
    if (f === "__stale_abstract__") return isRowStaleAbstract(r);
    if (f === "__eval_high_risk__") return isRowEvalHighRisk(r);
    if (f === "__eval_warn_risk__") return isRowEvalWarnRisk(r);
    if (f === "__needs_judge__") return isRowNeedsJudge(r);
    if (f === "__suspicious_pending__") return Boolean(r.is_suspicious && !r.suspicious_decision);
    if (f === "__suspicious_invalid__") return Boolean(r.suspicious_decision === "invalid");
    return r.status === f;
  });
  return sortFiles(list);
}

export function approvedFiles() {
  const list = store.FILES.filter((r) => isApprovedStatus(r.status));
  return sortFiles(list);
}

export function filteredFiles() {
  // Dùng cho phím tắt Alt+↑/↓: duyệt qua cột Chờ duyệt trước, rồi tới Đã duyệt
  return [...pendingFiles(), ...approvedFiles()];
}

export function renderRpdStatus(rpdList) {
  const container = $("rpd-models-list");
  if (!container || !Array.isArray(rpdList)) return;
  if (store.LLM_PROVIDER === "openai_compat" && rpdList.length === 0) {
    store.RPD_STATUS = [];
    return;
  }
  store.RPD_STATUS = rpdList;
  container.innerHTML = "";
  for (const item of rpdList) {
    const model = item.model || "";
    const used = Number(item.used ?? 0);
    const okUsed = Number(item.ok_used ?? 0);
    const trUsed = Number(item.transient_used ?? 0);
    const limit = Number(item.limit ?? 0);
    const perKey = Number(item.rpd_per_key ?? limit);
    const keyCount = Number(item.key_count ?? 1);
    const exhKeys = Number(item.exhausted_keys ?? 0);
    const disKeys = Number(item.disabled_keys_count ?? 0);
    const manualKeys = Number(item.manual_locked_keys_count ?? 0);
    const availKeys = item.available_keys != null ? Number(item.available_keys) : Math.max(0, keyCount - exhKeys);
    const regUsed = Number(item.regional_rpm_429_used ?? 0);
    const regNote = regUsed > 0 ? ` · RPM vùng 429: ${regUsed}` : "";
    const disNote = disKeys > 0 ? ` · Khóa vĩnh viễn: ${disKeys}` : "";
    const manualNote = manualKeys > 0 ? ` · Khóa thủ công: ${manualKeys}` : "";
    const text = exhKeys > 0 ? `${model}: ${used}/${limit} (hết ${exhKeys} key)` : `${model}: ${used}/${limit}`;

    let stateCls = "rpd-ok";
    if ((limit > 0 && used >= limit) || (keyCount > 0 && exhKeys >= keyCount)) {
      stateCls = "rpd-exhausted";
    } else if ((limit > 0 && used / limit >= 0.8) || exhKeys > 0) {
      stateCls = "rpd-warn";
    } else if (used > 0) {
      stateCls = "rpd-active";
    }

    const span = document.createElement("span");
    span.className = `rpd-pill ${stateCls}`;
    span.dataset.model = model;
    span.setAttribute("role", "button");
    span.setAttribute("tabindex", "0");
    span.textContent = text;
    span.title = `${model}: Đã gửi ${used}/${limit} requests (Thành công: ${okUsed} · Lỗi 503/Timeout/Hủy: ${trUsed}${regNote}${disNote}${manualNote} · Còn ${availKeys}/${keyCount} key · ${perKey} RPD/key · Bấm để xem chi tiết từng key)`;
    container.appendChild(span);
  }
  syncRerunModelSelect(rpdList);
}

export function syncRerunModelSelect(rpdList = null, configuredModels = null) {
  const sel = $("sel-rerun-model");
  if (!sel) return;
  const prevVal = sel.value || "auto";
  const rpdArr = Array.isArray(rpdList) ? rpdList : Array.isArray(store.RPD_STATUS) ? store.RPD_STATUS : [];
  const rpdMap = new Map();
  for (const item of rpdArr) {
    if (item && item.model) rpdMap.set(String(item.model), item);
  }

  const orderedModels = [];
  const addModel = (m) => {
    const s = String(m || "").trim();
    if (s && s !== "auto" && !orderedModels.includes(s)) orderedModels.push(s);
  };
  if (Array.isArray(configuredModels)) {
    configuredModels.forEach(addModel);
  }
  for (const item of rpdArr) {
    if (item && item.model) addModel(item.model);
  }
  if (!orderedModels.length && sel.options) {
    Array.from(sel.options).forEach((o) => addModel(o.value));
  }
  if (!orderedModels.length) return;

  sel.innerHTML = "";
  const autoOpt = document.createElement("option");
  autoOpt.value = "auto";
  autoOpt.textContent = "Tự động (theo cấu hình)";
  sel.appendChild(autoOpt);

  for (const m of orderedModels) {
    const opt = document.createElement("option");
    opt.value = m;
    const info = rpdMap.get(m);
    if (info) {
      const used = Number(info.used ?? 0);
      const limit = Number(info.limit ?? 0);
      const rem = Math.max(0, limit - used);
      const keyCount = Number(info.key_count ?? 1);
      const exhKeys = Number(info.exhausted_keys ?? 0);
      const availKeys = info.available_keys != null ? Number(info.available_keys) : Math.max(0, keyCount - exhKeys);
      if ((limit > 0 && used >= limit) || (keyCount > 0 && availKeys <= 0)) {
        opt.textContent = `${m} (hết RPD · 0/${keyCount} key)`;
      } else if (limit > 0) {
        opt.textContent = `${m} (còn ${rem}/${limit} · ${availKeys}/${keyCount} key)`;
      } else {
        opt.textContent = m;
      }
    } else {
      opt.textContent = m;
    }
    sel.appendChild(opt);
  }

  const hasPrev = prevVal && orderedModels.includes(prevVal);
  sel.value = hasPrev ? prevVal : "auto";
  const isLocked = Boolean(sel.value && sel.value !== "auto");
  if (sel.classList) sel.classList.toggle("is-locked", isLocked);
  const resetBtn = $("btn-reset-rerun-model");
  if (resetBtn && resetBtn.classList) resetBtn.classList.toggle("hidden", !isLocked);
}

export function syncPoolScalingUI(scaling, opts = {}) {
  if (!scaling) return;
  const capVal = Number(scaling.max_workers || scaling.recommended_workers || 0);
  if (capVal > 0) {
    store.MAX_WORKERS = capVal;
  }
  if (!opts.preserveAllowedWorkers && scaling.recommended_workers) {
    store.ALLOWED_WORKERS = Number(scaling.recommended_workers);
  }
  const sel = $("sel-concurrency");
  if (sel) {
    const rec = Number(scaling.recommended_workers || 4);
    const kCount = Number(scaling.key_count || 0);
    const autoOpt = sel.querySelector('option[value="auto"]');
    if (autoOpt) {
      if (scaling.provider === "openai_compat") {
        const epN = Number(scaling.endpoint_count || 0);
        const actN = Number(scaling.active_endpoint_count ?? epN);
        const lockN = Number(scaling.locked_endpoint_count || 0);
        if (lockN > 0 && epN > 0) {
          autoOpt.textContent = actN > 0
            ? `Tự động: ${rec} luồng (${actN}/${epN} TK Proxy mở)`
            : `Tự động: 0/${epN} TK Proxy mở (đang khóa hết)`;
        } else {
          autoOpt.textContent = epN > 1
            ? `Tự động: ${rec} luồng (${epN} tài khoản Proxy)`
            : `Tự động: ${rec} luồng (Proxy)`;
        }
      } else {
        autoOpt.textContent = kCount > 0 ? `Tự động: ${rec} luồng (${kCount} keys)` : `Tự động (${rec} luồng)`;
      }
    }
    // Bổ sung các mức luồng được gợi ý vào dropdown nếu chưa có
    const opts = Array.isArray(scaling.concurrency_options) ? scaling.concurrency_options : [];
    const cap = Number(scaling.max_workers || 0);
    // Trần cứng max_workers: gỡ mọi mức luồng vượt trần (server cũng tự kẹp lại)
    if (cap > 0) {
      for (const o of Array.from(sel.options)) {
        if (o.value !== "auto" && Number(o.value) > cap) {
          if (o.selected) sel.value = "auto";
          o.remove();
        }
      }
    }
    const existingVals = new Set(Array.from(sel.options).map((o) => o.value));
    for (const val of opts) {
      const sVal = String(val);
      if (cap > 0 && Number(val) > cap) continue;
      if (!existingVals.has(sVal)) {
        const opt = document.createElement("option");
        opt.value = sVal;
        opt.textContent = `${val} luồng`;
        sel.appendChild(opt);
        existingVals.add(sVal);
      }
    }
  }
}

export async function loadFileList(keepCurrent = true, opts = {}) {
  const data = await api("/api/files");
  store.FILES = data.files || [];
  if (data.allowed_workers) {
    store.ALLOWED_WORKERS = Number(data.allowed_workers);
  }
  if (Array.isArray(data.running_stems)) {
    const srvSteps = data.running_steps || {};
    store.RUNNING_STEMS = new Set([...data.running_stems, ...store.LOCAL_RERUN_STEMS]);
    const srvQueued = Array.isArray(data.queued_rerun_stems) ? data.queued_rerun_stems : [];
    const srvQueuedSteps = data.queued_rerun_steps || {};
    const srvQueuedPos = data.queued_rerun_positions || {};
    const srvQueuedOutage = new Set(Array.isArray(data.queued_rerun_outage_stems) ? data.queued_rerun_outage_stems : []);
    const srvQueuedOutageS = data.queued_rerun_outage_s || {};
    const srvQueuedProxyLock = new Set(
      (Array.isArray(data.queued_reruns) ? data.queued_reruns : [])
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
    if (data.outage_pause_remaining_s !== undefined) {
      store.OUTAGE_PAUSE_REMAINING_S = Number(data.outage_pause_remaining_s || 0);
      store.OUTAGE_PAUSE_REASON = data.outage_pause_reason || "";
    }
    if (data.proxy_lock_pause_remaining_s !== undefined) {
      store.PROXY_LOCK_PAUSE_REMAINING_S = Number(data.proxy_lock_pause_remaining_s || 0);
      store.PROXY_LOCK_PAUSE_REASON = data.proxy_lock_pause_reason || "";
      store.PROXY_LOCK_PAUSE_LABEL = data.proxy_lock_pause_label || "";
      store.PROXY_LOCK_PAUSE_UNTIL_VI = data.proxy_lock_pause_until_vi || "";
    }
    const srvStopping = new Set(data.stopping_stems || []);
    for (const s of Array.from(store.STOPPING_STEMS)) {
      if (!store.RUNNING_STEMS.has(s) && !store.QUEUED_STEMS.has(s)) store.STOPPING_STEMS.delete(s);
    }
    for (const s of srvStopping) {
      if (store.RUNNING_STEMS.has(s) || store.QUEUED_STEMS.has(s)) store.STOPPING_STEMS.add(s);
    }
    const nextSteps = {};
    for (const s of store.RUNNING_STEMS) {
      nextSteps[s] = srvSteps[s] || store.RUNNING_STEPS[s] || "";
    }
    store.RUNNING_STEPS = nextSteps;
    const srvEndpoints = data.running_endpoints || {};
    const nextEndpoints = {};
    for (const s of store.RUNNING_STEMS) {
      if (srvEndpoints[s]) nextEndpoints[s] = srvEndpoints[s];
    }
    store.RUNNING_ENDPOINTS = nextEndpoints;
  }
  if (Array.isArray(data.batch_pending_stems)) {
    store.BATCH_PENDING_STEMS = new Set(data.batch_pending_stems);
  }
  if (Array.isArray(data.judge_pending_stems)) {
    store.JUDGE_PENDING_STEMS = new Set(data.judge_pending_stems);
  }
  if (data.batch_active !== undefined) {
    store.BATCH_ACTIVE = Boolean(data.batch_active);
    store.BATCH_MODE = store.BATCH_ACTIVE ? String(data.batch_mode || "pipeline") : "pipeline";
    store.PIPELINE_BATCH_ACTIVE =
      data.pipeline_batch_active !== undefined
        ? Boolean(data.pipeline_batch_active)
        : Boolean(store.BATCH_ACTIVE && store.BATCH_MODE !== "judge");
    store.JUDGE_BATCH_ACTIVE =
      data.judge_batch_active !== undefined
        ? Boolean(data.judge_batch_active)
        : Boolean(store.BATCH_ACTIVE && store.BATCH_MODE === "judge");
    store.JUDGE_BATCH_STOPPED = Boolean(data.judge_batch_stopped && store.JUDGE_BATCH_ACTIVE);
    if (!store.BATCH_ACTIVE) {
      store.BATCH_PENDING_STEMS = new Set();
      store.JUDGE_PENDING_STEMS = new Set();
    } else if (!store.JUDGE_BATCH_ACTIVE) {
      store.JUDGE_PENDING_STEMS = new Set();
    }
  }
  if (Array.isArray(data.proxy_endpoints)) {
    store.PROXY_ENDPOINTS = data.proxy_endpoints;
  }
  if (Array.isArray(data.proxy_model_outages)) {
    store.PROXY_MODEL_OUTAGES = data.proxy_model_outages;
  }
  const llmProvider = data.llm_provider || "gemini";
  store.LLM_PROVIDER = llmProvider;
  store.PROVIDER_INFO = data.provider_info || null;
  syncProviderBarUI(llmProvider, store.PROVIDER_INFO, store.PROXY_PROBE);
  renderProxyLiveAccounts(store.PROXY_ENDPOINTS);
  renderProxyModelOutages(store.PROXY_MODEL_OUTAGES);

  if (data.pool_scaling) {
    syncPoolScalingUI(data.pool_scaling, { preserveAllowedWorkers: Boolean(data.allowed_workers) });
  }
  if (data.allowed_workers) {
    store.ALLOWED_WORKERS = Number(data.allowed_workers);
  }
  if (llmProvider === "openai_compat") {
    store.RPD_STATUS = [];
  } else if (Array.isArray(data.rpd_status) && data.rpd_status.length > 0) {
    renderRpdStatus(data.rpd_status);
  } else {
    const primary = data.primary_model || "gemini-4-hydrogen";
    const fallbacks = (data.fallback_models || []).filter((m) => m && m !== primary);
    const chain = [primary, ...fallbacks];
    const kCount = Math.max(1, Number(data.api_key_count || 1));
    const fallbackRpd = chain.map((m) => {
      const perKey = m.toLowerCase().includes("lite") ? 500 : 20;
      return {
        model: m,
        used: 0,
        limit: perKey * kCount,
        rpd_per_key: perKey,
        key_count: kCount,
        exhausted_keys: 0,
      };
    });
    renderRpdStatus(fallbackRpd);
  }
  if (Array.isArray(data.configured_models) && data.configured_models.length > 0) {
    syncRerunModelSelect(store.RPD_STATUS, data.configured_models);
  }
  const memBtn = $("btn-memory-modal");
  if (memBtn) {
    const ms = data.memory_stats || {};
    const rulesN = Number(ms.distilled_rules_count || 0);
    const rulesOn = ms.distilled_rules_enabled !== false;
    const learnedN = Number(data.learned_count || ms.total_approved_learned || 0);
    const extra = rulesN > 0 && rulesOn ? ` · ${rulesN} quy tắc` : "";
    memBtn.textContent = learnedN > 0 ? `🧠 Bộ nhớ (${learnedN}${extra})` : "🧠 Bộ nhớ học";
  }
  const evalBtn = $("btn-eval-opt-modal");
  if (evalBtn) {
    const eos = data.eval_opt_stats || {};
    const nSamples = Number(eos.sample_count || 0);
    if (eos.has_calibration && eos.enabled && nSamples > 0) {
      evalBtn.textContent = `🎯 Tối ưu Đạt (${nSamples})`;
    } else if (eos.has_calibration && !eos.enabled) {
      evalBtn.textContent = "🎯 Tối ưu Đạt (Tắt)";
    } else {
      evalBtn.textContent = "🎯 Tối ưu Đạt";
    }
  }
  const badge = $("mode-badge");
  if (badge) {
    if (data.mock) {
      badge.textContent = "Chế độ giả lập (--mock)";
      badge.style.background = "";
      badge.style.color = "";
    } else if (llmProvider === "openai_compat") {
      badge.textContent = formatProxyBadgeText(data);
      badge.style.background = "#0f766e";
      badge.style.color = "#ffffff";
    } else if (!data.has_api_key) {
      badge.textContent = "Chưa có GEMINI_API_KEY (dùng --mock hoặc đổi sang Proxy Web)";
      badge.style.background = "";
      badge.style.color = "";
    } else {
      const fb = (data.fallback_models || []).slice(0, 2).join(" → ");
      const keysCount = data.api_key_count ? ` · 🔑 ${data.api_key_count} keys` : "";
      const learned = data.learned_count ? ` · 🧠 Đã học: ${data.learned_count} bài duyệt` : "";
      badge.textContent = `Model chính: ${data.primary_model || "gemini-4-hydrogen"}${fb ? ` (dự phòng: ${fb}...)` : ""}${keysCount}${learned}`;
      badge.style.background = "#1d4ed8";
      badge.style.color = "#ffffff";
    }
  }
  renderFileList();
  syncRunningProgressBar();
  if (_syncRerunButtonsHandler) {
    _syncRerunButtonsHandler();
  }
  if (!keepCurrent || !store.CURRENT_STEM) {
    if (store.FILES.length > 0 && _selectFileHandler) {
      await _selectFileHandler(store.FILES[0].file.replace(/\.docx$/i, ""));
    }
  } else if (store.CURRENT_STEM && _selectFileHandler && !opts.skipCurrentSync) {
    const curRow = store.FILES.find((r) => r.file.replace(/\.docx$/i, "") === store.CURRENT_STEM);
    const st = store.CURRENT_STATE;
    if (curRow && st) {
      const serverChanged =
        (curRow.updated_at && st.updated_at && curRow.updated_at !== st.updated_at) ||
        curRow.status !== st.status ||
        curRow.abstract_words !== ((st.abstract || {}).words || 0) ||
        curRow.extract_words !== ((st.extract || {}).words || 0) ||
        curRow.label !== ((st.label || {}).value || "") ||
        curRow.n_errors !== ((st.checks || {}).n_errors || 0) ||
        curRow.n_warnings !== ((st.checks || {}).n_warnings || 0) ||
        Boolean(curRow.is_suspicious) !== Boolean(st.is_suspicious) ||
        (curRow.suspicious_decision || "") !== (st.suspicious_decision || "") ||
        Number(curRow.current_version || 0) !== Number(st.current_version || 0) ||
        JSON.stringify(curRow.stale_steps || []) !== JSON.stringify(st.stale_steps || []) ||
        (curRow.stale_reason || "") !== (st.stale_reason || "");
      const activeId = document.activeElement ? document.activeElement.id : "";
      const isActivelyEditing =
        !isStemBusy(store.CURRENT_STEM) &&
        (activeId === "txt-extract" ||
          activeId === "txt-abstract" ||
          activeId === "sel-style" ||
          activeId === "version-note");
      if (serverChanged && !isActivelyEditing) {
        await _selectFileHandler(store.CURRENT_STEM, {
          silent: true,
          onlyIfCurrent: true,
          skipSidebarRender: true,
        });
      }
    }
  }
}

function buildFileItemState(r, defaultPillText) {
  const stem = r.file.replace(/\.docx$/i, "");
  const isRunning = isStemRunning(stem);
  const isQueued = isStemQueued(stem);
  const isBusy = isRunning || isQueued;
  const isStopping = isBusy && store.STOPPING_STEMS.has(stem);
  const stepCode = isQueued
    ? ((store.QUEUED_STEPS && store.QUEUED_STEPS[stem]) || "")
    : ((store.RUNNING_STEPS && store.RUNNING_STEPS[stem]) || r.current_step || "");
  const stepVi = STEP_SHORT_VI[stepCode] || "";
  const qPos = store.QUEUED_POSITIONS ? store.QUEUED_POSITIONS[stem] : 0;
  const suspDecision = r.suspicious_decision || "";
  const isSusp = Boolean(r.is_suspicious);
  let pillClass = isRunning ? "st-running" : isQueued ? "st-queued" : `st-${r.status}`;
  let pillText = defaultPillText;
  if (isRunning) {
    const epTag = (store.RUNNING_ENDPOINTS && store.RUNNING_ENDPOINTS[stem]) || "";
    const runMeta = [stepVi, epTag].filter(Boolean).join(" · ");
    pillText = isStopping ? "⏳ Đang dừng..." : (runMeta ? `⏳ Đang chạy (${runMeta})...` : "⏳ Đang chạy AI...");
  } else if (isQueued) {
    if (isStopping) {
      pillText = "⏳ Đang dừng...";
    } else if (store.QUEUED_PROXY_LOCK_STEMS.has(stem)) {
      const remS = Number((store.QUEUED_OUTAGE_S || {})[stem] || 0);
      pillText = remS > 0
        ? `⏸🔒 Chờ mở khóa Proxy (${formatPauseVi(remS)})`
        : "⏸🔒 Chờ mở khóa Proxy";
    } else if (isStemOutageQueued(stem)) {
      const remS = Number((store.QUEUED_OUTAGE_S || {})[stem] || 0);
      pillText = remS > 0
        ? `⏸ Chờ bão 503 (${formatPauseVi(remS)})`
        : (stepVi ? `⏸ Chờ thăm dò 503 (${stepVi})` : "⏸ Chờ thăm dò 503");
    } else {
      pillText = stepVi
        ? `⏳ Chờ lượt${qPos ? ` #${qPos}` : ""} (${stepVi})`
        : `⏳ Chờ lượt${qPos ? ` #${qPos}` : ""}...`;
    }
  } else if (suspDecision === "invalid" && !isApprovedStatus(r.status)) {
    pillClass = "st-suspicious-invalid";
    pillText = "⛔ Đã hủy";
  } else if (isSusp && !suspDecision && r.status === "chua_xu_ly") {
    pillClass = "st-suspicious-pending";
    pillText = "⏸ Chờ xem xét";
  }
  const stopItemHtml = isBusy
    ? `<button type="button" class="btn-stop-item" data-stop-stem="${escapeHtml(stem)}" title="${isStopping ? "Đang dừng..." : isQueued ? `Hủy chờ lượt AI cho ${escapeHtml(r.file)}` : `Dừng chạy AI cho ${escapeHtml(r.file)}`}" ${isStopping ? "disabled" : ""}>${isStopping ? "⏳" : "⏹"}</button>`
    : "";
  const reasonsHint = (r.suspicious_reasons || []).join("; ") || r.suspicious_note || "File có dấu hiệu lỗi cần hủy";
  let suspBadge = "";
  if (suspDecision === "invalid") {
    const manualTag = !isSusp ? " (thủ công)" : "";
    suspBadge = `<span class="badge-suspicious-invalid" title="Đã đánh dấu không hợp lệ / hủy bài${manualTag} — không chạy AI. Lý do: ${escapeHtml(reasonsHint)}">⛔ Hủy bài</span>`;
  } else if (isSusp) {
    if (suspDecision === "valid") {
      suspBadge = `<span class="badge-suspicious-valid" title="Đã xem và xác nhận hợp lệ (được phép chạy AI). Cảnh báo ban đầu: ${escapeHtml(reasonsHint)}">✓ Hợp lệ</span>`;
    } else {
      suspBadge = `<span class="badge-suspicious" title="Không chạy tự động — bấm để xem nội dung và quyết định hợp lệ hay hủy: ${escapeHtml(reasonsHint)}">⚠️ Nghi hủy</span>`;
    }
  }
  let staleBadge = "";
  if (!isBusy && isRowStaleAbstract(r) && !isRowSuspiciousBlocked(r)) {
    const staleHint = r.stale_reason
      ? `${r.stale_reason} — Bấm '▶ Chạy AI' để tự động chạy lại từ bước Biên soạn (giữ nguyên phong cách & Bản trích chọn).`
      : "Đã chỉnh sửa phong cách hoặc Bản trích chọn — Bấm '▶ Chạy AI' để chạy lại từ bước Biên soạn.";
    staleBadge = `<span class="badge-stale-abstract" title="${escapeHtml(staleHint)}">↻ Cần biên soạn lại</span>`;
  }
  let evalRiskBadge = "";
  if (!isBusy && r.eval_risk_level && r.eval_pass_prob !== null && r.eval_pass_prob !== undefined) {
    const pct = Math.round(Number(r.eval_pass_prob) * 100);
    const flags = [];
    if (r.eval_rouge_high) flags.push("ROUGE-2");
    if (r.eval_geval_high) flags.push("G-Eval");
    if (r.eval_bart_high) flags.push("BARTScore");
    const reasonHint = (r.eval_risk_reasons || []).join("; ");
    const flagPart = flags.length ? ` · Nguy cơ: ${flags.join(", ")}` : "";
    const tip = `Dự báo Đạt: ${pct}%${flagPart}${reasonHint ? ` — ${reasonHint}` : ""}`;
    if (r.eval_risk_level === "high") {
      evalRiskBadge = `<span class="badge-eval-risk badge-eval-high" title="${escapeHtml(tip)}">🔴 ${pct}%</span>`;
    } else if (r.eval_risk_level === "medium") {
      evalRiskBadge = `<span class="badge-eval-risk badge-eval-med" title="${escapeHtml(tip)}">🟡 ${pct}%</span>`;
    } else {
      evalRiskBadge = `<span class="badge-eval-risk badge-eval-low" title="${escapeHtml(tip)}">🟢 ${pct}%</span>`;
    }
  }
  return { stem, isBusy, pillClass, pillText, stopItemHtml, suspBadge, staleBadge, evalRiskBadge };
}

export function syncActiveFileItem() {
  const cur = store.CURRENT_STEM;
  let matched = false;
  for (const listId of ["file-list", "done-list"]) {
    const ul = $(listId);
    if (!ul) continue;
    ul.querySelectorAll(".file-item[data-stem]").forEach((li) => {
      const isCur = Boolean(cur && li.dataset.stem === cur);
      li.classList.toggle("active", isCur);
      if (isCur) matched = true;
    });
  }
  return matched;
}

export function renderFileList() {
  const allPending = store.FILES.filter((r) => !isApprovedStatus(r.status));
  const allApproved = approvedFiles();
  const draftCount = allPending.filter((r) => r.status === "da_co_nhap").length;
  const unprocessedCount = allPending.filter(
    (r) => r.status === "chua_xu_ly" || r.status === "dang_lam_do" || r.status === "can_xu_ly_tay"
  ).length;
  const errorCount = allPending.filter((r) => r.status === "loi").length;
  const staleCount = allPending.filter((r) => isRowStaleAbstract(r)).length;
  const highRiskCount = allPending.filter((r) => isRowEvalHighRisk(r)).length;
  const suspBlockedCount = allPending.filter((r) => isRowSuspiciousBlocked(r)).length;

  setText("cnt-total", store.FILES.length);
  setText("cnt-draft", draftCount);
  setText("cnt-unprocessed", unprocessedCount);
  setText("cnt-stale", staleCount);
  setText("cnt-high-risk", highRiskCount);
  setText("cnt-suspicious", suspBlockedCount);
  setText("cnt-approved", allApproved.length);
  setText("badge-pending", allPending.length);
  setText("done-count", allApproved.length);
  const staleWrap = $("cnt-stale-wrap");
  if (staleWrap) {
    staleWrap.classList.toggle("hidden", staleCount === 0);
    staleWrap.title = `${staleCount} file đã sửa phong cách/trích chọn — sẽ được ưu tiên chạy lại từ bước Biên soạn khi bấm '▶ Chạy AI'`;
  }
  const highRiskWrap = $("cnt-high-risk-wrap");
  if (highRiskWrap) {
    highRiskWrap.classList.toggle("hidden", highRiskCount === 0);
    highRiskWrap.title = `${highRiskCount} file được bộ dự báo đánh dấu Rủi ro trượt cao (🔴) — lọc bằng '🔴 Rủi ro trượt cao' để rà ưu tiên`;
  }
  const suspWrap = $("cnt-suspicious-wrap");
  if (suspWrap) {
    suspWrap.classList.toggle("hidden", suspBlockedCount === 0);
    suspWrap.title = `${suspBlockedCount} file nghi hủy chưa được xác nhận hợp lệ (không tự chạy AI)`;
  }
  const unprocWrap = $("cnt-unprocessed-wrap");
  if (unprocWrap) {
    unprocWrap.title = errorCount > 0
      ? `Số file chưa xử lý (ngoài ra còn ${errorCount} file lỗi)`
      : "Số file chưa xử lý";
  }
  if ($("btn-clear-pending")) $("btn-clear-pending").disabled = allPending.length === 0;
  if ($("btn-clear-approved")) $("btn-clear-approved").disabled = allApproved.length === 0;

  const ul = $("file-list");
  if (!ul) return;
  withPreservedScroll(ul, () => {
    ul.innerHTML = "";
    const list = pendingFiles();
    if (!list.length) {
      ul.innerHTML = `<li class="muted" style="padding:10px 12px">Không có file nào trong mục này.</li>`;
    } else {
      const frag = typeof document.createDocumentFragment === "function" ? document.createDocumentFragment() : null;
      const target = frag || ul;
      for (const r of list) {
        const { stem, isBusy, pillClass, pillText, stopItemHtml, suspBadge, staleBadge, evalRiskBadge } = buildFileItemState(r, r.status_vi);
        const li = document.createElement("li");
        li.className = "file-item" + (stem === store.CURRENT_STEM ? " active" : "");
        li.dataset.stem = stem;
        li.innerHTML = `
          <div class="file-item-top">
            <span style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap">${escapeHtml(r.file)} ${evalRiskBadge} ${suspBadge} ${staleBadge}</span>
            <span style="display:flex;align-items:center;gap:4px">
              <span class="status-pill ${pillClass}">${escapeHtml(pillText)}</span>
              ${stopItemHtml}
              <button class="btn-del-item" data-del-stem="${stem}" title="${isBusy ? "Hãy dừng AI trước khi xóa file" : `Xóa file ${escapeHtml(r.file)}`}" ${isBusy ? "disabled" : ""}>✕</button>
            </span>
          </div>
          <div class="file-item-sub">
            <span>${escapeHtml(r.label || "(chưa gán nhãn)")}${r.model_used ? ` <strong style="color:#1d4ed8">[${escapeHtml(r.model_used)}]</strong>` : ""}</span>
            <span>${r.n_errors ? `Lỗi: ${r.n_errors}` : `CB: ${r.n_warnings || 0}`}</span>
          </div>
        `;
        const stopBtn = li.querySelector(".btn-stop-item");
        if (stopBtn) {
          stopBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            if (_stopFileHandler) _stopFileHandler(stem);
          });
        }
        li.querySelector(".btn-del-item").addEventListener("click", (e) => {
          e.stopPropagation();
          if (isStemBusy(stem)) return;
          deleteFiles("selected", [stem], `Bạn có chắc muốn xóa file '${r.file}'?`);
        });
        li.addEventListener("click", () => {
          if (_selectFileHandler) _selectFileHandler(stem);
        });
        target.appendChild(li);
      }
      if (frag) ul.appendChild(frag);
    }
  });
  renderDoneList();
  syncRunPendingButtonUI();
}

export function renderDoneList() {
  const doneUl = $("done-list");
  if (!doneUl) return;
  const doneFiles = approvedFiles();
  withPreservedScroll(doneUl, () => {
    doneUl.innerHTML = "";
    if (!doneFiles.length) {
      doneUl.innerHTML = `<li class="muted" style="padding:10px 12px">Chưa có file nào đã duyệt.</li>`;
    } else {
      const frag = typeof document.createDocumentFragment === "function" ? document.createDocumentFragment() : null;
      const target = frag || doneUl;
      for (const r of doneFiles) {
        const { stem, isBusy, pillClass, pillText, stopItemHtml, suspBadge, evalRiskBadge } = buildFileItemState(r, "Đã duyệt");
        const li = document.createElement("li");
        li.className = "file-item" + (stem === store.CURRENT_STEM ? " active" : "");
        li.dataset.stem = stem;
        li.innerHTML = `
          <div class="file-item-top">
            <span style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap">
              <strong>${escapeHtml(r.file)}</strong>
              ${evalRiskBadge}
              ${suspBadge}
            </span>
            <span style="display:flex;align-items:center;gap:4px">
              <span class="status-pill ${pillClass}">${escapeHtml(pillText)}</span>
              ${stopItemHtml}
              <button class="btn-del-item" data-del-stem="${stem}" title="${isBusy ? "Hãy dừng AI trước khi xóa file" : `Xóa file ${escapeHtml(r.file)}`}" ${isBusy ? "disabled" : ""}>✕</button>
            </span>
          </div>
          <div class="done-item-actions">
            <span class="muted">${escapeHtml(r.label || "")}</span>
          </div>
        `;
        const stopBtn = li.querySelector(".btn-stop-item");
        if (stopBtn) {
          stopBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            if (_stopFileHandler) _stopFileHandler(stem);
          });
        }
        li.querySelector(".btn-del-item").addEventListener("click", (e) => {
          e.stopPropagation();
          if (isStemBusy(stem)) return;
          deleteFiles("selected", [stem], `Bạn có chắc muốn xóa file '${r.file}'?`);
        });
        li.addEventListener("click", () => {
          if (_selectFileHandler) _selectFileHandler(stem);
        });
        target.appendChild(li);
      }
      if (frag) doneUl.appendChild(frag);
    }
  });
}

export function moveFile(delta) {
  const list = filteredFiles();
  if (!list.length) return;
  const idx = list.findIndex((r) => r.file.replace(/\.docx$/i, "") === store.CURRENT_STEM);
  const nextIdx = Math.max(0, Math.min(list.length - 1, (idx < 0 ? 0 : idx) + delta));
  const stem = list[nextIdx].file.replace(/\.docx$/i, "");
  if (stem !== store.CURRENT_STEM && _selectFileHandler) _selectFileHandler(stem);
}

export async function deleteFiles(mode, stems = [], confirmMsg = "") {
  if (confirmMsg && !window.confirm(confirmMsg)) return;
  try {
    const data = await api("/api/delete-files", {
      method: "POST",
      body: JSON.stringify({ mode, stems }),
    });
    for (const f of data.deleted || []) {
      const st = f.replace(/\.docx$/i, "");
      if (store.CURRENT_STEM === st) {
        store.CURRENT_STEM = null;
        store.CURRENT_STATE = null;
        store.CURRENT_UNITS = null;
      }
    }
    await loadFileList(false);
    if (!store.FILES.length) {
      $("editor-pane").classList.add("hidden");
      $("empty-state").classList.remove("hidden");
    }
    const archCnt = Number(data.archived_count || 0);
    const alreadyCnt = Number(data.already_archived_count || 0);
    const alreadyBatches = Array.isArray(data.already_archived_batches) ? data.already_archived_batches : [];
    const batchHint = alreadyBatches.length ? ` (${alreadyBatches.slice(0, 2).join(", ")})` : "";
    let archPart = "";
    if (archCnt > 0 && data.archive_batch_id && alreadyCnt > 0) {
      archPart = ` (tự sao lưu ${archCnt} bài mới/đã sửa vào archive/${data.archive_batch_id}; ${alreadyCnt} bài đã lưu sẵn trong kho)`;
    } else if (archCnt > 0 && data.archive_batch_id) {
      archPart = ` (đã tự sao lưu ${archCnt} bài vào archive/${data.archive_batch_id})`;
    } else if (alreadyCnt > 0) {
      archPart = ` (${alreadyCnt} bài đã lưu sẵn trong kho${batchHint}, không tạo bản trùng)`;
    }
    showToast(`Đã xóa ${data.count} file${archPart}.`);
  } catch (err) {
    showToast(err.message, true);
  }
}
