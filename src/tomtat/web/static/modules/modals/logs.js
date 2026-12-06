// Hộp thoại Nhật ký gọi AI (Gemini / Proxy Web) thời gian thực
import { STEP_NAMES_VI } from "../editor.js";
import { renderRpdStatus } from "../sidebar.js";
import { isStemBusy, store } from "../state.js";
import { $, api, escapeHtml, showToast } from "../utils.js";
import { setPreviewModalWide } from "./shell.js";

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
  if (action === "all_proxy_locked") {
    return {
      badge: "🔒 Đã bỏ qua (chưa gọi Proxy — toàn bộ tài khoản Proxy đang bị khóa tạm)",
      body: `🔒 Lượt gọi trên ${modelText} đã được dừng trước khi gửi lên Proxy vì toàn bộ tài khoản Proxy hiện đều đang ở trạng thái khóa tạm thủ công.`,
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

function resolveLogReasoningLevel(lg) {
  return String(
    lg?.reasoning_level ||
    lg?.reasoning_effort ||
    lg?.thinking_level ||
    lg?.generation_config?.thinking_level ||
    ""
  )
    .trim()
    .toLowerCase();
}

function buildReasoningLevelBadge(lg) {
  const level = resolveLogReasoningLevel(lg);
  if (!level) return "";
  let toneCls = "";
  if (level === "high" || level === "xhigh") {
    toneCls = " log-badge-reasoning-high";
  } else if (level === "medium") {
    toneCls = " log-badge-reasoning-medium";
  } else if (level === "low" || level === "minimal") {
    toneCls = " log-badge-reasoning-low";
  }
  const sourceField = lg?.reasoning_effort
    ? "reasoning_effort"
    : (lg?.thinking_level || lg?.generation_config?.thinking_level)
      ? "thinking_level"
      : "reasoning";
  const title = `Mức suy luận (${sourceField}): ${level}`;
  return ` <span class="badge log-badge-reasoning${toneCls}" title="${escapeHtml(title)}">🧠 ${escapeHtml(level)}</span>`;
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
    } else if (lg.action === "endpoint_refusal_failover") {
      stBadge = `<span style="color:#b45309;font-weight:700">🔄 ĐÃ CHUYỂN TÀI KHOẢN KHÁC (TK đang tạm nghỉ từ chối): ${escapeHtml(lg.error)}</span>`;
    } else if (lg.action === "endpoint_downgrade_retry") {
      stBadge = `<span style="color:#b45309;font-weight:700">🔄 HẠ CẤP THOÁNG QUA 1/2 (đã chuyển bài sang TK khỏe, chưa cách ly): ${escapeHtml(lg.error)}</span>`;
    } else if (lg.action === "endpoint_downgrade_cooldown" || lg.action === "endpoint_downgrade_probe_failover") {
      stBadge = `<span style="color:#b45309;font-weight:700">⏳ TẠM NGHỈ HẠ CẤP MODEL (tự thăm dò hồi phục): ${escapeHtml(lg.error)}</span>`;
    } else if (lg.action === "model_outage_fallback") {
      stBadge = `<span style="color:#b45309;font-weight:700">⚡ CHUYỂN SANG MODEL DỰ PHÒNG (mạch ngắt nghẽn): ${escapeHtml(lg.error)}</span>`;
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
    } else if (lg.action === "endpoint_missing_reasoning_cooldown" || lg.action === "endpoint_missing_reasoning_probe_failover") {
      stBadge = `<span style="color:#b45309;font-weight:700">⏳ TẠM NGHỈ THIẾU THINKING (tự thăm dò mỗi 10 phút): ${escapeHtml(lg.error)}</span>`;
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
  const reasoningBadge = buildReasoningLevelBadge(lg);

  return `
    <strong>[${escapeHtml(lg.started_at)}]</strong>
    Bước: <strong>${escapeHtml(stepVi)}</strong> (${tryDesc})
    · Model: <strong style="color:#1d4ed8">${escapeHtml(lg.model)}</strong>${overrideBadge}${reasoningBadge}${keyBadge}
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

  const reasoningLevel = resolveLogReasoningLevel(lg);
  const reasoningBlock =
    !lg.in_progress && lg.reasoning_text
      ? `<details open style="margin-bottom:8px">
           <summary style="cursor:pointer;font-size:12px;color:#6d28d9;font-weight:600">🧠 Tóm tắt suy luận (${lg.reasoning_text.length} ký tự${reasoningLevel ? ` · mức ${escapeHtml(reasoningLevel)}` : ""})</summary>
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
              if (ep.manual_locked) {
                if (ep.active_stem) {
                  return `<span class="log-ep-badge is-locked" title="${escapeHtml(ep.disabled_reason || "Đang hoàn tất lượt cuối rồi khóa tạm")}">⏳🔒 ${escapeHtml(tag)} → <strong>${escapeHtml(ep.active_stem)}.docx</strong> (sắp khóa)</span>`;
                }
                const whenTxt = ep.unlock_at_vi ? ` (mở ${ep.unlock_at_vi})` : "";
                return `<span class="log-ep-badge is-locked" title="${escapeHtml(ep.disabled_reason || "Đang khóa tạm thủ công")}">🔒 ${escapeHtml(tag)}: Đang khóa${escapeHtml(whenTxt)}</span>`;
              }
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
      lg.model || "",
      resolveLogReasoningLevel(lg),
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

