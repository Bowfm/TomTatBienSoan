// Hộp thoại xem trước bảng .docx, xem nhật ký Gemini (Logs) thời gian thực và tự động kiểm tra cập nhật GitHub
import {
  STEP_NAMES_VI,
  VERSION_SOURCE_VI,
  computePrevRollbackTarget,
  formatVersionTime,
  hasUnsavedVersionChanges,
  registerPreviewVersionHandler,
  restoreVersion,
} from "./editor.js";
import { loadFileList, renderRpdStatus } from "./sidebar.js";
import { isStemBusy, store } from "./state.js";
import { $, api, escapeHtml, showToast } from "./utils.js";

let LOGS_POLL_TIMER = null;
let LOGS_TICK_TIMER = null;
let LOGS_IN_FLIGHT = false;
let LOG_VIEW_STEM = null;

export function stopLogsPolling() {
  if (LOGS_POLL_TIMER) {
    clearInterval(LOGS_POLL_TIMER);
    LOGS_POLL_TIMER = null;
  }
  if (LOGS_TICK_TIMER) {
    clearInterval(LOGS_TICK_TIMER);
    LOGS_TICK_TIMER = null;
  }
  LOGS_IN_FLIGHT = false;
}

function setPreviewModalWide(wide) {
  const box = document.querySelector("#preview-modal .modal-box");
  if (box) box.classList.toggle("modal-box-wide", Boolean(wide));
}

export function closePreviewModal() {
  stopLogsPolling();
  setPreviewModalWide(false);
  const modal = $("preview-modal");
  if (modal) modal.classList.add("hidden");
}

function formatDocUnitsText(units) {
  const paras = [];
  let curPara = null;
  let curParts = [];
  for (const u of units || []) {
    if (curPara !== null && u.para !== curPara) {
      paras.push(curParts.join(" "));
      curParts = [];
    }
    curPara = u.para;
    curParts.push(u.text);
  }
  if (curParts.length) paras.push(curParts.join(" "));
  return paras.join("\n");
}

export function openPreviewModal() {
  stopLogsPolling();
  setPreviewModalWide(false);
  if (!store.CURRENT_UNITS) return;
  const fileName =
    (store.CURRENT_STATE && store.CURRENT_STATE.file) ||
    (store.CURRENT_STEM ? `${store.CURRENT_STEM}.docx` : "");
  if ($("preview-modal-title")) {
    $("preview-modal-title").textContent = fileName
      ? `Xem trước bảng .docx cuối cùng — ${fileName}`
      : "Xem trước bảng .docx cuối cùng";
  }
  const body = $("preview-modal-body");
  if (body) body.innerHTML = `<table class="docx-preview-table" id="preview-table"></table>`;
  const tbl = $("preview-table");
  tbl.innerHTML = "";
  const addRow = (tag, text, yellow = false) => {
    const tr = document.createElement("tr");
    if (yellow) tr.className = "row-yellow";
    tr.innerHTML = `<td><div class="row-tag">${escapeHtml(tag)}</div><div class="preview-body">${escapeHtml(text || "")}</div></td>`;
    tbl.appendChild(tr);
  };
  addRow("Hàng 1 — Query", store.CURRENT_UNITS.query || "");
  for (const d of store.CURRENT_UNITS.docs || []) {
    addRow(`Hàng ${d.row + 1} — Văn bản gốc ${d.n} (${d.words} từ)`, formatDocUnitsText(d.units));
  }
  addRow("Gợi ý trích chọn của AI", store.CURRENT_UNITS.ai_extract || "");
  addRow("Gợi ý biên soạn của AI", store.CURRENT_UNITS.ai_abstract || "");
  addRow("Hàng điền 1 — Phong cách chức năng", $("sel-style").value, true);
  addRow("Hàng điền 2 — Bản trích chọn", $("txt-extract").value, true);
  addRow("Hàng điền 3 — Bản biên soạn", $("txt-abstract").value, true);
  $("preview-modal").classList.remove("hidden");
}

function formatWaitLogLabels(lg) {
  if (lg.phase === "waiting_pace") {
    return {
      badge: "⏳ Đang chờ tài khoản Proxy rảnh / giãn nhịp...",
      body: `⏳ Luồng đang chờ một tài khoản Proxy khỏe rảnh lượt (hoặc hết khoảng giãn nhịp an toàn) trước khi gửi prompt cho model ${lg.model || "Proxy"}...`,
    };
  }
  const w = lg.wait_s;
  const reason = lg.wait_reason || "";
  if (reason === "qps_payload" || reason === "qps_gateway") {
    return {
      badge: `⏳ Đang chờ hạ nhiệt 429 QPS (${w}s) trước khi gọi lại...`,
      body: `⏳ Luồng đang chờ hạ nhiệt 429 QPS (${w}s) trên ${lg.key_label || "API key"} để tránh lỗi trùng lặp payload, sau đó sẽ gửi request ngay...`,
    };
  }
  if (reason === "dispatch_stagger") {
    return {
      badge: `⏳ Đang giãn nhịp luồng (${w}s) trước khi gọi API...`,
      body: `⏳ Luồng đang xếp hàng giãn nhịp giữa các luồng (${w}s) trên ${lg.key_label || "API key"} để tránh bắn dồn, sau đó sẽ gửi request ngay...`,
    };
  }
  if (reason === "cooldown") {
    return {
      badge: `⏳ Đang chờ hết hạ nhiệt key (${w}s) trước khi gọi API...`,
      body: `⏳ Luồng đang chờ hết thời gian hạ nhiệt key (${w}s) trên ${lg.key_label || "API key"}, sau đó sẽ gửi request ngay...`,
    };
  }
  return {
    badge: `⏳ Đang chờ giãn cách RPM (${w}s) trước khi gọi API...`,
    body: `⏳ Luồng đang chờ giãn cách RPM (${w}s) trên ${lg.key_label || "API key"} để tránh lỗi 429, sau đó sẽ gửi request ngay...`,
  };
}

export function formatSkippedLogLabels(lg) {
  const action = lg.action || "";
  const keyText = lg.key_label || "API key";
  const modelText = lg.model || "model";
  const waitNote = Number(lg.wait_s || 0) > 0 ? ` sau khi chờ giãn nhịp ${lg.wait_s}s` : "";
  if (action === "requeue_after_wait") {
    return {
      badge: "⏭ Đã bỏ qua (chưa gọi API — key vừa bị luồng khác đánh dấu hết quota/hạ nhiệt)",
      body: `⏭ Lượt gọi trên ${keyText} (${modelText}) đã được hủy trước khi gửi lên Google${waitNote} vì key này vừa bị luồng song song khác đánh dấu hết quota/khóa/hạ nhiệt (hoặc trùng nhịp RPM). Không tốn request / 0 RPD — hệ thống đã tự chuyển sang key kế tiếp.`,
    };
  }
  if (action === "fallback_model_outage") {
    return {
      badge: "⏭ Đã bỏ qua (chưa gọi API — model vừa vào trạng thái tạm hạ nhiệt 503/timeout)",
      body: `⏭ Lượt gọi trên ${modelText} (${keyText}) đã được hủy trước khi gửi lên Google${waitNote} vì model này vừa được luồng khác đưa vào trạng thái tạm hạ nhiệt (bão 503 / timeout). Không tốn request / 0 RPD — hệ thống đã tự chuyển sang model dự phòng.`,
    };
  }
  if (action === "fallback_slow_model") {
    return {
      badge: "⏭ Đã bỏ qua (chưa gọi API — model đang chậm, chuyển model nhanh hơn)",
      body: `⏭ Lượt gọi trên ${modelText} (${keyText}) đã được hủy trước khi gửi lên Google${waitNote} vì model này đang phản hồi quá chậm ở bước nhẹ. Không tốn request / 0 RPD — hệ thống đã tự chuyển sang model dự phòng nhanh hơn.`,
    };
  }
  if (action === "fallback_qps_wait") {
    return {
      badge: "⏭ Đã bỏ qua (chưa gọi API — chờ hạ nhiệt 429 QPS quá lâu, chuyển model)",
      body: `⏭ Lượt gọi trên ${modelText} (${keyText}) đã được hủy trước khi gửi lên Google${waitNote} vì hàng chờ hạ nhiệt 429 QPS kéo dài. Không tốn request / 0 RPD — hệ thống đã tự chuyển sang model dự phòng.`,
    };
  }
  return {
    badge: "⏭ Đã bỏ qua (chưa gọi API)",
    body: `⏭ Lượt gọi trên ${keyText} (${modelText}) đã được bỏ qua trước khi gửi lên Google${waitNote}. Không tốn request / 0 RPD.`,
  };
}

function formatRunningLogLabels(lg) {
  const modeTag = lg.background
    ? (lg.stream ? "chạy nền · stream" : "chạy nền")
    : (lg.stream ? "stream" : "trực tiếp");
  const sp = String(lg.stream_phase || "").toLowerCase();
  const txtChars = Number(lg.stream_text_chars || 0);
  const thoughtChars = Number(lg.stream_thought_chars || 0);
  const reconns = Number(lg.stream_reconnects || 0);
  const keyText = lg.key_label || "API key";
  const reconnNote = reconns > 0 ? ` · đã nối lại ${reconns} lần` : "";

  if (sp === "queued") {
    return {
      badge: `⏳ Đang xếp hàng trên máy chủ Google (${modeTag})...`,
      body: `⏳ Yêu cầu tới ${lg.model} (${keyText}) đang ở hàng đợi máy chủ Google (queued, ${modeTag}). Hệ thống sẽ tự ngắt sớm sau 5 phút nếu chưa được đưa vào chạy để trượt sang model dự phòng.`,
    };
  }
  if (sp === "thinking") {
    const thInfo = thoughtChars > 0 ? ` · ~${thoughtChars} ký tự tóm tắt` : "";
    return {
      badge: `🧠 Đang suy nghĩ (${modeTag}${thInfo}${reconnNote})...`,
      body: `🧠 Model ${lg.model} (${keyText}) đang suy luận tích cực theo thời gian thực (${modeTag}${thInfo}${reconnNote}). Kết nối đang hoạt động bình thường, vui lòng chờ model hoàn tất...`,
    };
  }
  if (sp === "writing") {
    const wrInfo = txtChars > 0 ? ` · ${txtChars} ký tự` : "";
    return {
      badge: `✍️ Đang viết kết quả (${modeTag}${wrInfo}${reconnNote})...`,
      body: `✍️ Model ${lg.model} (${keyText}) đã suy nghĩ xong và đang trả dần kết quả JSON (${txtChars} ký tự đã nhận, ${modeTag}${reconnNote})...`,
    };
  }
  if (sp === "reconnecting") {
    return {
      badge: `🔄 Đang nối lại luồng #${Math.max(1, reconns)} (${modeTag})...`,
      body: `🔄 Luồng SSE tạm gián đoạn nhưng tác vụ chạy nền trên server Google vẫn tiếp tục chạy. Đang tự động nối lại luồng #${Math.max(1, reconns)} từ sự kiện cuối (0 RPD thừa)...`,
    };
  }
  if (lg.background) {
    return {
      badge: lg.stream
        ? `⚡ Đang gọi Gemini API (chạy nền · stream${reconnNote})...`
        : "⚡ Đang gọi Gemini API (chạy nền)...",
      body: `⏳ Đã gửi prompt tới model ${lg.model} (${keyText}) ở chế độ ${modeTag} (vượt trần 600s phía Google), đang chờ Gemini suy nghĩ và trả kết quả JSON...`,
    };
  }
  return {
    badge: lg.stream
      ? "⚡ Đang gọi Gemini API (stream)..."
      : "⚡ Đang gọi Gemini API trực tiếp...",
    body: `⏳ Đã gửi prompt tới model ${lg.model} (${keyText}), đang chờ Gemini suy nghĩ và trả kết quả JSON theo thời gian thực...`,
  };
}

export function buildLogSummaryHtml(lg) {
  const u = lg.usage || {};
  const tok = u.total_tokens
    ? `${u.total_tokens} tokens (in:${u.total_input_tokens || 0}, out:${u.total_output_tokens || 0}, think:${u.total_thought_tokens || 0})`
    : "";
  const stepVi = STEP_NAMES_VI[lg.step] ? `${lg.step} (${STEP_NAMES_VI[lg.step]})` : lg.step;
  const keyBadge = lg.key_label
    ? ` · <span style="color:#475569;font-family:Consolas,monospace;font-size:12px">${escapeHtml(lg.key_label)}</span>`
    : "";

  let stBadge = "";
  let durHtml = `<strong>${lg.duration_s ?? 0}s</strong>`;
  if (lg.in_progress) {
    durHtml = `<strong class="live-elapsed" data-started="${lg.started_epoch || 0}">${lg.duration_s ?? 0}s</strong>`;
    if (lg.phase === "waiting_rpm" || lg.phase === "waiting_pace") {
      stBadge = `<span class="log-badge-waiting">${escapeHtml(formatWaitLogLabels(lg).badge)}</span>`;
    } else {
      stBadge = `<span class="log-badge-running">${escapeHtml(formatRunningLogLabels(lg).badge)}</span>`;
    }
  } else if (lg.status === "cancelled") {
    stBadge = `<span style="color:#b45309;font-weight:700">⏹ ĐÃ DỪNG: ${escapeHtml(lg.error || "Đã dừng theo yêu cầu.")}</span>`;
  } else if (lg.status === "skipped") {
    const skipInfo = formatSkippedLogLabels(lg);
    const waitS = Number(lg.wait_s || 0);
    durHtml = waitS > 0
      ? `<strong>0s</strong> <span style="color:#64748b">(chờ ${escapeHtml(String(lg.wait_s))}s, chưa gửi API)</span>`
      : `<strong>0s</strong> <span style="color:#64748b">(chưa gửi API)</span>`;
    stBadge = `<span style="color:#64748b;font-weight:700">${escapeHtml(skipInfo.badge)}</span>`;
  } else if (lg.error) {
    if (lg.action === "mark_exhausted_rpd") {
      let reasonNote = "";
      if (lg.rate_limit_kind === "bg_processing_429") {
        reasonNote = " (3/3 lỗi 429 xử lý nền)";
      } else if (lg.rate_limit_kind === "zero_quota_regional") {
        reasonNote = " (Quota vùng = 0 / nghi Warned)";
      }
      stBadge = `<span style="color:#b91c1c;font-weight:700">✕ HẾT RPD / KHÓA KEY${reasonNote}: ${escapeHtml(lg.error)}</span>`;
    } else if (lg.action === "invalid_key") {
      stBadge = `<span style="color:#6b21a8;font-weight:700">⛔ KEY BỊ KHÓA / SUSPENDED: ${escapeHtml(lg.error)}</span>`;
    } else if (lg.rate_limit_kind === "regional_rpm" || lg.action === "cooldown_regional_rpm") {
      stBadge = `<span style="color:#0369a1;font-weight:700">⏳ GIỚI HẠN RPM VÙNG (không khóa RPD): ${escapeHtml(lg.error)}</span>`;
    } else if (lg.rate_limit_kind === "payload_qps" || lg.action === "backoff_payload_qps") {
      stBadge = `<span style="color:#b45309;font-weight:700">⏳ GIỚI HẠN QPS TẠM THỜI: ${escapeHtml(lg.error)}</span>`;
    } else if (
      lg.rate_limit_kind === "bg_processing_429" ||
      lg.action === "cooldown_bg_overload" ||
      lg.action === "next_key_bg_overload"
    ) {
      const stTxt = lg.strikes_429 ? ` (tạm hạ nhiệt ${lg.strikes_429}/3)` : "";
      stBadge = `<span style="color:#b45309;font-weight:700">⏳ QUÁ TẢI XỬ LÝ NỀN${stTxt}: ${escapeHtml(lg.error)}</span>`;
    } else if (lg.action === "retry_refusal") {
      stBadge = `<span style="color:#b45309;font-weight:700">🚫 GEMINI WEB TỪ CHỐI (đang tự thử lại): ${escapeHtml(lg.error)}</span>`;
    } else if (lg.action === "refusal" || lg.refusal_detected) {
      stBadge = `<span style="color:#b91c1c;font-weight:700">🚫 GEMINI WEB TỪ CHỐI: ${escapeHtml(lg.error)}</span>`;
    } else if (lg.action === "retry_rate_limit") {
      stBadge = `<span style="color:#b45309;font-weight:700">⏳ GIỚI HẠN TỐC ĐỘ 429/1155 (đang tự thử lại): ${escapeHtml(lg.error)}</span>`;
    } else if (lg.action === "rate_limit") {
      stBadge = `<span style="color:#b91c1c;font-weight:700">⏳ GIỚI HẠN TỐC ĐỘ 429/1155: ${escapeHtml(lg.error)}</span>`;
    } else if (lg.action === "retry_missing_reasoning") {
      stBadge = `<span style="color:#b45309;font-weight:700">🧠⚠️ THIẾU THINKING (đang tự thử lại): ${escapeHtml(lg.error)}</span>`;
    } else if (lg.action === "missing_reasoning" || lg.missing_reasoning) {
      stBadge = `<span style="color:#b91c1c;font-weight:700">🧠✕ THIẾU THINKING (đã từ chối): ${escapeHtml(lg.error)}</span>`;
    } else {
      stBadge = `<span style="color:#b91c1c;font-weight:700">✕ LỖI: ${escapeHtml(lg.error)}</span>`;
    }
  } else if (lg.missing_reasoning) {
    const mrTitle = lg.missing_reasoning_warning || "Proxy trả về 0 ký tự suy luận dù đang bật độ sâu medium/high.";
    stBadge = `<span style="color:#047857;font-weight:700">✓ Thành công</span> <span style="display:inline-block;margin-left:4px;padding:1px 6px;border-radius:4px;background:#fffbeb;border:1px solid #f59e0b;color:#b45309;font-weight:700;font-size:12px" title="${escapeHtml(mrTitle)}">⚠️ Thiếu Thinking (0 ký tự suy luận)</span>`;
  } else {
    stBadge = `<span style="color:#047857;font-weight:700">✓ Thành công</span>`;
  }

  const netTry = Number(lg.net_try || 1);
  const tryDesc =
    netTry > 1
      ? `lần tạo nháp ${lg.attempt}, <span style="color:#b45309;font-weight:600">thử lại API #${netTry}</span>`
      : `lần tạo nháp ${lg.attempt}, gọi API #1`;

  const overrideBadge = lg.model_override
    ? ' <span class="badge log-badge-locked-model" title="Model khóa cứng theo lựa chọn của người duyệt">🔒 chọn tay</span>'
    : "";

  return `
    <strong>[${escapeHtml(lg.started_at)}]</strong>
    Bước: <strong>${escapeHtml(stepVi)}</strong> (${tryDesc})
    · Model: <strong style="color:#1d4ed8">${escapeHtml(lg.model)}</strong>${overrideBadge}${keyBadge}
    · Thời gian: ${durHtml}
    ${tok ? `· ${escapeHtml(tok)}` : ""} — ${stBadge}
  `;
}

export function buildLogBodyHtml(lg) {
  let respContent = "";
  if (lg.in_progress) {
    if (lg.phase === "waiting_rpm" || lg.phase === "waiting_pace") {
      respContent = formatWaitLogLabels(lg).body;
    } else {
      respContent = formatRunningLogLabels(lg).body;
    }
  } else if (lg.status === "skipped") {
    respContent = formatSkippedLogLabels(lg).body;
  } else {
    respContent = lg.response_text || lg.error || "(trống)";
  }

  const downgradeBlock = lg.downgrade_warning
    ? `<div style="margin-bottom:6px;padding:6px 9px;border-radius:5px;background:#fffbeb;border:1px solid #fcd34d;color:#92400e;font-size:12px">⚠️ ${escapeHtml(lg.downgrade_warning)}</div>`
    : "";

  const missingReasoningBlock =
    !lg.in_progress && lg.missing_reasoning
      ? `<div style="margin-bottom:6px;padding:6px 9px;border-radius:5px;background:#fff7ed;border:1px solid #fb923c;color:#9a3412;font-size:12px">🧠⚠️ ${escapeHtml(lg.missing_reasoning_warning || "Proxy trả về 0 ký tự suy luận dù đang bật độ sâu medium/high (nghi Google Web tự tắt pha Thinking).")}</div>`
      : "";

  const reasoningBlock =
    !lg.in_progress && lg.reasoning_text
      ? `<details open style="margin-bottom:8px">
           <summary style="cursor:pointer;font-size:12px;color:#6d28d9;font-weight:600">🧠 Tóm tắt suy luận (${lg.reasoning_text.length} ký tự)</summary>
           <pre class="ref-pre" style="max-height:180px;overflow-y:auto;background:#faf5ff;border:1px solid #ddd6fe;margin-top:4px;font-size:12px;color:#4c1d95">${escapeHtml(lg.reasoning_text)}</pre>
         </details>`
      : "";

  const promptLabel = lg.status === "skipped" ? "Xem Prompt dự định gửi" : "Xem Prompt đã gửi";
  const promptBlock = lg.prompt
    ? `<details style="margin-top:6px">
         <summary style="cursor:pointer;font-size:12px;color:#475569;font-weight:600">📄 ${promptLabel} (${lg.prompt.length} ký tự)</summary>
         <pre class="ref-pre" style="max-height:180px;overflow-y:auto;background:#f1f5f9;border:1px solid #cbd5e1;margin-top:4px;font-size:12px">${escapeHtml(lg.prompt)}</pre>
       </details>`
    : "";

  const sectionTitle = lg.in_progress
    ? "Trạng thái cuộc gọi API:"
    : lg.status === "skipped"
      ? "Lý do bỏ qua (chưa gửi tới Gemini):"
      : "Phản hồi của Gemini:";

  return `
    ${downgradeBlock}
    ${missingReasoningBlock}
    ${reasoningBlock}
    <div style="font-weight:600;margin-bottom:4px">${sectionTitle}</div>
    <pre class="ref-pre log-resp-pre" style="max-height:220px;overflow-y:auto;background:#fff;border:1px solid #e2e8f0">${escapeHtml(respContent)}</pre>
    ${promptBlock}
  `;
}

function ensureLogsModalShell() {
  const body = $("preview-modal-body");
  if (!body) return;
  if ($("logs-items-list")) return;
  body.innerHTML = `
    <div id="logs-toolbar" class="logs-toolbar">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        <label for="logs-file-select" style="font-weight:600;font-size:13px">Xem log của file:</label>
        <select id="logs-file-select" class="logs-file-select"></select>
        <span id="logs-live-indicator" class="logs-live-indicator"></span>
      </div>
      <div id="logs-running-bar" class="logs-running-bar hidden"></div>
    </div>
    <div id="logs-dir-info" class="muted" style="margin-bottom:8px"></div>
    <div id="logs-items-list"></div>
  `;
  const sel = $("logs-file-select");
  if (sel) {
    sel.addEventListener("change", () => {
      if (sel.value) {
        switchLogsViewStem(sel.value);
      }
    });
  }
}

function renderLogsToolbar(data) {
  const hasServerRunningList = Array.isArray(data.running_stems);
  const runningSet = hasServerRunningList
    ? new Set([...data.running_stems, ...store.LOCAL_RERUN_STEMS])
    : new Set([...(data.running_stems || []), ...store.RUNNING_STEMS]);
  const runningSteps = hasServerRunningList
    ? { ...(data.running_steps || {}) }
    : { ...store.RUNNING_STEPS, ...(data.running_steps || {}) };
  if (data.current_step && LOG_VIEW_STEM && runningSet.has(LOG_VIEW_STEM)) {
    runningSteps[LOG_VIEW_STEM] = data.current_step;
  }
  if (hasServerRunningList) {
    store.RUNNING_STEMS = new Set(runningSet);
    store.RUNNING_STEPS = { ...runningSteps };
    if (data.running_endpoints && typeof data.running_endpoints === "object") {
      store.RUNNING_ENDPOINTS = { ...data.running_endpoints };
    }
  }
  if (Array.isArray(data.proxy_endpoints)) {
    store.PROXY_ENDPOINTS = data.proxy_endpoints;
  }
  const hasServerQueuedList = Array.isArray(data.queued_rerun_stems);
  const queuedSet = new Set(
    (hasServerQueuedList
      ? [...data.queued_rerun_stems, ...store.LOCAL_QUEUED_STEMS]
      : [...(data.queued_rerun_stems || []), ...store.QUEUED_STEMS]
    ).filter((s) => !runningSet.has(s))
  );
  const queuedSteps = hasServerQueuedList
    ? { ...(data.queued_rerun_steps || {}) }
    : { ...store.QUEUED_STEPS, ...(data.queued_rerun_steps || {}) };
  const queuedPositions = hasServerQueuedList
    ? { ...(data.queued_rerun_positions || {}) }
    : { ...store.QUEUED_POSITIONS, ...(data.queued_rerun_positions || {}) };

  const sel = $("logs-file-select");
  if (sel) {
    const allStems = [];
    const seen = new Set();
    for (const r of store.FILES || []) {
      const s = r.file.replace(/\.docx$/i, "");
      if (!seen.has(s)) {
        seen.add(s);
        allStems.push(s);
      }
    }
    if (LOG_VIEW_STEM && !seen.has(LOG_VIEW_STEM)) {
      allStems.unshift(LOG_VIEW_STEM);
    }
    const optsSig = allStems
      .map((s) => `${s}:${runningSet.has(s) ? 1 : queuedSet.has(s) ? 2 : 0}:${runningSteps[s] || queuedSteps[s] || ""}:${queuedPositions[s] || 0}`)
      .join("|");
    if (sel.dataset.sig !== optsSig) {
      sel.dataset.sig = optsSig;
      sel.innerHTML = allStems
        .map((s) => {
          const isRun = runningSet.has(s);
          const isQ = !isRun && queuedSet.has(s);
          const stp = STEP_NAMES_VI[isQ ? queuedSteps[s] : runningSteps[s]] || (isQ ? queuedSteps[s] : runningSteps[s]) || "";
          const prefix = isRun || isQ ? "⏳ " : "";
          const qPos = queuedPositions[s];
          const suffix = isRun && stp
            ? ` (đang chạy: ${stp})`
            : isQ
              ? ` (chờ lượt${qPos ? ` #${qPos}` : ""}${stp ? `: ${stp}` : ""})`
              : "";
          return `<option value="${escapeHtml(s)}">${prefix}${escapeHtml(s)}.docx${escapeHtml(suffix)}</option>`;
        })
        .join("");
    }
    if (LOG_VIEW_STEM && sel.value !== LOG_VIEW_STEM) {
      sel.value = LOG_VIEW_STEM;
    }
  }

  const hasInProgressCall = (data.logs || []).some((lg) => lg.in_progress);
  const isThisRunning = hasServerRunningList
    ? Boolean(LOG_VIEW_STEM && runningSet.has(LOG_VIEW_STEM))
    : Boolean((LOG_VIEW_STEM && runningSet.has(LOG_VIEW_STEM)) || data.current_step || hasInProgressCall);
  const isThisQueued = Boolean(!isThisRunning && LOG_VIEW_STEM && queuedSet.has(LOG_VIEW_STEM));
  const ind = $("logs-live-indicator");
  if (ind) {
    const curStep = (LOG_VIEW_STEM && runningSteps[LOG_VIEW_STEM]) || (isThisRunning ? data.current_step : "") || "";
    const stepVi = STEP_NAMES_VI[curStep] || curStep || "";
    if (isThisRunning) {
      ind.className = "logs-live-indicator is-live";
      ind.innerHTML = `<span class="live-dot"></span> Đang chạy trực tiếp${stepVi ? ` · Bước: <strong>${escapeHtml(stepVi)}</strong>` : ""}`;
    } else if (isThisQueued) {
      const qStep = (LOG_VIEW_STEM && queuedSteps[LOG_VIEW_STEM]) || "";
      const qStepVi = STEP_NAMES_VI[qStep] || qStep || "";
      const qPos = (LOG_VIEW_STEM && queuedPositions[LOG_VIEW_STEM]) || 0;
      ind.className = "logs-live-indicator is-queued";
      ind.innerHTML = `⏳ Đang chờ lượt${qPos ? ` (#${qPos})` : ""}${qStepVi ? ` · Bước: <strong>${escapeHtml(qStepVi)}</strong>` : ""}`;
    } else {
      ind.className = "logs-live-indicator";
      ind.innerHTML = `🟢 Tự động cập nhật thời gian thực (${escapeHtml(data.status_vi || "đã dừng")})`;
    }
  }

  const runBar = $("logs-running-bar");
  if (runBar) {
    const runList = Array.from(runningSet);
    const qList = Array.from(queuedSet).sort(
      (a, b) => Number(queuedPositions[a] || 999) - Number(queuedPositions[b] || 999)
    );
    if (runList.length > 0 || qList.length > 0) {
      runBar.classList.remove("hidden");
      const runningEndpoints = (data.running_endpoints && typeof data.running_endpoints === "object")
        ? data.running_endpoints
        : (store.RUNNING_ENDPOINTS || {});
      const runHtml = runList.length
        ? `<span style="font-weight:600;font-size:12px;color:#1e40af">⚡ Các luồng đang chạy song song (${runList.length}):</span>` +
        runList
          .map((s) => {
            const stp = STEP_NAMES_VI[runningSteps[s]] || runningSteps[s] || "Đang xử lý";
            const epTag = runningEndpoints[s] || "";
            const meta = epTag ? `${stp} · ${epTag}` : stp;
            const activeCls = s === LOG_VIEW_STEM ? " active" : "";
            return `<button type="button" class="log-run-pill${activeCls}" data-log-stem="${escapeHtml(s)}">⏳ ${escapeHtml(s)}.docx <small>(${escapeHtml(meta)})</small></button>`;
          })
          .join("")
        : "";
      const proxyEps = Array.isArray(data.proxy_endpoints) ? data.proxy_endpoints : (store.PROXY_ENDPOINTS || []);
      const epBarHtml = proxyEps.length > 0
        ? `<div class="log-proxy-endpoints-row">` +
          proxyEps
            .map((ep) => {
              const tag = ep.short_label || ep.label || ep.base_url;
              if (ep.disabled) {
                const kVi = ep.disabled_kind === "missing_reasoning"
                  ? "Thiếu Thinking"
                  : ep.disabled_kind === "downgrade"
                    ? "Hạ cấp model"
                    : ep.disabled_kind === "session_expired"
                      ? "Hết cookie"
                      : "Cách ly";
                return `<span class="log-ep-badge is-disabled" title="${escapeHtml(ep.disabled_reason || kVi)}">⛔ ${escapeHtml(tag)}: ${escapeHtml(kVi)}</span>`;
              }
              if (ep.active_stem) {
                return `<span class="log-ep-badge is-busy" title="${escapeHtml(ep.base_url || "")}">⚡ ${escapeHtml(tag)} → <strong>${escapeHtml(ep.active_stem)}.docx</strong></span>`;
              }
              const cdRem = Number(ep.cooldown_remaining_s || 0);
              if (cdRem > 0) {
                const sec = Math.ceil(cdRem);
                return `<span class="log-ep-badge is-disabled" title="${escapeHtml(ep.base_url || "")} — Đang hạ nhiệt 429/1155">⏳ ${escapeHtml(tag)} (hạ nhiệt ${sec}s)</span>`;
              }
              return `<span class="log-ep-badge is-idle" title="${escapeHtml(ep.base_url || "")}">✓ ${escapeHtml(tag)} (rảnh)</span>`;
            })
            .join("") +
          `</div>`
        : "";
      const qHtml = qList.length
        ? `<span style="font-weight:600;font-size:12px;color:#0369a1;margin-left:4px">🕒 Hàng chờ (${qList.length}):</span>` +
        qList
          .map((s) => {
            const stp = STEP_NAMES_VI[queuedSteps[s]] || queuedSteps[s] || "Đang chờ";
            const qPos = queuedPositions[s];
            const activeCls = s === LOG_VIEW_STEM ? " active" : "";
            return `<button type="button" class="log-run-pill log-queue-pill${activeCls}" data-log-stem="${escapeHtml(s)}">🕒 ${qPos ? `#${qPos} ` : ""}${escapeHtml(s)}.docx <small>(${escapeHtml(stp)})</small></button>`;
          })
          .join("")
        : "";
      runBar.innerHTML = runHtml + qHtml + epBarHtml;
      runBar.querySelectorAll("button[data-log-stem]").forEach((btn) => {
        btn.addEventListener("click", () => switchLogsViewStem(btn.dataset.logStem));
      });
    } else {
      runBar.classList.add("hidden");
      runBar.innerHTML = "";
    }
  }
}

function renderLogsItems(data) {
  const dirInfo = $("logs-dir-info");
  if (dirInfo) {
    dirInfo.innerHTML = `Thư mục log trên ổ đĩa: <code>${escapeHtml(data.log_dir || "")}</code>`;
  }

  const container = $("logs-items-list");
  if (!container) return;

  const hasServerRunningList = Array.isArray(data.running_stems);
  const runningSet = hasServerRunningList
    ? new Set([...data.running_stems, ...store.LOCAL_RERUN_STEMS])
    : new Set([...(data.running_stems || []), ...store.RUNNING_STEMS]);
  const isThisRunning = hasServerRunningList
    ? Boolean(LOG_VIEW_STEM && runningSet.has(LOG_VIEW_STEM))
    : true;
  const logs = (data.logs || []).map((lg) => {
    if (lg && lg.in_progress && !isThisRunning) {
      return {
        ...lg,
        in_progress: false,
        status: lg.status === "running" || lg.status === "waiting" ? "error" : (lg.status || "error"),
        error: lg.error || "Quá thời gian chờ hoặc tiến trình cũ đã kết thúc",
      };
    }
    return lg;
  });
  if (container.dataset.viewStem !== LOG_VIEW_STEM) {
    container.dataset.viewStem = LOG_VIEW_STEM || "";
    container.innerHTML = "";
  }

  const hasServerQueuedList = Array.isArray(data.queued_rerun_stems);
  const queuedSet = new Set(
    (hasServerQueuedList
      ? [...data.queued_rerun_stems, ...store.LOCAL_QUEUED_STEMS]
      : [...(data.queued_rerun_stems || []), ...store.QUEUED_STEMS]
    ).filter((s) => !runningSet.has(s))
  );
  const queuedSteps = hasServerQueuedList
    ? { ...(data.queued_rerun_steps || {}) }
    : { ...store.QUEUED_STEPS, ...(data.queued_rerun_steps || {}) };
  const queuedPositions = hasServerQueuedList
    ? { ...(data.queued_rerun_positions || {}) }
    : { ...store.QUEUED_POSITIONS, ...(data.queued_rerun_positions || {}) };
  const isThisQueued = Boolean(LOG_VIEW_STEM && queuedSet.has(LOG_VIEW_STEM));

  if (!logs.length) {
    if (isThisQueued) {
      const qStep = queuedSteps[LOG_VIEW_STEM] || "";
      const qStepVi = STEP_NAMES_VI[qStep] || qStep || "Chạy AI";
      const qPos = queuedPositions[LOG_VIEW_STEM] || 1;
      const maxW = Number(data.allowed_workers || store.ALLOWED_WORKERS || 3);
      container.innerHTML = `<div id="logs-queue-banner" class="logs-queue-banner">⏳ File <strong>${escapeHtml(LOG_VIEW_STEM)}.docx</strong> đang chờ lượt (vị trí <strong>#${qPos}</strong> · Bước: <strong>${escapeHtml(qStepVi)}</strong>) do hiện đã chạy đủ ${runningSet.size}/${maxW} luồng AI cho phép. File sẽ tự động chạy ngay khi 1 luồng đang chạy hoàn thành.</div>`;
    } else {
      container.innerHTML = `<div class="muted" id="logs-empty-msg">Chưa có lượt gọi Gemini nào cho file <strong>${escapeHtml(LOG_VIEW_STEM || "")}.docx</strong>. Khi AI bắt đầu gọi API, log sẽ hiện ngay tại đây theo thời gian thực.</div>`;
    }
    return;
  }

  const emptyMsg = $("logs-empty-msg");
  if (emptyMsg) emptyMsg.remove();
  const existingQBanner = $("logs-queue-banner");
  if (existingQBanner) existingQBanner.remove();
  if (isThisQueued) {
    const qStep = queuedSteps[LOG_VIEW_STEM] || "";
    const qStepVi = STEP_NAMES_VI[qStep] || qStep || "Chạy AI";
    const qPos = queuedPositions[LOG_VIEW_STEM] || 1;
    const maxW = Number(data.allowed_workers || store.ALLOWED_WORKERS || 3);
    const qb = document.createElement("div");
    qb.id = "logs-queue-banner";
    qb.className = "logs-queue-banner";
    qb.innerHTML = `⏳ Yêu cầu mới (Bước: <strong>${escapeHtml(qStepVi)}</strong>) đang chờ lượt ở vị trí <strong>#${qPos}</strong> do đã chạy đủ ${runningSet.size}/${maxW} luồng AI cho phép. Sẽ tự chạy ngay khi 1 luồng hoàn thành.`;
    container.prepend(qb);
  }

  const existingMap = new Map();
  container.querySelectorAll("details[data-log-fn]").forEach((el) => {
    existingMap.set(el.dataset.logFn, el);
  });

  const seenFns = new Set();
  logs.forEach((lg, idx) => {
    const fn = lg.filename || `idx_${idx}`;
    seenFns.add(fn);
    const sig = [
      lg.in_progress ? "1" : "0",
      lg.phase || "",
      lg.background ? "1" : "0",
      lg.stream ? "1" : "0",
      lg.stream_phase || "",
      lg.stream_text_chars || 0,
      lg.stream_thought_chars || 0,
      lg.stream_reconnects || 0,
      lg.wait_s || 0,
      lg.net_try || 1,
      lg.action || "",
      lg.missing_reasoning ? "1" : "0",
      lg.key_label || "",
      lg.error || "",
      (lg.reasoning_text || "").length,
      (lg.response_text || "").length,
      (lg.usage || {}).total_tokens || 0,
      lg.in_progress ? "" : lg.duration_s,
    ].join("|");

    let det = existingMap.get(fn);
    if (!det) {
      det = document.createElement("details");
      det.dataset.logFn = fn;
      det.dataset.sig = sig;
      det.className = "log-item-details" + (lg.in_progress ? " log-item-running" : "");
      if (lg.in_progress) {
        det.open = true;
      }
      det.innerHTML = `
        <summary style="cursor:pointer;font-size:13px">${buildLogSummaryHtml(lg)}</summary>
        <div class="log-detail-body" style="margin-top:8px">${buildLogBodyHtml(lg)}</div>
      `;
      const refNode = container.children[idx] || null;
      container.insertBefore(det, refNode);
    } else {
      if (det.dataset.sig !== sig) {
        det.dataset.sig = sig;
        det.className = "log-item-details" + (lg.in_progress ? " log-item-running" : "");
        const sumEl = det.querySelector("summary");
        const bodyEl = det.querySelector(".log-detail-body");
        if (sumEl) sumEl.innerHTML = buildLogSummaryHtml(lg);
        if (bodyEl) bodyEl.innerHTML = buildLogBodyHtml(lg);
      }
      const curAtIdx = container.children[idx];
      if (curAtIdx !== det) {
        container.insertBefore(det, curAtIdx || null);
      }
    }
  });

  existingMap.forEach((el, fn) => {
    if (!seenFns.has(fn)) {
      el.remove();
    }
  });
}

async function fetchAndRenderLiveLogs() {
  if (!LOG_VIEW_STEM || LOGS_IN_FLIGHT) return;
  const modal = $("preview-modal");
  if (!modal || modal.classList.contains("hidden")) {
    stopLogsPolling();
    return;
  }
  LOGS_IN_FLIGHT = true;
  try {
    const data = await api(`/api/file/${encodeURIComponent(LOG_VIEW_STEM)}/logs`);
    if (data && data.rpd_status) {
      renderRpdStatus(data.rpd_status);
    }
    if ($("preview-modal-title")) {
      $("preview-modal-title").textContent = `Nhật ký gọi Gemini thời gian thực (Logs) — ${LOG_VIEW_STEM}.docx`;
    }
    ensureLogsModalShell();
    renderLogsToolbar(data);
    renderLogsItems(data);
  } catch (err) {
    // Không đóng modal khi mạng chập chờn
    console.warn("Lỗi tải log AI:", err);
  } finally {
    LOGS_IN_FLIGHT = false;
  }
}

export async function switchLogsViewStem(stem) {
  if (!stem) return;
  LOG_VIEW_STEM = stem;
  LOGS_IN_FLIGHT = false;
  await fetchAndRenderLiveLogs();
}

export async function openLogsModal(targetStem = null) {
  stopLogsPolling();
  setPreviewModalWide(false);
  const fallbackStem = store.FILES && store.FILES.length ? store.FILES[0].file.replace(/\.docx$/i, "") : null;
  LOG_VIEW_STEM = (typeof targetStem === "string" && targetStem) || store.CURRENT_STEM || fallbackStem;
  if (!LOG_VIEW_STEM) {
    showToast("Chưa có file nào để xem log.", true);
    return;
  }

  const body = $("preview-modal-body");
  if (body) body.innerHTML = "";
  ensureLogsModalShell();
  $("preview-modal").classList.remove("hidden");

  await fetchAndRenderLiveLogs();

  // Poll dữ liệu log mới mỗi 600ms khi hộp thoại đang mở
  LOGS_POLL_TIMER = setInterval(fetchAndRenderLiveLogs, 600);

  // Bộ đếm thời gian thực mỗi 200ms cho các cuộc gọi API đang diễn ra (in_progress)
  LOGS_TICK_TIMER = setInterval(() => {
    const modal = $("preview-modal");
    if (!modal || modal.classList.contains("hidden")) {
      stopLogsPolling();
      return;
    }
    const nowSec = Date.now() / 1000;
    document.querySelectorAll(".live-elapsed[data-started]").forEach((el) => {
      const started = Number(el.dataset.started || 0);
      if (started > 0) {
        const elapsed = Math.max(0, nowSec - started).toFixed(1);
        el.textContent = `${elapsed}s`;
      }
    });
  }, 200);
}

export async function initUpdateChecker() {
  const btn = $("btn-self-update");
  const banner = $("update-notification-banner");
  const bannerMsg = $("update-banner-msg");
  const btnBannerUpdate = $("btn-banner-update");
  const btnBannerDismiss = $("btn-banner-dismiss");

  const formatUpdateSummary = (info) => {
    const parts = [`Bản mới: ${info.latest_commit}`];
    if (info.current_commit) parts.push(`hiện tại: ${info.current_commit}`);
    if (info.ahead_by && Number(info.ahead_by) > 1) parts.push(`+${info.ahead_by} commit`);
    let text = `(${parts.join(", ")})`;
    if (info.latest_message) text += ` — "${info.latest_message}"`;
    return text;
  };

  const waitForServerAndReload = async () => {
    const deadline = Date.now() + 18000;
    await new Promise((r) => setTimeout(r, 700));
    while (Date.now() < deadline) {
      try {
        const resp = await fetch("/api/check-update", { cache: "no-store" });
        if (resp.ok) {
          window.location.reload();
          return;
        }
      } catch (_) {
        // Máy chủ đang khởi động lại, chờ tiếp
      }
      await new Promise((r) => setTimeout(r, 400));
    }
    window.location.reload();
  };

  const doUpdate = async () => {
    showToast("Đang tải bản cập nhật mới nhất từ GitHub...");
    if (btn) btn.disabled = true;
    if (btnBannerUpdate) btnBannerUpdate.disabled = true;
    try {
      const res = await api("/api/self-update", { method: "POST", body: "{}" });
      if (!res.ok) {
        throw new Error(res.output || "Cập nhật thất bại.");
      }
      if (banner) banner.classList.add("hidden");
      if (btn) {
        btn.classList.remove("btn-update-available");
        btn.textContent = "🔄 Cập nhật";
      }
      if (res.restarting) {
        showToast("Đã tải bản mới! Đang khởi động lại máy chủ để nạp code Python mới...");
        await waitForServerAndReload();
        return;
      }
      if (res.restart_required) {
        showToast("Đã tải xong! Hãy tắt (tat_server.bat) và mở lại khoi_dong.bat để áp dụng code Python mới.");
        setTimeout(() => window.location.reload(), 1800);
        return;
      }
      showToast(res.output ? res.output.split("\n")[0] : "Đã cập nhật xong! Đang tải lại giao diện...");
      setTimeout(() => window.location.reload(), 900);
    } catch (err) {
      showToast(err.message, true);
      if (btn) btn.disabled = false;
      if (btnBannerUpdate) btnBannerUpdate.disabled = false;
    }
  };

  if (btn) {
    btn.addEventListener("click", async () => {
      if (btn.classList.contains("btn-update-available")) {
        await doUpdate();
        return;
      }
      showToast("Đang kiểm tra phiên bản trên GitHub...");
      try {
        const info = await api("/api/check-update?live=1");
        if (info.has_update) {
          btn.classList.add("btn-update-available");
          btn.textContent = "🔔 Có update mới!";
          if (banner && bannerMsg) {
            bannerMsg.textContent = formatUpdateSummary(info);
            banner.classList.remove("hidden");
          }
          await doUpdate();
        } else if (info.status === "offline") {
          showToast("Không thể kết nối đến GitHub để kiểm tra phiên bản.", true);
        } else {
          showToast(`✓ Bạn đang ở phiên bản mới nhất (${info.current_commit || "mới nhất"})!`);
        }
      } catch (e) {
        await doUpdate();
      }
    });
  }

  if (btnBannerUpdate) btnBannerUpdate.addEventListener("click", doUpdate);
  if (btnBannerDismiss) {
    btnBannerDismiss.addEventListener("click", () => {
      if (banner) banner.classList.add("hidden");
    });
  }

  try {
    const info = await api("/api/check-update");
    if (info.has_update) {
      if (btn) {
        btn.classList.add("btn-update-available");
        btn.textContent = "🔔 Có update mới!";
        btn.title = info.latest_message
          ? `Có bản cập nhật mới (${info.latest_commit}): ${info.latest_message}`
          : (info.message || "Có bản cập nhật mới trên GitHub (bấm để tải)");
      }
      if (banner && bannerMsg) {
        bannerMsg.textContent = formatUpdateSummary(info);
        banner.classList.remove("hidden");
      }
    } else if (info.status === "up_to_date") {
      if (btn) {
        btn.title = `Đã là phiên bản mới nhất (${info.current_commit})`;
      }
    }
  } catch (err) {
    // Bỏ qua nếu offline
  }
}

export async function openVersionsModal(focusVersion = null) {
  stopLogsPolling();
  setPreviewModalWide(false);
  if (!store.CURRENT_STEM) {
    showToast("Hãy chọn một file để xem lịch sử phiên bản.", true);
    return;
  }
  const stem = store.CURRENT_STEM;
  let versions = store.CURRENT_VERSIONS || [];
  try {
    const fresh = await api(`/api/file/${encodeURIComponent(stem)}/versions`);
    if (fresh && Array.isArray(fresh.versions)) {
      versions = fresh.versions;
      store.CURRENT_VERSIONS = versions;
    }
  } catch (_) {
    // Dùng cache hiện tại nếu lỗi mạng tạm thời
  }

  if ($("preview-modal-title")) {
    $("preview-modal-title").textContent = `Lịch sử phiên bản & So sánh — ${stem}.docx`;
  }
  const body = $("preview-modal-body");
  if (!body) return;

  if (!versions.length) {
    body.innerHTML = `<div class="muted" style="padding:16px">Chưa có phiên bản nào được lưu cho file <strong>${escapeHtml(stem)}.docx</strong>. Hãy bấm <strong>💾 Lưu version</strong> hoặc chạy AI để tạo mốc đầu tiên.</div>`;
    $("preview-modal").classList.remove("hidden");
    return;
  }

  const prevTarget = computePrevRollbackTarget();
  let selectedVer =
    focusVersion && versions.some((x) => Number(x.version) === Number(focusVersion))
      ? Number(focusVersion)
      : prevTarget
        ? Number(prevTarget.version)
        : Number(versions[0].version);

  const renderModalContent = () => {
    const v = versions.find((x) => Number(x.version) === selectedVer) || versions[0];
    const vNum = Number(v.version || 0);
    const vTag = `v${String(vNum).padStart(3, "0")}`;
    const curVer = Number((store.CURRENT_STATE || {}).current_version || 0);
    const dirty = hasUnsavedVersionChanges();
    const isExactCurrent = !dirty && curVer > 0 && vNum === curVer;
    const isRunning = isStemBusy(stem);

    const curStyle = ($("sel-style") ? $("sel-style").value : "").trim();
    const curExt = $("txt-extract") ? $("txt-extract").value : "";
    const curAbs = $("txt-abstract") ? $("txt-abstract").value : "";

    const vStyle = ((v.label || {}).value || "").trim();
    const vExt = (v.extract || {}).text || "";
    const vAbs = (v.abstract || {}).text || "";
    const vExtW = (v.extract || {}).words ?? 0;
    const vAbsW = (v.abstract || {}).words ?? 0;
    const chk = v.checks_summary || {};
    const chkLabel = chk.ok === true ? "✓ Đạt chuẩn" : chk.ok === false ? `✕ ${chk.n_errors || 0} lỗi` : "—";
    const srcLabel = VERSION_SOURCE_VI[v.source] || v.source || "Nháp";
    const extraApproveBadge =
      v.approved && v.source !== "approve"
        ? ' <span class="badge ver-badge-src ver-badge-src-approve">✅ Đã duyệt</span>'
        : "";
    const modelTxt = v.model_used || (v.abstract || {}).model_used || (v.extract || {}).model_used || "";

    const pillsHtml = versions
      .map((item) => {
        const iv = Number(item.version || 0);
        const tag = `v${String(iv).padStart(3, "0")}`;
        const activeCls = iv === vNum ? " active" : "";
        const isCur = !dirty && curVer > 0 && iv === curVer;
        const srcShort = VERSION_SOURCE_VI[item.source] || item.source || "";
        const appMark = item.approved && item.source !== "approve" ? " · ✅ Đã duyệt" : "";
        return `<button type="button" class="ver-modal-pill${activeCls}" data-modal-ver="${iv}">
          <strong>${escapeHtml(tag)}</strong>${isCur ? " (đang dùng)" : ""} · <small>${escapeHtml(srcShort)}${appMark} · ${escapeHtml(formatVersionTime(item.saved_at))}</small>
        </button>`;
      })
      .join("");

    const styleSame = vStyle === curStyle;
    const extSame = vExt.trim() === curExt.trim();
    const absSame = vAbs.trim() === curAbs.trim();

    const buildDiffSection = (title, same, oldMeta, oldText, curMeta, curText) => {
      const badge = same
        ? `<span class="badge" style="background:#d1fae5;color:#065f46">Giống bản hiện tại</span>`
        : `<span class="badge" style="background:#fef3c7;color:#92400e">Khác bản hiện tại</span>`;
      if (same) {
        return `
          <div class="ver-diff-section">
            <div class="ver-diff-head"><span>${escapeHtml(title)}</span>${badge}</div>
            <div class="ver-diff-col-label">${escapeHtml(oldMeta)}</div>
            <pre class="ref-pre" style="max-height:170px;overflow-y:auto;margin:0">${escapeHtml(oldText || "(trống)")}</pre>
          </div>
        `;
      }
      return `
        <div class="ver-diff-section">
          <div class="ver-diff-head"><span>${escapeHtml(title)}</span>${badge}</div>
          <div class="ver-diff-grid">
            <div>
              <div class="ver-diff-col-label">${escapeHtml(oldMeta)}</div>
              <pre class="ref-pre" style="max-height:200px;overflow-y:auto;margin:0;background:#fffbeb;border:1px solid #fde68a">${escapeHtml(oldText || "(trống)")}</pre>
            </div>
            <div>
              <div class="ver-diff-col-label">${escapeHtml(curMeta)}</div>
              <pre class="ref-pre" style="max-height:200px;overflow-y:auto;margin:0;background:#f8fafc;border:1px solid #cbd5e1">${escapeHtml(curText || "(trống)")}</pre>
            </div>
          </div>
        </div>
      `;
    };

    const judgeHtml =
      v.judge && v.judge.average !== undefined
        ? `<div class="ver-diff-section">
             <div class="ver-diff-head"><span>Điểm G-Eval của ${escapeHtml(vTag)}</span><span><strong>${v.judge.average} / 5.0</strong></span></div>
             <div class="muted">${escapeHtml(v.judge.summary || "")}</div>
           </div>`
        : "";

    body.innerHTML = `
      <div class="ver-modal-pills">${pillsHtml}</div>
      <div class="ver-modal-toolbar">
        <div>
          <strong>${escapeHtml(vTag)}</strong>
          ${isExactCurrent ? '<span class="badge ver-badge-cur">Đang dùng</span>' : ""}
          · <span class="badge ver-badge-src">${escapeHtml(srcLabel)}</span>${extraApproveBadge}
          · <span>${escapeHtml(formatVersionTime(v.saved_at))}</span>
          · <span>${escapeHtml(chkLabel)}</span>
          ${modelTxt ? `· <span>🤖 ${escapeHtml(modelTxt)}</span>` : ""}
          ${v.note ? `<div class="muted small-mt">Ghi chú: ${escapeHtml(v.note)}</div>` : ""}
        </div>
        <button type="button" id="btn-modal-restore-ver" class="btn btn-primary btn-sm" ${isRunning || isExactCurrent ? "disabled" : ""}>
          ${isExactCurrent ? "Đang ở bản này" : `↩ Rollback về ${escapeHtml(vTag)}`}
        </button>
      </div>
      <div class="ver-diff-section">
        <div class="ver-diff-head">
          <span>1. Phong cách chức năng</span>
          ${styleSame ? '<span class="badge" style="background:#d1fae5;color:#065f46">Giống hiện tại</span>' : '<span class="badge" style="background:#fef3c7;color:#92400e">Khác hiện tại</span>'}
        </div>
        <div>
          <strong>${escapeHtml(vTag)}:</strong> ${escapeHtml(vStyle || "(chưa gán nhãn)")}
          ${styleSame ? "" : ` &nbsp;|&nbsp; <strong>Hiện tại:</strong> ${escapeHtml(curStyle || "(chưa gán nhãn)")}`}
        </div>
      </div>
      ${buildDiffSection("2. Bản trích chọn", extSame, `${vTag} (${vExtW} từ)`, vExt, "Hiện tại trên màn hình", curExt)}
      ${buildDiffSection("3. Bản biên soạn", absSame, `${vTag} (${vAbsW} từ)`, vAbs, "Hiện tại trên màn hình", curAbs)}
      ${judgeHtml}
    `;

    body.querySelectorAll("button[data-modal-ver]").forEach((btn) => {
      btn.addEventListener("click", () => {
        selectedVer = Number(btn.dataset.modalVer);
        renderModalContent();
      });
    });
    const btnRestore = $("btn-modal-restore-ver");
    if (btnRestore) {
      btnRestore.addEventListener("click", async () => {
        btnRestore.disabled = true;
        const ok = await restoreVersion(vNum);
        if (ok) {
          closePreviewModal();
        } else {
          btnRestore.disabled = false;
        }
      });
    }
  };

  renderModalContent();
  $("preview-modal").classList.remove("hidden");
}

registerPreviewVersionHandler((ver) => openVersionsModal(ver));

function rpdStatusIcon(st) {
  if (st === "available") return "🟢";
  if (st === "cooldown" || st === "cooldown_regional_rpm" || st === "cooldown_bg_overload") return "⏳";
  if (st === "warning_429") return "🟡";
  if (st === "invalid_key") return "⛔";
  if (st === "manual_locked") return "🔒";
  return "🔴";
}

function buildRpdProbeBannerHtml(banner) {
  if (!banner) return "";
  const cls = banner.tone === "ok" ? "is-ok" : banner.tone === "err" ? "is-err" : "is-warn";
  const errDetail = banner.error
    ? `<div style="margin-top:4px;font-family:Consolas,monospace;font-size:11.5px;white-space:pre-wrap">${escapeHtml(banner.error)}</div>`
    : "";
  return `<div class="rpd-probe-banner ${cls}">
    <strong>${escapeHtml(banner.title || "Kết quả kiểm tra")}</strong>: ${escapeHtml(banner.message || "")}${errDetail}
  </div>`;
}

export async function openRpdModal(initialModel = "ALL") {
  stopLogsPolling();
  setPreviewModalWide(true);
  if ($("preview-modal-title")) {
    $("preview-modal-title").textContent = "Trạng thái RPD từng Model & từng API Key (Đối chiếu Google AI Studio)";
  }
  const body = $("preview-modal-body");
  if (!body) return;
  body.innerHTML = `<div class="muted" style="padding:18px">Đang tải dữ liệu trạng thái RPD từng key...</div>`;
  $("preview-modal").classList.remove("hidden");

  let selectedModel = initialModel || "ALL";
  let filterMode = "all";
  let searchQuery = "";
  let rpdData = null;
  let probeBanner = null;
  let busyOp = false;

  const matchesFilter = (cell) => {
    if (!cell) return false;
    if (filterMode === "exhausted") return Boolean(cell.exhausted);
    if (filterMode === "manual_locked") return cell.status === "manual_locked" || Boolean(cell.manual_locked);
    if (filterMode === "warn") {
      return (
        cell.status === "warning_429" ||
        cell.status === "cooldown" ||
        cell.status === "cooldown_regional_rpm" ||
        cell.status === "cooldown_bg_overload"
      );
    }
    if (filterMode === "available") return !cell.exhausted;
    if (filterMode === "used") return Number(cell.used || 0) > 0;
    return true;
  };

  const renderContent = () => {
    if (!rpdData) return;
    const prevBodyScroll = body.scrollTop || 0;
    const prevTableWrap = body.querySelector(".rpd-table-wrap");
    const prevTableScroll = prevTableWrap ? (prevTableWrap.scrollTop || 0) : 0;
    const models = rpdData.models || [];
    const keys = rpdData.keys || [];
    if (selectedModel !== "ALL" && !models.some((m) => m.model === selectedModel)) {
      selectedModel = "ALL";
    }

    const qLow = searchQuery.trim().toLowerCase();
    const filteredKeys = keys.filter((kRow) => {
      if (qLow) {
        const hay = `${kRow.index} ${kRow.key_tail} ${kRow.key_label}`.toLowerCase();
        if (!hay.includes(qLow)) return false;
      }
      if (selectedModel === "ALL") {
        if (filterMode === "all") return true;
        return models.some((m) => matchesFilter(kRow.models[m.model]));
      }
      return matchesFilter(kRow.models[selectedModel]);
    });

    const totalExhAll = keys.reduce(
      (acc, kRow) => acc + models.filter((m) => (kRow.models[m.model] || {}).exhausted).length,
      0
    );
    const disabledKeys = Array.isArray(rpdData.disabled_keys) ? rpdData.disabled_keys : [];
    const manualLockedKeys = Array.isArray(rpdData.manual_locked_keys) ? rpdData.manual_locked_keys : [];
    const manualLockedPairs = Array.isArray(rpdData.manual_locked_pairs) ? rpdData.manual_locked_pairs : [];
    const zeroQuotaKeys = Array.isArray(rpdData.zero_quota_keys) ? rpdData.zero_quota_keys : [];
    const selModelInfo = models.find((m) => m.model === selectedModel) || null;
    const probeTargets =
      selectedModel === "ALL"
        ? []
        : keys.filter((kRow) => {
          const c = kRow.models[selectedModel] || {};
          return c.exhausted && c.status !== "invalid_key" && c.status !== "manual_locked" && !c.manual_locked;
        });
    const unlockableCount =
      selectedModel === "ALL"
        ? keys.reduce(
          (acc, kRow) =>
            acc +
            models.filter((m) => {
              const c = kRow.models[m.model] || {};
              return c.exhausted && c.status !== "invalid_key" && c.status !== "manual_locked" && !c.manual_locked;
            }).length,
          0
        )
        : probeTargets.length;

    const formatOutageRem = (sec) => {
      const s = Math.max(1, Math.round(Number(sec || 0)));
      const m = Math.floor(s / 60);
      const r = s % 60;
      if (m > 0) return r > 0 ? `${m}p${r}s` : `${m}p`;
      return `${r}s`;
    };

    const tabsHtml = [
      `<button type="button" class="rpd-tab-btn${selectedModel === "ALL" ? " active" : ""}" data-rpd-tab="ALL">
        <strong>📋 Tất cả model (Ma trận)</strong>
        <small>${keys.length} key · ${totalExhAll} cặp đang khóa</small>
      </button>`,
      ...models.map((m) => {
        const activeCls = selectedModel === m.model ? " active" : "";
        const qpsTabTxt = m.qps_429_used > 0 ? ` (+${m.qps_429_used} QPS)` : "";
        const regTabTxt = m.regional_rpm_429_used > 0 ? ` (+${m.regional_rpm_429_used} RPM vùng)` : "";
        const bgTabTxt = m.bg_429_used > 0 ? ` (+${m.bg_429_used} 429 nền)` : "";
        const outagePill =
          m.in_outage && Number(m.outage_remaining_s || 0) > 0
            ? ` <span class="rpd-outage-pill">⚡ Nghỉ 503: ${escapeHtml(formatOutageRem(m.outage_remaining_s))}</span>`
            : "";
        return `<button type="button" class="rpd-tab-btn${activeCls}" data-rpd-tab="${escapeHtml(m.model)}">
          <strong>${escapeHtml(m.model)}${outagePill}</strong>
          <small>Còn ${m.available_keys}/${keys.length} key · OK:${m.ok_used} · RPD:${m.used}/${m.limit}${escapeHtml(qpsTabTxt)}${escapeHtml(regTabTxt)}${escapeHtml(bgTabTxt)}</small>
        </button>`;
      }),
    ].join("");

    let tableHtml = "";
    if (!keys.length) {
      tableHtml = `<div class="muted" style="padding:14px">Chưa cấu hình API key nào trong <code>api_keys.txt</code> hoặc biến môi trường.</div>`;
    } else if (!filteredKeys.length) {
      tableHtml = `<div class="muted" style="padding:14px">Không có key nào khớp bộ lọc hiện tại.</div>`;
    } else if (selectedModel === "ALL") {
      const headCols = models
        .map(
          (m) =>
            `<th>${escapeHtml(m.model)}<br><small style="font-weight:500;color:#64748b">${m.rpd_per_key}/key · còn ${m.available_keys}/${keys.length}</small></th>`
        )
        .join("");
      const rowsHtml = filteredKeys
        .map((kRow) => {
          const cells = models
            .map((m) => {
              const c = kRow.models[m.model] || {};
              const icon = rpdStatusIcon(c.status);
              const trTxt = c.transient_used > 0 ? ` (+${c.transient_used} lỗi)` : "";
              const qpsTxt = c.qps_429_count > 0 ? ` · +${c.qps_429_count} QPS` : "";
              const regTxt = c.regional_rpm_429_count > 0 ? ` · +${c.regional_rpm_429_count} RPM vùng` : "";
              const bgTxt = c.bg_429_count > 0 ? ` · +${c.bg_429_count} 429 nền` : "";
              const strikeTxt = c.strikes_429 > 0 && !c.exhausted ? ` · 429:${c.strikes_429}/3` : "";
              const zeroNote = c.zero_quota_suspected
                ? `<div style="font-size:10.5px;color:#b45309">⚠️ Nghi quota vùng = 0 (OK=0)</div>`
                : "";
              const reasonLine = c.exhausted && c.reason_vi ? `<div style="font-size:10.5px;color:#991b1b">${escapeHtml(c.reason_vi)}</div>` : "";
              const totalGoogleLine =
                c.qps_429_count > 0
                  ? `<div style="font-size:10.5px;color:#64748b">Gửi Google (gồm QPS): <strong>${c.total_sent_with_qps || c.used || 0}</strong></div>`
                  : "";
              return `<td>
                <div class="rpd-matrix-cell" data-drill-model="${escapeHtml(m.model)}" title="Bấm để xem chi tiết ${escapeHtml(m.model)}">
                  <div><span class="rpd-st-pill rpd-st-${escapeHtml(c.status || "available")}">${icon} ${escapeHtml(c.status_vi || "Còn RPD")}</span></div>
                  <div style="margin-top:3px;font-family:Consolas,monospace;font-size:11.5px">
                    OK:<strong>${c.ok_used || 0}</strong> · RPD:<strong>${c.used || 0}/${c.rpd_limit || m.rpd_per_key}</strong>${escapeHtml(trTxt)}${escapeHtml(qpsTxt)}${escapeHtml(regTxt)}${escapeHtml(bgTxt)}${escapeHtml(strikeTxt)}
                  </div>
                  ${totalGoogleLine}
                  ${zeroNote}
                  ${reasonLine}
                </div>
              </td>`;
            })
            .join("");
          const keyQpsNote =
            kRow.total_qps_429 > 0
              ? ` (+${kRow.total_qps_429} QPS = ${kRow.total_sent_with_qps} gửi)`
              : "";
          const keyRegNote =
            kRow.total_regional_rpm_429 > 0
              ? ` (+${kRow.total_regional_rpm_429} RPM vùng)`
              : "";
          const keyBgNote =
            kRow.total_bg_429 > 0
              ? ` (+${kRow.total_bg_429} 429 nền)`
              : "";
          const manualBadge = kRow.manual_locked
            ? `<div class="rpd-key-badge-manual">🔒 Đang khóa cả key${kRow.manual_lock_permanent === false ? " (hôm nay)" : " (qua 15h)"}</div>`
            : "";
          const keyActionBtn = kRow.disabled
            ? ""
            : kRow.manual_locked
              ? `<button type="button" class="btn btn-sm" data-unlock-key-all="${escapeHtml(kRow.key_id)}" title="Mở khóa toàn bộ các model của key này" ${busyOp ? "disabled" : ""}>🔓 Mở key</button>`
              : `<button type="button" class="btn btn-sm btn-rpd-lock" data-lock-key="${escapeHtml(kRow.key_id)}" title="Tự khóa thủ công cả key này (không bao giờ gọi nữa cho tới khi tự mở)" ${busyOp ? "disabled" : ""}>🔒 Khóa cả key</button>`;
          return `<tr>
            <td class="rpd-key-code">
              ${escapeHtml(kRow.key_label)}
              ${manualBadge}
              <div style="font-weight:400;font-size:11px;color:#64748b">Chu kỳ PT: ${kRow.total_ok_used} OK / ${kRow.total_used} RPD${escapeHtml(keyQpsNote)}${escapeHtml(keyRegNote)}${escapeHtml(keyBgNote)}</div>
              ${keyActionBtn ? `<div class="rpd-key-actions">${keyActionBtn}</div>` : ""}
            </td>
            ${cells}
          </tr>`;
        })
        .join("");
      tableHtml = `<div class="rpd-table-wrap"><table class="rpd-table">
        <thead><tr><th>API Key</th>${headCols}</tr></thead>
        <tbody>${rowsHtml}</tbody>
      </table></div>`;
    } else {
      const rowsHtml = filteredKeys
        .map((kRow) => {
          const c = kRow.models[selectedModel] || {};
          const icon = rpdStatusIcon(c.status);
          const lim = Number(c.rpd_limit || 20);
          const pct = lim > 0 ? Math.min(100, Math.round((Number(c.used || 0) / lim) * 100)) : 0;
          const barCls = pct >= 100 ? " is-full" : pct >= 80 ? " is-warn" : "";
          const trParts = [];
          if (c.err_503_used) trParts.push(`503:${c.err_503_used}`);
          if (c.err_timeout_used) trParts.push(`TO:${c.err_timeout_used}`);
          if (c.cancelled_used) trParts.push(`Hủy:${c.cancelled_used}`);
          const trDetail = trParts.length ? ` (${trParts.join(", ")})` : "";
          const errInfo = c.reason_vi
            ? `<div><strong style="color:#991b1b">${escapeHtml(c.reason_vi)}</strong></div>`
            : (c.zero_quota_suspected ? `<div><strong style="color:#b45309">⚠️ Nghi project bị cấp quota vùng = 0 (OK=0)</strong></div>` : "");
          const rawErr = c.last_error
            ? `<div class="rpd-err-snippet">${escapeHtml(c.last_error)}</div>`
            : `<span class="muted">—</span>`;
          const timeLine = c.last_call_at
            ? `<div class="muted" style="font-size:11px">Gần nhất: ${escapeHtml(c.last_call_at)}</div>`
            : "";
          const isCellManual = Boolean(c.manual_locked || c.status === "manual_locked");
          const isWholeManual = Boolean(kRow.manual_locked || c.manual_lock_scope === "key");
          const probeDisabled = busyOp || rpdData.mock || isCellManual;
          const probeTitle = isCellManual
            ? "Key/model này đang khóa thủ công — không gửi request test tới Google"
            : "Gửi 1 request nhỏ kiểm tra thực tế với Google API (tốn 1 RPD nếu key còn hạn mức)";
          const rowActionBtns = [
            `<button type="button" class="btn btn-sm" data-probe-key="${escapeHtml(kRow.key_id)}" data-probe-model="${escapeHtml(selectedModel)}" title="${escapeHtml(probeTitle)}" ${probeDisabled ? "disabled" : ""}>🧪 Test</button>`,
          ];
          if (isWholeManual) {
            rowActionBtns.push(
              `<button type="button" class="btn btn-sm" data-unlock-key-all="${escapeHtml(kRow.key_id)}" title="Key này đang khóa cả key — bấm để mở khóa toàn bộ các model" ${busyOp ? "disabled" : ""}>🔓 Mở key</button>`
            );
          } else if (isCellManual) {
            rowActionBtns.push(
              `<button type="button" class="btn btn-sm" data-unlock-key="${escapeHtml(kRow.key_id)}" data-unlock-model="${escapeHtml(selectedModel)}" title="Mở khóa thủ công cho ${escapeHtml(selectedModel)}" ${busyOp ? "disabled" : ""}>🔓 Mở</button>`
            );
            if (!kRow.disabled) {
              rowActionBtns.push(
                `<button type="button" class="btn btn-sm btn-rpd-lock" data-lock-key="${escapeHtml(kRow.key_id)}" title="Tự khóa thủ công toàn bộ các model của key này" ${busyOp ? "disabled" : ""}>🔒 Cả key</button>`
              );
            }
          } else {
            if (c.exhausted || c.strikes_429 > 0 || c.cooldown_remaining_s > 0) {
              rowActionBtns.push(
                `<button type="button" class="btn btn-sm" data-unlock-key="${escapeHtml(kRow.key_id)}" data-unlock-model="${escapeHtml(selectedModel)}" title="Mở khóa trạng thái hết RPD/cooldown cho key này (không tốn request)" ${busyOp ? "disabled" : ""}>🔓 Mở</button>`
              );
            }
            if (!kRow.disabled) {
              rowActionBtns.push(
                `<button type="button" class="btn btn-sm btn-rpd-lock" data-lock-key="${escapeHtml(kRow.key_id)}" data-lock-model="${escapeHtml(selectedModel)}" title="Tự khóa thủ công key này riêng trên ${escapeHtml(selectedModel)} (tới 15:00 VN hoặc khi tự mở)" ${busyOp ? "disabled" : ""}>🔒 Khóa</button>`,
                `<button type="button" class="btn btn-sm btn-rpd-lock" data-lock-key="${escapeHtml(kRow.key_id)}" title="Tự khóa thủ công toàn bộ các model của key này (giữ qua 15:00 VN tới khi tự mở)" ${busyOp ? "disabled" : ""}>🔒 Cả key</button>`
              );
            }
          }
          const manualRowBadge = kRow.manual_locked
            ? `<div class="rpd-key-badge-manual">🔒 Khóa cả key</div>`
            : "";

          return `<tr>
            <td class="rpd-key-code">${escapeHtml(kRow.key_label)}${manualRowBadge}</td>
            <td><span class="rpd-st-pill rpd-st-${escapeHtml(c.status || "available")}">${icon} ${escapeHtml(c.status_vi || "Còn RPD")}</span></td>
            <td><strong style="color:#047857">${c.ok_used || 0}</strong> <span class="muted">(ước còn ${c.remaining_ok_est ?? lim})</span></td>
            <td>${c.transient_used || 0}${escapeHtml(trDetail)}</td>
            <td>
              <strong>${c.used || 0}</strong> / ${lim}
              <div class="rpd-mini-bar${barCls}"><span style="width:${pct}%"></span></div>
              ${c.qps_429_count > 0 ? `<div class="muted" style="font-size:11px">Gửi Google (gồm QPS): <strong>${c.total_sent_with_qps || 0}</strong></div>` : ""}
            </td>
            <td>Strike: <strong>${c.strikes_429 || 0}/3</strong><br><span class="muted">QPS: ${c.qps_429_count || 0}${c.regional_rpm_429_count > 0 ? ` · RPM vùng: ${c.regional_rpm_429_count}` : ""}${c.bg_429_count > 0 ? ` · Nền: ${c.bg_429_count}` : ""}</span></td>
            <td>${errInfo}${rawErr}${timeLine}</td>
            <td><div class="rpd-row-actions">${rowActionBtns.join("")}</div></td>
          </tr>`;
        })
        .join("");

      tableHtml = `<div class="rpd-table-wrap"><table class="rpd-table">
        <thead>
          <tr>
            <th>API Key</th>
            <th>Trạng thái trong code</th>
            <th title="Số lượt phản hồi thành công (200 OK) — sát nhất với RPD trên Google AI Studio">Thành công (200)</th>
            <th title="Các lỗi 503 high demand / Timeout / Hủy giữa chừng — Google AI Studio vẫn có thể tính 503 vào RPD, nên công cụ tự trượt ngay sau 1 lần 503 và hạ nhiệt leo thang (3p→6p→12p→15p)">503 / Timeout / Hủy</th>
            <th>Tổng gửi / Cấu hình</th>
            <th>429 (Strike / QPS / RPM vùng)</th>
            <th>Lý do khóa / Lỗi gần nhất</th>
            <th>Thao tác</th>
          </tr>
        </thead>
        <tbody>${rowsHtml}</tbody>
      </table></div>`;
    }

    const probeExhaustedBtn =
      selectedModel !== "ALL" && probeTargets.length > 0 && !rpdData.mock
        ? `<button type="button" id="btn-rpd-probe-exh" class="btn btn-sm" ${busyOp ? "disabled" : ""}>🧪 Test ${probeTargets.length} key đang khóa</button>`
        : "";
    const unlockBulkBtn =
      unlockableCount > 0
        ? `<button type="button" id="btn-rpd-unlock-bulk" class="btn btn-sm" ${busyOp ? "disabled" : ""}>🔓 Mở khóa ${selectedModel === "ALL" ? `tất cả (${unlockableCount})` : `${unlockableCount} key`}</button>`
        : "";

    const activeCount = Number(rpdData.active_key_count ?? keys.length);
    const disabledBannerHtml = disabledKeys.length > 0
      ? `<div class="rpd-probe-banner is-err" style="margin-bottom:8px">
          <div style="font-weight:700">⛔ ${disabledKeys.length} API key đã bị Google vô hiệu hóa / suspended (đã cách ly vĩnh viễn qua reset 15:00 VN)</div>
          <div style="margin-top:3px;font-size:12px">
            Các key: <strong>${escapeHtml(disabledKeys.map((d) => d.key_label).join(", "))}</strong>.
            Hệ thống sẽ không tự gửi request lại vào các key này (và bỏ qua khi bấm Test/Mở khóa hàng loạt) để bảo vệ tài khoản. Hãy gỡ khỏi <code>api_keys.txt</code> hoặc kiểm tra/kháng nghị trong Google AI Studio.
          </div>
        </div>`
      : "";
    const manualBannerParts = [];
    if (manualLockedKeys.length > 0) {
      manualBannerParts.push(`Cả key (${manualLockedKeys.length}): <strong>${escapeHtml(manualLockedKeys.map((d) => d.key_label).join(", "))}</strong>`);
    }
    if (manualLockedPairs.length > 0) {
      manualBannerParts.push(`Theo model (${manualLockedPairs.length}): <strong>${escapeHtml(manualLockedPairs.map((p) => `${p.key_label} (${p.model})`).join(", "))}</strong>`);
    }
    const manualLockedBannerHtml = (manualLockedKeys.length > 0 || manualLockedPairs.length > 0)
      ? `<div class="rpd-probe-banner is-warn" style="margin-bottom:8px">
          <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px">
            <div style="font-weight:700">🔒 Đang khóa thủ công theo yêu cầu của bạn (không tự gọi &amp; không Test)</div>
            <button type="button" id="btn-rpd-unlock-manual-all" class="btn btn-sm" ${busyOp ? "disabled" : ""}>🔓 Mở tất cả khóa thủ công</button>
          </div>
          <div style="margin-top:3px;font-size:12px">
            ${manualBannerParts.join(" · ")}.
            Các key tự khóa sẽ bị bỏ qua khi chạy tự động, khi bấm <em>Test hàng loạt</em> và khi bấm <em>Mở khóa RPD hàng loạt</em> (khóa cả key được giữ qua cả mốc reset <code>15:00 VN</code> tới khi bạn bấm Mở).
          </div>
        </div>`
      : "";
    const zeroQuotaBannerHtml = zeroQuotaKeys.length > 0
      ? `<div class="rpd-probe-banner is-warn" style="margin-bottom:8px">
          <div style="font-weight:700">⚠️ ${zeroQuotaKeys.length} API key nghi bị cấp hạn mức = 0 theo vùng (OK=0, lỗi <code>quota_limit_value=0</code>)</div>
          <div style="margin-top:3px;font-size:12px">
            Các key: <strong>${escapeHtml(zeroQuotaKeys.map((z) => z.key_label).join(", "))}</strong>.
            Hệ thống tự động giãn hạ nhiệt lũy thừa (15p → 1h → 2h) để không bắn dò liên tục vào project bị Google siết quota về 0.
          </div>
        </div>`
      : "";
    const antiSweep = rpdData.anti_sweep || {};
    const antiSweepBannerHtml = antiSweep.tripped
      ? `<div class="rpd-probe-banner is-err" style="margin-bottom:8px">
          <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px">
            <div style="font-weight:700">🚨 CẦU DAO ANTI-SWEEP ĐÃ NGẮT KHẨN CẤP (Đã tự dừng batch bảo vệ key)</div>
            <button type="button" id="btn-rpd-reset-anti-sweep" class="btn btn-sm" ${busyOp ? "disabled" : ""}>✅ Đã kiểm tra &amp; Mở lại cầu dao</button>
          </div>
          <div style="margin-top:4px;font-size:12px">${escapeHtml(antiSweep.reason || "Phát hiện nhiều key liên tiếp bị Google khóa/hạ quota về 0.")}</div>
        </div>`
      : "";
    const modelOutages = Array.isArray(rpdData.model_outages)
      ? rpdData.model_outages.filter((mo) => mo && Number(mo.remaining_s || 0) > 0)
      : [];
    const modelOutageBannerHtml = modelOutages.length > 0
      ? `<div class="rpd-probe-banner is-warn" style="margin-bottom:8px">
          <div style="font-weight:700">⚡ Đang tạm nghỉ hạ nhiệt bão 503 để tiết kiệm RPD (${modelOutages.length} model)</div>
          <div style="margin-top:4px;font-size:12px;display:flex;flex-wrap:wrap;gap:6px;align-items:center">
            ${modelOutages
        .map(
          (mo) =>
            `<span class="rpd-outage-item"><strong>${escapeHtml(mo.model)}</strong> (còn ${escapeHtml(formatOutageRem(mo.remaining_s))} · mức ${Number(mo.strikes || 1)}) <button type="button" class="btn btn-sm" data-clear-outage-model="${escapeHtml(mo.model)}" ${busyOp ? "disabled" : ""}>🔄 Thử lại ngay</button></span>`
        )
        .join(" ")}
          </div>
          <div style="margin-top:3px;font-size:11.5px;opacity:0.9">
            Vì Google AI Studio vẫn trừ RPD cho lỗi <code>503</code>, công cụ tự bỏ qua model đang nghẽn (3p → 6p → 12p → 15p) và chỉ gửi đúng 1 lượt thăm dò khi hết hạn.
          </div>
        </div>`
      : "";
    const tooManyKeysBannerHtml = rpdData.too_many_keys_warning
      ? `<div class="rpd-probe-banner is-warn" style="margin-bottom:8px">
          <div style="font-weight:700">🛡️ Cảnh báo rủi ro Free Tier: Đang nạp ${Number(rpdData.active_key_count || 0)} key hoạt động (khuyến nghị tối đa ${Number(rpdData.max_recommended_keys || 3)} key chính chủ / 1 IP)</div>
          <div style="margin-top:3px;font-size:12px">
            Chạy quá nhiều project Free Tier trên cùng một máy/IP rất dễ bị Google Trust &amp; Safety quét theo cụm (Warned/Suspended). Hãy ưu tiên giữ <strong>1–3 key chính chủ</strong> trong <code>api_keys.txt</code>.
          </div>
        </div>`
      : "";
    const safetyModeLabel = rpdData.safety_mode === "sticky" ? "Sticky-Key (An toàn)" : "Round-Robin";
    const errRatePct = Number(rpdData.cycle_error_rate_pct || 0);
    const errRateColor = errRatePct >= 25 ? "#b91c1c" : (errRatePct >= 10 ? "#b45309" : "#15803d");

    body.innerHTML = `
      <div class="rpd-modal-banner">
        <div style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px;align-items:center">
          <div>
            <strong>Chu kỳ ngày (Pacific Time):</strong> <code>${escapeHtml(rpdData.cycle_date || "")}</code>
            · <strong>Reset tiếp theo:</strong> ${escapeHtml(rpdData.next_reset_local || "15:00 giờ VN")}
            · <strong>Tổng key:</strong> ${keys.length}${(disabledKeys.length > 0 || manualLockedKeys.length > 0) ? ` (còn hoạt động: <strong>${activeCount}</strong>)` : ""}
            · <strong>Chế độ:</strong> <span class="badge">${escapeHtml(safetyModeLabel)}</span>
            · <strong>Tỷ lệ lỗi chu kỳ:</strong> <strong style="color:${errRateColor}">${errRatePct}%</strong> (${Number(rpdData.cycle_ok_total || 0)}/${Number(rpdData.cycle_attempts_total || 0)} OK)
            ${rpdData.mock ? ' · <span class="badge">Đang chạy --mock</span>' : ""}
          </div>
          <div class="muted">Hiển thị ${filteredKeys.length}/${keys.length} key</div>
        </div>
        <details class="rpd-modal-guide">
          <summary style="cursor:pointer;font-weight:600;color:#1e40af">ℹ️ Vì sao số RPD/RPM trong code có thể khác Google AI Studio Rate Limit?</summary>
          <ul>
            <li><strong>Cửa sổ thời gian khác nhau:</strong> Google AI Studio hiển thị <em>"Peak usage ... over the last 1 day"</em> (<strong>24 giờ trượt gần nhất</strong>, gồm cả lượt trước mốc <code>15:00 VN</code> hoặc log cũ đã xóa), còn Web đếm theo <strong>chu kỳ ngày <code>00:00 Pacific Time</code></strong>.</li>
            <li><strong>Lỗi <code>429 QPS</code>, <code>429 RPM vùng</code> &amp; <code>503</code>:</strong> Google AI Studio vẫn có thể cộng cả <code>429 QPS</code> (nếu gửi trùng payload) và một phần <code>503</code> vào biểu đồ RPM/RPD, trong khi Web tách riêng <strong>+QPS</strong> và <strong>+RPM vùng</strong> (lỗi <code>Request limit per minute for a region</code> chỉ hạ nhiệt tạm thời, không khóa RPD ngày). Bấm <strong>∑ Đã gửi</strong> để đối chiếu sát với Google AI Studio.</li>
            <li><strong>Kiểm tra trùng Google Cloud Project:</strong> Nếu nhiều API key trong <code>api_keys.txt</code> vô tình tạo chung <strong>1 Project</strong> trên AI Studio (xem cột <em>Project</em> ở trang API Keys), Google sẽ <strong>cộng gộp RPM và RPD của mọi key thuộc Project đó</strong> — dễ làm RPM vượt 5 và RPD tăng gấp bội dù mỗi key chỉ gửi 1–2 lượt.</li>
            <li><strong>Khóa thủ công / Kiểm tra / Mở khóa:</strong> Khi thấy trên AI Studio một key đã tới giới hạn RPD, bấm <strong>🔒 Khóa cả key</strong> (giữ qua reset 15:00 VN) hoặc <strong>🔒 Khóa</strong> theo model để tool <strong>không bao giờ gọi hay Test</strong> key đó nữa (vẫn giữ nguyên số thứ tự <code>Key #</code>).</li>
          </ul>
        </details>
      </div>
      <div class="rpd-model-tabs">${tabsHtml}</div>
      ${antiSweepBannerHtml}
      ${modelOutageBannerHtml}
      ${tooManyKeysBannerHtml}
      ${disabledBannerHtml}
      ${manualLockedBannerHtml}
      ${zeroQuotaBannerHtml}
      ${buildRpdProbeBannerHtml(probeBanner)}
      <div class="rpd-modal-toolbar">
        <div class="rpd-modal-filters">
          <input id="rpd-search-input" type="text" value="${escapeHtml(searchQuery)}" placeholder="Tìm Key # hoặc 4 ký tự cuối...">
          <select id="rpd-filter-select">
            <option value="all"${filterMode === "all" ? " selected" : ""}>Tất cả trạng thái</option>
            <option value="manual_locked"${filterMode === "manual_locked" ? " selected" : ""}>🔒 Tự khóa thủ công</option>
            <option value="exhausted"${filterMode === "exhausted" ? " selected" : ""}>🔴 Đang bị khóa / Hết RPD</option>
            <option value="warn"${filterMode === "warn" ? " selected" : ""}>🟡 Cảnh báo 429 / Cooldown</option>
            <option value="available"${filterMode === "available" ? " selected" : ""}>🟢 Còn RPD</option>
            <option value="used"${filterMode === "used" ? " selected" : ""}>Đã gọi &ge; 1 lượt</option>
          </select>
        </div>
        <div class="rpd-modal-actions">
          <button type="button" id="btn-rpd-refresh" class="btn btn-sm" ${busyOp ? "disabled" : ""}>🔄 Làm mới</button>
          ${probeExhaustedBtn}
          ${unlockBulkBtn}
        </div>
      </div>
      ${tableHtml}
    `;

    body.querySelectorAll("button[data-rpd-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        selectedModel = btn.dataset.rpdTab;
        renderContent();
      });
    });
    body.querySelectorAll("[data-drill-model]").forEach((el) => {
      el.addEventListener("click", () => {
        selectedModel = el.dataset.drillModel;
        renderContent();
      });
    });
    const searchEl = $("rpd-search-input");
    if (searchEl) {
      searchEl.addEventListener("input", () => {
        searchQuery = searchEl.value;
        const pos = searchEl.selectionStart || searchQuery.length;
        renderContent();
        const nextInput = $("rpd-search-input");
        if (nextInput) {
          nextInput.focus();
          nextInput.setSelectionRange(pos, pos);
        }
      });
    }
    const filterEl = $("rpd-filter-select");
    if (filterEl) {
      filterEl.addEventListener("change", () => {
        filterMode = filterEl.value;
        renderContent();
      });
    }
    const refreshBtn = $("btn-rpd-refresh");
    if (refreshBtn) {
      refreshBtn.addEventListener("click", () => refreshData());
    }
    const resetAntiSweepBtn = $("btn-rpd-reset-anti-sweep");
    if (resetAntiSweepBtn) {
      resetAntiSweepBtn.addEventListener("click", async () => {
        busyOp = true;
        renderContent();
        try {
          const resp = await api("/api/rpd/reset-anti-sweep", { method: "POST", body: JSON.stringify({}) });
          if (resp && resp.details) {
            rpdData = resp.details;
          } else {
            await refreshData();
          }
          probeBanner = { ok: true, msg: "Đã mở lại cầu dao Anti-Sweep. Hãy đảm bảo api_keys.txt chỉ giữ các key khỏe chính chủ." };
        } catch (err) {
          probeBanner = { ok: false, msg: `Không thể mở lại cầu dao: ${err.message || err}` };
        } finally {
          busyOp = false;
          renderContent();
        }
      });
    }
    const unlockBulk = $("btn-rpd-unlock-bulk");
    if (unlockBulk) {
      unlockBulk.addEventListener("click", async () => {
        const targetScope = selectedModel === "ALL" ? "tất cả model" : `model ${selectedModel}`;
        const disNote =
          disabledKeys.length > 0 || manualLockedKeys.length > 0 || manualLockedPairs.length > 0
            ? "\n(Các key bị Google vô hiệu hóa và các mục bạn tự khóa thủ công vẫn được giữ khóa an toàn.)"
            : "";
        if (!window.confirm(`Mở khóa trạng thái hết RPD/cooldown cho ${targetScope}?${disNote}`)) return;
        await doUnlock(null, selectedModel === "ALL" ? null : selectedModel);
      });
    }
    const unlockManualAllBtn = $("btn-rpd-unlock-manual-all");
    if (unlockManualAllBtn) {
      unlockManualAllBtn.addEventListener("click", async () => {
        if (
          !window.confirm(
            "Mở khóa lại TOÀN BỘ các key và model mà bạn đã tự khóa thủ công?\nSau khi mở, hệ thống sẽ được phép gọi các key này trở lại."
          )
        ) {
          return;
        }
        await doUnlock(null, null, { includeManual: true });
      });
    }
    const probeExhBtn = $("btn-rpd-probe-exh");
    if (probeExhBtn && selModelInfo) {
      probeExhBtn.addEventListener("click", async () => {
        const targets = keys.filter((kRow) => {
          const cell = kRow.models[selectedModel] || {};
          return cell.exhausted && cell.status !== "invalid_key" && cell.status !== "manual_locked" && !cell.manual_locked;
        });
        if (!targets.length) return;
        if (
          !window.confirm(
            `Sẽ gửi lần lượt ${targets.length} request nhỏ để kiểm tra các key đang bị khóa của ${selectedModel}.\n` +
            `- Key nào thật sự hết RPD -> Google trả 429 (không tốn thêm RPD).\n` +
            `- Key nào thực chất vẫn còn -> tốn 1 RPD để xác nhận và tự động mở khóa.\nTiếp tục?`
          )
        ) {
          return;
        }
        busyOp = true;
        let okCount = 0;
        let failCount = 0;
        for (let i = 0; i < targets.length; i += 1) {
          const kRow = targets[i];
          probeBanner = {
            tone: "warn",
            title: `Đang kiểm tra (${i + 1}/${targets.length})`,
            message: `Đang test ${kRow.key_label} trên ${selectedModel}...`,
          };
          renderContent();
          try {
            const res = await api("/api/rpd/probe", {
              method: "POST",
              body: JSON.stringify({ key_id: kRow.key_id, model: selectedModel }),
            });
            if (res.details) rpdData = { ...rpdData, ...res.details };
            if (res.rpd_status) renderRpdStatus(res.rpd_status);
            if (res.unlocked) okCount += 1;
            else failCount += 1;
          } catch (err) {
            failCount += 1;
          }
        }
        busyOp = false;
        probeBanner = {
          tone: okCount > 0 ? "ok" : "warn",
          title: `Hoàn tất kiểm tra ${targets.length} key trên ${selectedModel}`,
          message: `${okCount} key vẫn còn RPD và đã được mở khóa; ${failCount} key vẫn bị từ chối/429.`,
        };
        renderContent();
      });
    }

    body.querySelectorAll("button[data-clear-outage-model]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const mName = btn.dataset.clearOutageModel || "";
        if (!mName) return;
        await doUnlock(null, mName);
      });
    });
    body.querySelectorAll("button[data-lock-key]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await doLock(btn.dataset.lockKey, btn.dataset.lockModel || "");
      });
    });
    body.querySelectorAll("button[data-unlock-key-all]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await doUnlock(btn.dataset.unlockKeyAll, null, { includeManual: true });
      });
    });
    body.querySelectorAll("button[data-unlock-key]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await doUnlock(btn.dataset.unlockKey, btn.dataset.unlockModel);
      });
    });
    body.querySelectorAll("button[data-probe-key]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await doProbeOne(btn.dataset.probeKey, btn.dataset.probeModel);
      });
    });
    body.scrollTop = prevBodyScroll;
    const nextTableWrap = body.querySelector(".rpd-table-wrap");
    if (nextTableWrap && prevTableScroll > 0) {
      nextTableWrap.scrollTop = prevTableScroll;
    }
  };

  const refreshData = async () => {
    busyOp = true;
    try {
      const data = await api("/api/rpd/keys");
      rpdData = data;
      if (data && data.rpd_status) {
        renderRpdStatus(data.rpd_status);
      }
    } catch (err) {
      showToast(err.message, true);
    } finally {
      busyOp = false;
      renderContent();
    }
  };

  const doLock = async (keyId, modelName) => {
    busyOp = true;
    renderContent();
    try {
      const isWholeKey = !modelName;
      const res = await api("/api/rpd/lock", {
        method: "POST",
        body: JSON.stringify({
          key_id: keyId || "",
          model: modelName || "",
          permanent: isWholeKey,
        }),
      });
      if (res.details) rpdData = { ...rpdData, ...res.details };
      if (res.rpd_status) renderRpdStatus(res.rpd_status);
      const matchedRow = (rpdData && Array.isArray(rpdData.keys) ? rpdData.keys : []).find((r) => r.key_id === keyId);
      const keyLbl = matchedRow ? matchedRow.key_label : (keyId || "Key");
      const scopeDesc = isWholeKey
        ? `TOÀN BỘ model (giữ qua reset 15:00 VN tới khi bạn bấm Mở)`
        : `riêng model ${modelName} (tới 15:00 VN)`;
      probeBanner = {
        tone: "warn",
        title: "🔒 Đã tự khóa thủ công",
        message: `Đã khóa ${keyLbl} trên ${scopeDesc}. Hệ thống sẽ không gọi key này nữa.`,
      };
      showToast(`Đã khóa thủ công ${keyLbl}.`);
    } catch (err) {
      showToast(err.message, true);
    } finally {
      busyOp = false;
      renderContent();
    }
  };

  const doUnlock = async (keyId, modelName, opts = {}) => {
    busyOp = true;
    renderContent();
    try {
      const res = await api("/api/rpd/unlock", {
        method: "POST",
        body: JSON.stringify({
          key_id: keyId || "",
          model: modelName || "",
          include_manual: Boolean(opts.includeManual),
        }),
      });
      if (res.details) rpdData = { ...rpdData, ...res.details };
      if (res.rpd_status) renderRpdStatus(res.rpd_status);
      probeBanner = {
        tone: "ok",
        title: "Đã mở khóa",
        message: `Đã xóa đánh dấu khóa/cooldown (${res.unlocked || 0} mục).`,
      };
      showToast("Đã mở khóa trạng thái RPD.");
    } catch (err) {
      showToast(err.message, true);
    } finally {
      busyOp = false;
      renderContent();
    }
  };

  const doProbeOne = async (keyId, modelName) => {
    busyOp = true;
    probeBanner = {
      tone: "warn",
      title: "Đang kiểm tra API thật...",
      message: `Đang gửi request thử tới Google cho ${modelName}...`,
    };
    renderContent();
    try {
      const res = await api("/api/rpd/probe", {
        method: "POST",
        body: JSON.stringify({ key_id: keyId, model: modelName }),
      });
      if (res.details) rpdData = { ...rpdData, ...res.details };
      if (res.rpd_status) renderRpdStatus(res.rpd_status);
      const tone = res.outcome === "available" ? "ok" : res.outcome === "exhausted_rpd" || res.outcome === "invalid_key" ? "err" : "warn";
      probeBanner = {
        tone,
        title: res.status_vi || "Kết quả kiểm tra",
        message: res.message || "",
        error: res.error || "",
      };
    } catch (err) {
      probeBanner = {
        tone: "err",
        title: "Không thể kiểm tra",
        message: err.message,
      };
    } finally {
      busyOp = false;
      renderContent();
    }
  };

  await refreshData();
}

export async function openMemoryModal() {
  stopLogsPolling();
  setPreviewModalWide(true);
  if ($("preview-modal-title")) {
    $("preview-modal-title").textContent = "🧠 Bộ nhớ tự học & Sổ tay quy tắc";
  }
  const body = $("preview-modal-body");
  if (!body) return;
  body.innerHTML = `<div class="muted" style="padding:16px">Đang tải thông tin bộ nhớ tự học...</div>`;
  $("preview-modal").classList.remove("hidden");

  let memInfo = null;
  let busyOp = false;
  let statusBanner = null;

  const parseLines = (raw) =>
    String(raw || "")
      .split(/\r?\n/)
      .map((ln) => ln.replace(/^\s*[-•*]+\s*/, "").trim())
      .filter(Boolean);

  const renderContent = () => {
    if (!memInfo) {
      body.innerHTML = `<div class="muted" style="padding:16px">Không tải được dữ liệu bộ nhớ.</div>`;
      return;
    }
    const dr = memInfo.distilled_rules || {};
    const chain = Array.isArray(memInfo.distill_model_chain) && memInfo.distill_model_chain.length
      ? memInfo.distill_model_chain.join(" → ")
      : "gemini-3.5-flash-lite → gemini-3.1-flash-lite";
    const byStyle = memInfo.history_by_style || {};
    const stylePillsHtml = Object.entries(byStyle)
      .map(
        ([stName, cnt]) =>
          `<span class="mem-style-pill">${escapeHtml(stName)}: <strong>${Number(cnt || 0)}</strong></span>`
      )
      .join("");

    const bannerHtml = statusBanner
      ? `<div class="mem-banner mem-banner-${escapeHtml(statusBanner.tone || "info")}">
           <strong>${escapeHtml(statusBanner.title || "")}</strong>
           ${statusBanner.message ? ` — ${escapeHtml(statusBanner.message)}` : ""}
         </div>`
      : "";

    const labelRulesText = (dr.label_rules || []).join("\n");
    const absRulesText = (dr.abstract_rules || []).join("\n");
    const styleRulesObj = dr.style_rules || {};
    const styleRulesEntries = Object.entries(styleRulesObj).filter(([, arr]) => Array.isArray(arr) && arr.length > 0);
    const styleRulesSummaryHtml = styleRulesEntries.length
      ? `<div class="mem-subrules-box">
           <div class="muted" style="font-size:12px;margin-bottom:4px"><strong>Quy tắc bổ sung theo từng phong cách:</strong></div>
           ${styleRulesEntries
        .map(
          ([sName, arr]) =>
            `<div class="mem-subrule-item"><em>${escapeHtml(sName)}:</em> ${arr.map((x) => escapeHtml(x)).join(" · ")}</div>`
        )
        .join("")}
         </div>`
      : "";

    const ruleStats = Array.isArray(memInfo.suspicious_rule_stats) ? memInfo.suspicious_rule_stats : [];
    const ruleStatsRows = ruleStats.length
      ? ruleStats
        .map((r) => {
          const pct = r.total ? `${Math.round((Number(r.precision || 0)) * 100)}%` : "—";
          const badge = r.hard
            ? `<span class="mem-tag mem-tag-hard">Luật cứng</span>`
            : r.suppressed && memInfo.calibration_enabled
              ? `<span class="mem-tag mem-tag-suppressed">Đã tự hạ (báo nhầm nhiều)</span>`
              : `<span class="mem-tag mem-tag-on">Đang bật</span>`;
          return `<tr>
              <td><strong>${escapeHtml(r.label_vi || r.rule_id)}</strong><div class="muted" style="font-size:11px">${escapeHtml(r.rule_id)}</div></td>
              <td style="text-align:center">${Number(r.tp || 0)}</td>
              <td style="text-align:center">${Number(r.fp || 0)}</td>
              <td style="text-align:center"><strong>${pct}</strong></td>
              <td style="text-align:center">${badge}</td>
            </tr>`;
        })
        .join("")
      : `<tr><td colspan="5" class="muted" style="text-align:center;padding:10px">Chưa có thống kê đánh giá luật nghi hủy nào.</td></tr>`;

    const recentSusp = Array.isArray(memInfo.suspicious_recent) ? memInfo.suspicious_recent : [];
    const recentSuspRows = recentSusp.length
      ? recentSusp
        .map((item) => {
          const isInv = item.decision === "invalid";
          const decBadge = isInv
            ? `<span class="badge-suspicious-invalid">⛔ Hủy bài</span>`
            : `<span class="badge-suspicious-valid">✓ Hợp lệ</span>`;
          const srcLabel =
            item.source === "manual" ? "Thủ công" : item.source === "learned" ? "Tự học" : "Luật cảnh báo";
          return `<tr>
              <td><strong>${escapeHtml(item.stem)}.docx</strong><div class="muted" style="font-size:11px">${escapeHtml(srcLabel)}</div></td>
              <td>${decBadge}</td>
              <td>${escapeHtml(item.user_reason || (item.triggered_rules || []).join(", ") || "—")}</td>
              <td class="mem-snip-cell">${escapeHtml(item.snippet || "")}</td>
              <td style="text-align:center">
                <button type="button" class="btn btn-sm" data-mem-del-susp="${escapeHtml(item.stem)}" ${busyOp ? "disabled" : ""}
                  title="Xóa mẫu này khỏi lịch sử tự học nghi hủy">✕ Gỡ</button>
              </td>
            </tr>`;
        })
        .join("")
      : `<tr><td colspan="5" class="muted" style="text-align:center;padding:10px">Chưa có mẫu file nghi hủy / hủy thủ công nào được ghi nhớ.</td></tr>`;

    body.innerHTML = `
      <div class="mem-modal-wrap">
        ${bannerHtml}

        <!-- PHẦN 1: TỔNG QUAN & KHO BÀI TƯƠNG ĐỒNG -->
        <section class="mem-section">
          <div class="mem-sec-head">
            <h4>1. Kho lịch sử bài duyệt &amp; Truy xuất ví dụ giống nhất (Offline — 0 API)</h4>
            <button type="button" id="btn-mem-backfill" class="btn btn-sm" ${busyOp ? "disabled" : ""}
              title="Quét thư mục work/ để nạp thêm các bài đã duyệt và file nghi hủy trước đây vào kho tìm kiếm">📥 Quét nạp lịch sử từ work/</button>
          </div>
          <div class="mem-kpi-grid">
            <div class="mem-kpi"><span>Tổng lượt duyệt</span><strong>${Number(memInfo.total_approved_learned || 0)}</strong></div>
            <div class="mem-kpi"><span>Kho tìm tương đồng</span><strong>${Number(memInfo.history_count || 0)} bài</strong></div>
            <div class="mem-kpi"><span>Ca sửa nhãn đã nhớ</span><strong>${Number(memInfo.corrections_count || 0)} ca</strong></div>
            <div class="mem-kpi"><span>Lịch sử file hủy</span><strong>${Number(memInfo.suspicious_invalid_count || 0)} hủy / ${Number(memInfo.suspicious_valid_count || 0)} hợp lệ</strong></div>
          </div>
          <div class="mem-style-pills">${stylePillsHtml}</div>
          <div class="muted" style="font-size:12px;margin-top:6px">
            Khi chạy <strong>Gán nhãn</strong> và <strong>Biên soạn</strong>, hệ thống tự động dùng TF-IDF tiếng Việt chọn đúng các bài cũ tương đồng nhất (ưu tiên ca bạn từng sửa nhãn) để đưa vào prompt.
          </div>
        </section>

        <!-- PHẦN 2: SỔ TAY QUY TẮC RIÊNG (PHƯƠNG ÁN 3) -->
        <section class="mem-section">
          <div class="mem-sec-head">
            <h4>2. Sổ tay quy tắc đúc kết (Phương án 3)</h4>
            <button type="button" id="btn-mem-distill" class="btn btn-sm btn-primary" ${busyOp ? "disabled" : ""}
              title="Dùng ${escapeHtml(chain)} tổng hợp các ca sửa nhãn và bài duyệt thành quy tắc ngắn gọn (tốn 1 lượt Flash-Lite, 0 RPD model chính)">
              ${busyOp ? "⏳ Đang xử lý..." : "✨ Đúc kết quy tắc mới (Flash-Lite)"}
            </button>
          </div>
          <div class="mem-model-note">
            🔒 Model đúc kết khóa cứng: <strong>${escapeHtml(chain)}</strong> · <strong>0 RPD</strong> lên model chính (Hydrogen / 3.8 / 3.6).
            ${dr.updated_at ? ` · Cập nhật gần nhất: <em>${escapeHtml(dr.updated_at)}</em> (${escapeHtml(dr.model_used || "thủ công")})` : ""}
          </div>
          ${dr.summary ? `<div class="mem-distill-summary">💡 ${escapeHtml(dr.summary)}</div>` : ""}
          <label class="chk-inline" style="margin:8px 0;font-size:13px">
            <input type="checkbox" id="chk-mem-rules-enabled" ${dr.enabled !== false ? "checked" : ""} ${busyOp ? "disabled" : ""}>
            <strong>Áp dụng Sổ tay quy tắc này vào prompt Gán nhãn &amp; Biên soạn</strong>
          </label>
          <div class="mem-rules-grid">
            <div>
              <label for="txt-mem-label-rules" class="mem-label">Quy tắc phân loại nhãn (mỗi dòng 1 quy tắc):</label>
              <textarea id="txt-mem-label-rules" rows="6" spellcheck="false" placeholder="Chưa có quy tắc nhãn. Bấm '✨ Đúc kết quy tắc mới' hoặc tự nhập mỗi dòng 1 quy tắc...">${escapeHtml(labelRulesText)}</textarea>
            </div>
            <div>
              <label for="txt-mem-abs-rules" class="mem-label">Quy tắc biên soạn chung (mỗi dòng 1 quy tắc):</label>
              <textarea id="txt-mem-abs-rules" rows="6" spellcheck="false" placeholder="Chưa có quy tắc biên soạn. Bấm '✨ Đúc kết quy tắc mới' hoặc tự nhập mỗi dòng 1 quy tắc...">${escapeHtml(absRulesText)}</textarea>
            </div>
          </div>
          ${styleRulesSummaryHtml}
          <div style="margin-top:8px;display:flex;justify-content:flex-end">
            <button type="button" id="btn-mem-save-rules" class="btn btn-sm" ${busyOp ? "disabled" : ""}>💾 Lưu chỉnh sửa quy tắc</button>
          </div>
        </section>

        <!-- PHẦN 3: TỰ HỌC CẢNH BÁO FILE NGHI HỦY (PHƯƠNG ÁN 2) -->
        <section class="mem-section">
          <div class="mem-sec-head">
            <h4>3. Tự học cảnh báo File nghi hủy (Phương án 2 — Offline 0 API)</h4>
            <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
              <label class="chk-inline" style="margin:0;font-size:12.5px">
                <input type="checkbox" id="chk-mem-cal-enabled" ${memInfo.calibration_enabled !== false ? "checked" : ""} ${busyOp ? "disabled" : ""}>
                Tự hạ luật mềm hay báo oan
              </label>
              <button type="button" id="btn-mem-reset-cal" class="btn btn-sm" ${busyOp ? "disabled" : ""}
                title="Đặt lại thống kê báo nhầm để bật lại toàn bộ luật mềm">↺ Bật lại các luật mềm</button>
            </div>
          </div>
          <div class="muted" style="font-size:12px;margin-bottom:8px">
            Luật mềm tự động hạ khi đánh giá ≥ ${Number(memInfo.calibration_min_samples || 6)} lần và tỉ lệ đúng ≤ ${Math.round(Number(memInfo.calibration_max_precision || 0.25) * 100)}%. Các bài bạn bấm <strong>⛔ Đánh dấu hủy</strong> được dùng để đối chiếu và tự động gắn cờ <code>[Học từ bài đã hủy]</code> cho bài mới tương tự.
          </div>
          <table class="mem-table">
            <thead>
              <tr>
                <th>Luật cảnh báo</th>
                <th style="width:90px;text-align:center">Báo đúng (Hủy)</th>
                <th style="width:105px;text-align:center">Báo nhầm (Hợp lệ)</th>
                <th style="width:90px;text-align:center">Tỉ lệ đúng</th>
                <th style="width:160px;text-align:center">Trạng thái</th>
              </tr>
            </thead>
            <tbody>${ruleStatsRows}</tbody>
          </table>

          <h5 style="margin:12px 0 6px 0;font-size:13px">Các mẫu nghi hủy / hủy thủ công đã ghi nhớ gần đây (${recentSusp.length}):</h5>
          <table class="mem-table">
            <thead>
              <tr>
                <th style="width:130px">File</th>
                <th style="width:95px">Quyết định</th>
                <th style="width:180px">Lý do / Luật</th>
                <th>Đoạn trích</th>
                <th style="width:76px;text-align:center">Thao tác</th>
              </tr>
            </thead>
            <tbody>${recentSuspRows}</tbody>
          </table>
        </section>
      </div>
    `;

    const btnBackfill = $("btn-mem-backfill");
    if (btnBackfill) {
      btnBackfill.addEventListener("click", async () => {
        busyOp = true;
        renderContent();
        try {
          const res = await api("/api/memory/backfill", { method: "POST", body: JSON.stringify({}) });
          memInfo = { ...memInfo, ...(res.summary || {}) };
          statusBanner = {
            tone: "ok",
            title: "Đã quét nạp lịch sử từ work/",
            message: `Nạp thêm ${res.imported_approved || 0} bài đã duyệt và ${res.imported_suspicious || 0} quyết định file nghi hủy.`,
          };
          await loadFileList(true);
        } catch (err) {
          statusBanner = { tone: "err", title: "Lỗi quét nạp", message: err.message };
        } finally {
          busyOp = false;
          renderContent();
        }
      });
    }

    const btnDistill = $("btn-mem-distill");
    if (btnDistill) {
      btnDistill.addEventListener("click", async () => {
        busyOp = true;
        statusBanner = {
          tone: "info",
          title: "Đang đúc kết quy tắc bằng Flash-Lite...",
          message: `Đang gọi ${chain} (0 RPD model chính)...`,
        };
        renderContent();
        try {
          const res = await api("/api/memory/distill", { method: "POST", body: JSON.stringify({}) });
          memInfo = { ...memInfo, ...(res.summary || {}) };
          if (res.rpd_status) renderRpdStatus(res.rpd_status);
          statusBanner = {
            tone: "ok",
            title: `Đã đúc kết xong bằng ${res.model_used || "Flash-Lite"} (${res.duration_s || 0}s)`,
            message: "Sổ tay quy tắc đã được lưu và bật tự động cho các lần chạy sau.",
          };
          await loadFileList(true);
        } catch (err) {
          statusBanner = { tone: "err", title: "Không thể đúc kết quy tắc", message: err.message };
        } finally {
          busyOp = false;
          renderContent();
        }
      });
    }

    const btnSaveRules = $("btn-mem-save-rules");
    if (btnSaveRules) {
      btnSaveRules.addEventListener("click", async () => {
        busyOp = true;
        const enabledVal = $("chk-mem-rules-enabled") ? $("chk-mem-rules-enabled").checked : true;
        const lblRules = parseLines($("txt-mem-label-rules") ? $("txt-mem-label-rules").value : "");
        const absRules = parseLines($("txt-mem-abs-rules") ? $("txt-mem-abs-rules").value : "");
        renderContent();
        try {
          const res = await api("/api/memory/rules", {
            method: "POST",
            body: JSON.stringify({
              enabled: enabledVal,
              label_rules: lblRules,
              abstract_rules: absRules,
            }),
          });
          memInfo = { ...memInfo, ...(res.summary || {}) };
          statusBanner = {
            tone: "ok",
            title: "Đã lưu Sổ tay quy tắc",
            message: `${lblRules.length} quy tắc nhãn, ${absRules.length} quy tắc biên soạn (${enabledVal ? "đang bật" : "đang tắt"}).`,
          };
          await loadFileList(true);
        } catch (err) {
          statusBanner = { tone: "err", title: "Lỗi lưu quy tắc", message: err.message };
        } finally {
          busyOp = false;
          renderContent();
        }
      });
    }

    const chkCal = $("chk-mem-cal-enabled");
    if (chkCal) {
      chkCal.addEventListener("change", async () => {
        busyOp = true;
        const nextVal = chkCal.checked;
        renderContent();
        try {
          const res = await api("/api/memory/suspicious/calibration", {
            method: "POST",
            body: JSON.stringify({ enabled: nextVal }),
          });
          memInfo = { ...memInfo, ...(res.summary || {}) };
          statusBanner = {
            tone: "ok",
            title: nextVal ? "Đã bật tự hiệu chỉnh luật mềm" : "Đã tắt tự hiệu chỉnh luật mềm",
            message: "",
          };
          await loadFileList(true);
        } catch (err) {
          statusBanner = { tone: "err", title: "Lỗi cập nhật", message: err.message };
        } finally {
          busyOp = false;
          renderContent();
        }
      });
    }

    const btnResetCal = $("btn-mem-reset-cal");
    if (btnResetCal) {
      btnResetCal.addEventListener("click", async () => {
        busyOp = true;
        renderContent();
        try {
          const res = await api("/api/memory/suspicious/reset-calibration", {
            method: "POST",
            body: JSON.stringify({}),
          });
          memInfo = { ...memInfo, ...(res.summary || {}) };
          statusBanner = {
            tone: "ok",
            title: "Đã đặt lại hiệu chỉnh",
            message: "Toàn bộ luật mềm nghi hủy đã được bật trở lại.",
          };
          await loadFileList(true);
        } catch (err) {
          statusBanner = { tone: "err", title: "Lỗi đặt lại", message: err.message };
        } finally {
          busyOp = false;
          renderContent();
        }
      });
    }

    body.querySelectorAll("button[data-mem-del-susp]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const stem = btn.dataset.memDelSusp;
        if (!stem) return;
        busyOp = true;
        renderContent();
        try {
          const res = await api("/api/memory/suspicious/delete", {
            method: "POST",
            body: JSON.stringify({ stem }),
          });
          memInfo = { ...memInfo, ...(res.summary || {}) };
          statusBanner = {
            tone: "ok",
            title: `Đã gỡ ${stem}.docx khỏi lịch sử học nghi hủy`,
            message: "",
          };
          await loadFileList(true);
        } catch (err) {
          statusBanner = { tone: "err", title: "Lỗi xóa mẫu", message: err.message };
        } finally {
          busyOp = false;
          renderContent();
        }
      });
    });
  };

  try {
    memInfo = await api("/api/memory");
    renderContent();
  } catch (err) {
    body.innerHTML = `<div class="mem-banner mem-banner-err">Không tải được thông tin bộ nhớ: ${escapeHtml(err.message)}</div>`;
  }
}
