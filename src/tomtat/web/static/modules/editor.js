// Quản lý khung soạn thảo: hiển thị văn bản, chọn câu, kiểm tra cơ học, lưu nháp, chạy lại AI, duyệt xuất
import {
  deleteFiles,
  getEffectiveAllowedWorkers,
  isApprovedStatus,
  loadFileList,
  pendingFiles,
  registerSelectFileHandler,
  registerStopFileHandler,
  registerSyncRerunButtonsHandler,
  renderFileList,
  renderRpdStatus,
  sortFiles,
  syncActiveFileItem,
  syncRunningProgressBar,
} from "./sidebar.js";
import { formatPauseVi, isStemBusy, isStemOutageQueued, isStemQueued, isStemRunning, store } from "./state.js";
import { $, api, escapeHtml, showToast, withPreservedScroll } from "./utils.js";

let checkTimer = null;
let _autoSaveSeq = 0;
let _previewVersionHandler = null;
let _ensureTrackingHandler = null;
let _lastRenderedStem = null;
let _selectFileReqSeq = 0;
let _skipNextAiControls = false;
let _approvingInFlight = false;

export const STEP_NAMES_VI = {
  inspect: "Đọc cấu trúc",
  label: "Gán nhãn",
  label_extract: "Gán nhãn & Trích chọn",
  extract: "Trích chọn",
  extract_abstract: "Trích chọn & Biên soạn",
  from_extract: "Từ Trích chọn → hết",
  abstract: "Biên soạn",
  from_abstract: "Từ Biên soạn → hết",
  judge: "Chấm G-Eval",
  all: "Chạy lại cả bài",
};

const STALE_PART_NAMES_VI = {
  extract: "Bản trích chọn",
  abstract: "Bản biên soạn",
  judge: "Điểm G-Eval",
};

export const VERSION_SOURCE_VI = {
  "ai:pipeline": "🤖 AI toàn bài",
  "ai:label": "🤖 AI gán nhãn",
  "ai:label_extract": "🤖 AI gán nhãn & trích chọn",
  "ai:extract": "🤖 AI trích chọn",
  "ai:extract_abstract": "🤖 AI trích chọn & biên soạn",
  "ai:from_extract": "🤖 AI từ trích chọn → hết",
  "ai:abstract": "🤖 AI biên soạn",
  "ai:from_abstract": "🤖 AI từ biên soạn → hết",
  "ai:judge": "🤖 AI chấm G-Eval",
  user: "👤 Lưu thủ công",
  approve: "✅ Đã duyệt",
  restore: "↩ Khôi phục",
  "auto:before_ai": "🛡 Tự lưu trước AI",
  "auto:before_restore": "🛡 Tự lưu trước rollback",
};

export function registerPreviewVersionHandler(fn) {
  _previewVersionHandler = fn;
}

export function registerEnsureTrackingHandler(fn) {
  _ensureTrackingHandler = fn;
}

export function formatVersionTime(isoStr) {
  if (!isoStr) return "";
  const m = String(isoStr).match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2}:\d{2})/);
  if (m) return `${m[4]} ${m[3]}/${m[2]}`;
  return String(isoStr);
}

function formatVerTag(ver) {
  return `v${String(Number(ver || 0)).padStart(3, "0")}`;
}

function versionSourceClass(src) {
  const s = String(src || "");
  if (s.startsWith("ai:")) return "ver-badge-src-ai";
  if (s === "user") return "ver-badge-src-user";
  if (s === "approve") return "ver-badge-src-approve";
  if (s === "restore") return "ver-badge-src-restore";
  if (s.startsWith("auto:")) return "ver-badge-src-auto";
  return "";
}

function normalizeSelectionsSig(selObj) {
  if (!selObj || typeof selObj !== "object") return "";
  return Object.keys(selObj)
    .sort()
    .map((k) => {
      const nums = Array.from(selObj[k] || [])
        .map((x) => Number(x))
        .filter((n) => !Number.isNaN(n))
        .sort((a, b) => a - b);
      return nums.length ? `${k}:${nums.join(",")}` : "";
    })
    .filter(Boolean)
    .join(";");
}

function currentEditorContentSig() {
  const styleEl = $("sel-style");
  const extEl = $("txt-extract");
  const absEl = $("txt-abstract");
  const judge = store.CURRENT_STATE ? store.CURRENT_STATE.judge || null : null;
  const selObj = {};
  for (const [k, setObj] of Object.entries(store.SELECTIONS || {})) {
    selObj[k] = Array.from(setObj || []);
  }
  return [
    (styleEl ? styleEl.value : "").trim(),
    normalizeSelectionsSig(selObj),
    (extEl ? extEl.value : "").trim(),
    (absEl ? absEl.value : "").trim(),
    judge ? JSON.stringify(judge) : "",
  ].join("\n§\n");
}

function snapshotContentSig(snap) {
  if (!snap) return "";
  const lb = (snap.label || {}).value || "";
  const ex = snap.extract || {};
  const ab = snap.abstract || {};
  const judge = snap.judge || null;
  return [
    String(lb).trim(),
    normalizeSelectionsSig(ex.selections || {}),
    String(ex.text || "").trim(),
    String(ab.text || "").trim(),
    judge ? JSON.stringify(judge) : "",
  ].join("\n§\n");
}

function editorHasContent() {
  const styleVal = ($("sel-style") ? $("sel-style").value : "").trim();
  const extVal = ($("txt-extract") ? $("txt-extract").value : "").trim();
  const absVal = ($("txt-abstract") ? $("txt-abstract").value : "").trim();
  const hasSel = Object.values(store.SELECTIONS || {}).some((s) => s && s.size > 0);
  const hasJudge = Boolean(store.CURRENT_STATE && store.CURRENT_STATE.judge);
  return Boolean(styleVal || extVal || absVal || hasSel || hasJudge);
}

export function hasUnsavedVersionChanges() {
  if (!store.CURRENT_STEM) return false;
  const versions = store.CURRENT_VERSIONS || [];
  if (!versions.length) return editorHasContent();
  return currentEditorContentSig() !== snapshotContentSig(versions[0]);
}

export function computePrevRollbackTarget() {
  const versions = store.CURRENT_VERSIONS || [];
  if (!versions.length) return null;
  const curSig = currentEditorContentSig();
  if (curSig !== snapshotContentSig(versions[0])) {
    return versions[0];
  }
  const curV = Number((store.CURRENT_STATE || {}).current_version || 0);
  let older = curV > 0 ? versions.filter((v) => Number(v.version || 0) < curV) : versions.slice(1);
  if (!older.length) older = versions.slice(1);
  if (!older.length) return null;
  for (const v of older) {
    if (snapshotContentSig(v) !== curSig) return v;
  }
  return older[0];
}

export async function selectFile(stem, opts = {}) {
  if (!stem) return;
  clearTimeout(checkTimer);
  ++_autoSaveSeq;
  const reqSeq = ++_selectFileReqSeq;
  const prevStem = store.CURRENT_STEM;
  if (!opts.onlyIfCurrent && !opts.silent) {
    store.CURRENT_STEM = stem;
    if (!opts.skipSidebarRender) {
      syncActiveFileItem();
    }
  }
  try {
    const data = await api(`/api/file/${encodeURIComponent(stem)}`);
    if (reqSeq !== _selectFileReqSeq) {
      return;
    }
    if (opts.onlyIfCurrent && store.CURRENT_STEM && store.CURRENT_STEM !== stem) {
      return;
    }
    store.CURRENT_STEM = stem;
    store.CURRENT_STATE = data.state;
    store.CURRENT_UNITS = data.units;
    store.CUSTOM_EDITED = Boolean((store.CURRENT_STATE.extract || {}).custom_edited);
    initSelectionsFromState();
    if (!opts.skipSidebarRender) {
      if (!syncActiveFileItem()) {
        renderFileList();
      }
    }
    renderEditor(data.versions || []);
  } catch (err) {
    if (reqSeq === _selectFileReqSeq && !opts.onlyIfCurrent && !opts.silent && prevStem && prevStem !== stem) {
      store.CURRENT_STEM = prevStem;
      if (!opts.skipSidebarRender) {
        syncActiveFileItem();
      }
    }
    if (!opts.silent) {
      showToast(err.message, true);
    }
  }
}

// Đăng ký handler với sidebar để tránh vòng lặp phụ thuộc trực tiếp
registerSelectFileHandler(selectFile);
registerSyncRerunButtonsHandler(syncRerunButtonsState);
registerStopFileHandler(stopFileAI);

export function initSelectionsFromState() {
  store.SELECTIONS = {};
  if (!store.CURRENT_UNITS) return;
  for (const d of store.CURRENT_UNITS.docs || []) {
    store.SELECTIONS[d.n] = new Set();
  }
  const saved = (store.CURRENT_STATE.extract || {}).selections || {};
  let hasAny = false;
  for (const [k, arr] of Object.entries(saved)) {
    const dn = Number(k);
    if (!store.SELECTIONS[dn]) store.SELECTIONS[dn] = new Set();
    for (const id of arr || []) {
      store.SELECTIONS[dn].add(Number(id));
      hasAny = true;
    }
  }
  if (!hasAny && store.CURRENT_STATE.checks && store.CURRENT_STATE.checks.matched_units) {
    for (const u of store.CURRENT_STATE.checks.matched_units) {
      if (!store.SELECTIONS[u.doc]) store.SELECTIONS[u.doc] = new Set();
      store.SELECTIONS[u.doc].add(Number(u.id));
    }
  }
}

function buildStalePromptHtml(staleSteps, staleReason, isRunning) {
  const hasExt = staleSteps.includes("extract");
  const hasAbs = staleSteps.includes("abstract");
  const hasJudge = staleSteps.includes("judge");
  const reasonStr = String(staleReason || "");
  const isLabelReason =
    reasonStr.startsWith("Nhãn phong cách") || reasonStr.startsWith("Đã gán nhãn phong cách");
  const reasonPrefix = reasonStr ? `${escapeHtml(reasonStr)}. ` : "";
  const disAttr = isRunning ? "disabled" : "";
  const styleVal = (
    ($("sel-style") && $("sel-style").value) ||
    ((store.CURRENT_STATE && store.CURRENT_STATE.label && store.CURRENT_STATE.label.value) || "")
  ).trim();

  let question = "";
  const buttons = [];
  if (hasExt && hasAbs) {
    question = `${reasonPrefix}Bạn có muốn AI chỉnh lại luôn <strong>Bản trích chọn</strong>, <strong>Bản biên soạn</strong> và tự chấm <strong>G-Eval</strong> không?`;
    buttons.push(
      `<button type="button" class="btn btn-sm btn-warn-action" data-stale-rerun="from_extract" ${disAttr}>🤖 Chỉnh lại từ Trích chọn → hết</button>`
    );
    buttons.push(
      `<button type="button" class="btn btn-sm" data-stale-rerun="from_abstract" ${disAttr}>🤖 Chỉ chỉnh lại từ Biên soạn → hết</button>`
    );
  } else if (hasAbs) {
    const basisNote = styleVal
      ? `Vì <strong>Bản biên soạn</strong> được tổng hợp dựa trên cả phong cách <em>${escapeHtml(styleVal)}</em> và <strong>Bản trích chọn</strong>`
      : `Vì <strong>Bản biên soạn</strong> được tổng hợp dựa trên cả <strong>Phong cách chức năng</strong> và <strong>Bản trích chọn</strong>`;
    if (isLabelReason) {
      question = `${reasonPrefix}<strong>Bản trích chọn</strong> không phụ thuộc phong cách nên có thể giữ nguyên. ${basisNote}, bạn chỉ cần chỉnh lại (tự sửa bên dưới hoặc dùng AI) <strong>Bản biên soạn</strong>. Bạn có muốn AI viết lại luôn (kèm chấm G-Eval nếu đạt kiểm tra cơ học) không?`;
    } else {
      question = `${reasonPrefix}${basisNote}, bạn nên chỉnh lại (tự sửa bên dưới hoặc dùng AI) <strong>Bản biên soạn</strong>. Bạn có muốn AI viết lại luôn (kèm chấm G-Eval nếu đạt kiểm tra cơ học) không?`;
    }
    buttons.push(
      `<button type="button" class="btn btn-sm btn-warn-action" data-stale-rerun="from_abstract" ${disAttr}>🤖 Chỉnh lại từ Biên soạn → hết</button>`
    );
  } else if (hasExt) {
    question = `${reasonPrefix}Bạn có muốn AI chỉnh lại luôn <strong>Bản trích chọn</strong> không?`;
    buttons.push(
      `<button type="button" class="btn btn-sm btn-warn-action" data-stale-rerun="extract" ${disAttr}>🤖 Chỉnh lại Bản trích chọn</button>`
    );
  } else if (hasJudge) {
    question = `${reasonPrefix}Bạn có muốn AI chấm lại <strong>G-Eval</strong> không?`;
    buttons.push(
      `<button type="button" class="btn btn-sm btn-warn-action" data-stale-rerun="judge" ${disAttr}>🤖 Chấm lại G-Eval</button>`
    );
  } else {
    const partNames = staleSteps.map((s) => STALE_PART_NAMES_VI[s] || STEP_NAMES_VI[s] || s);
    question = `${reasonPrefix}Cần kiểm tra/chỉnh sửa lại những phần khác: ${escapeHtml(partNames.join(", "))}.`;
  }
  buttons.push(
    `<button type="button" class="btn btn-sm btn-stale-dismiss" data-stale-dismiss="1" ${disAttr}>Giữ nguyên (không sửa)</button>`
  );
  return `
    <div class="stale-action-box">
      <div>• ${question}</div>
      <div class="stale-action-buttons">${buttons.join("")}</div>
    </div>
  `;
}

function bindStalePromptActions(container) {
  if (!container) return;
  container.querySelectorAll("button[data-stale-rerun]").forEach((btn) => {
    btn.addEventListener("click", () => rerunStep(btn.dataset.staleRerun));
  });
  container.querySelectorAll("button[data-stale-dismiss]").forEach((btn) => {
    btn.addEventListener("click", () => dismissStalePrompt());
  });
}

function isCurrentSuspiciousBlocked(st = store.CURRENT_STATE) {
  return Boolean(st && ((st.is_suspicious && st.suspicious_decision !== "valid") || st.suspicious_decision === "invalid"));
}

const MANUAL_DISCARD_REASONS = [
  "Không có nội dung chính",
  "Quảng cáo / Spam / Biên lai",
  "Danh sách / Bảng số liệu / Đường link",
  "Rác / Lỗi OCR / Ký tự lạ",
  "Lặp câu / Cắt đoạn vụn",
  "Quá ngắn / Thiếu thông tin",
];

export function openManualDiscardModal() {
  if (!store.CURRENT_STEM || !store.CURRENT_STATE) return;
  const stem = store.CURRENT_STEM;
  if (isStemBusy(stem)) {
    showToast(`File ${stem}.docx đang chạy AI, vui lòng đợi hoàn tất.`, true);
    return;
  }
  const old = $("manual-discard-modal");
  if (old) old.remove();

  const st = store.CURRENT_STATE;
  const alreadyApproved = isApprovedStatus(st.status);
  const modal = document.createElement("div");
  modal.id = "manual-discard-modal";
  modal.className = "modal";
  modal.innerHTML = `
    <div class="modal-backdrop" id="discard-modal-bg"></div>
    <div class="modal-box discard-modal-box">
      <div class="modal-header">
        <h3>⛔ Đánh dấu hủy bài — ${escapeHtml(st.file || `${stem}.docx`)}</h3>
        <button type="button" id="btn-close-discard-modal" class="btn btn-sm">Đóng</button>
      </div>
      <div class="modal-body">
        ${alreadyApproved ? `<div class="discard-warn-approved">⚠️ File này đang ở cột <strong>Đã duyệt</strong>. Xác nhận hủy sẽ chuyển file về cột Chờ duyệt (trạng thái Đã hủy) và chặn xuất lại.</div>` : ""}
        <div class="muted" style="font-size:12.5px">
          Chọn nhanh nhóm lý do hủy hoặc nhập ghi chú (tùy chọn). Hệ thống sẽ chặn chạy AI / chặn duyệt xuất và <strong>lưu vào lịch sử tự học</strong> để tự cảnh báo nếu các lần sau gặp bài tương tự:
        </div>
        <div id="discard-reason-chips" class="discard-chips">
          ${MANUAL_DISCARD_REASONS.map((r) => `<button type="button" class="discard-chip" data-reason="${escapeHtml(r)}">${escapeHtml(r)}</button>`).join("")}
        </div>
        <input id="manual-discard-note" type="text" class="discard-note-input" maxlength="240"
          placeholder="Nhập lý do hủy cụ thể (tùy chọn — có thể để trống)..." value="${escapeHtml(st.suspicious_note || "")}">
        <div class="split-modal-footer">
          <button type="button" id="btn-cancel-discard" class="btn btn-sm">Quay lại</button>
          <button type="button" id="btn-confirm-discard" class="btn btn-sm btn-susp-invalid">⛔ Xác nhận hủy bài &amp; Lưu học</button>
        </div>
      </div>
    </div>
  `;
  document.body.appendChild(modal);

  const closeModal = () => modal.remove();
  $("discard-modal-bg").addEventListener("click", closeModal);
  $("btn-close-discard-modal").addEventListener("click", closeModal);
  $("btn-cancel-discard").addEventListener("click", closeModal);

  const noteInput = $("manual-discard-note");
  const chipsBox = $("discard-reason-chips");
  const syncChips = () => {
    const val = (noteInput.value || "").trim().toLowerCase();
    chipsBox.querySelectorAll(".discard-chip").forEach((c) => {
      c.classList.toggle("active", val === (c.dataset.reason || "").toLowerCase());
    });
  };
  chipsBox.querySelectorAll(".discard-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      const r = chip.dataset.reason || "";
      noteInput.value = noteInput.value.trim() === r ? "" : r;
      syncChips();
      noteInput.focus();
    });
  });
  noteInput.addEventListener("input", syncChips);

  const doConfirm = async () => {
    const confirmBtn = $("btn-confirm-discard");
    if (confirmBtn) confirmBtn.disabled = true;
    const note = (noteInput.value || "").trim();
    closeModal();
    await submitSuspiciousDecision("invalid", { note });
  };
  $("btn-confirm-discard").addEventListener("click", doConfirm);
  noteInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      doConfirm();
    }
  });
  syncChips();
  setTimeout(() => noteInput.focus(), 0);
}

export function renderSuspiciousBanner() {
  const banner = $("suspicious-review-banner");
  const manualBtn = $("btn-manual-discard");
  const st = store.CURRENT_STATE;
  const isBusy = isStemBusy(store.CURRENT_STEM);
  const decision = (st && st.suspicious_decision) || "";
  const isSusp = Boolean(st && st.is_suspicious);

  if (manualBtn) {
    const showManualBtn = Boolean(st && decision !== "invalid" && !(isSusp && !decision));
    manualBtn.classList.toggle("hidden", !showManualBtn);
    manualBtn.disabled = isBusy;
  }

  if (!banner) return;
  if (!st || (!isSusp && decision !== "invalid")) {
    banner.className = "suspicious-review-banner hidden";
    banner.innerHTML = "";
    return;
  }
  const disAttr = isBusy ? "disabled" : "";
  const reasons = Array.isArray(st.suspicious_reasons) ? st.suspicious_reasons : [];
  const suspNote = String(st.suspicious_note || "").trim();
  const reasonsHtml = reasons.length
    ? reasons.map((r) => `<div>• ${escapeHtml(r)}</div>`).join("")
    : suspNote
      ? `<div>• Lý do hủy thủ công: <strong>${escapeHtml(suspNote)}</strong></div>`
      : `<div>• Người duyệt đã đánh dấu hủy bài thủ công (đã lưu vào lịch sử tự học để tự cảnh báo file tương tự lần sau).</div>`;

  if (decision === "valid") {
    banner.className = "suspicious-review-banner is-valid";
    banner.innerHTML = `
      <div class="suspicious-review-title">✅ ĐÃ XÁC NHẬN FILE HỢP LỆ — Được phép chạy AI</div>
      <div class="suspicious-review-reasons">Cảnh báo nghi hủy ban đầu: ${escapeHtml(reasons.join(" · ") || "có dấu hiệu bất thường")}</div>
      <div class="suspicious-review-actions">
        <button type="button" class="btn btn-sm" data-susp-act="reset" ${disAttr}>↩ Đặt lại trạng thái chờ xem xét</button>
      </div>
    `;
  } else if (decision === "invalid" && !isSusp) {
    banner.className = "suspicious-review-banner is-invalid";
    banner.innerHTML = `
      <div class="suspicious-review-title">⛔ ĐÃ ĐÁNH DẤU HỦY BÀI (THỦ CÔNG) — Chặn chạy AI &amp; Chặn duyệt xuất</div>
      <div class="suspicious-review-reasons">${reasonsHtml}</div>
      <div class="suspicious-review-actions">
        <button type="button" class="btn btn-sm btn-susp-valid" data-susp-act="reset" ${disAttr}>↩ Bỏ đánh dấu hủy (khôi phục bình thường)</button>
        <button type="button" class="btn btn-sm btn-danger-outline" data-susp-act="delete" ${disAttr}>🗑 Xóa file</button>
      </div>
    `;
  } else if (decision === "invalid") {
    const noteLine = suspNote ? `<div>• Ghi chú người duyệt: <strong>${escapeHtml(suspNote)}</strong></div>` : "";
    banner.className = "suspicious-review-banner is-invalid";
    banner.innerHTML = `
      <div class="suspicious-review-title">⛔ ĐÃ ĐÁNH DẤU KHÔNG HỢP LỆ (HỦY BÀI) — Chặn chạy AI</div>
      <div class="suspicious-review-reasons">${reasonsHtml}${noteLine}</div>
      <div class="suspicious-review-actions">
        <button type="button" class="btn btn-sm btn-susp-valid" data-susp-act="valid" ${disAttr}>✅ Đổi ý: Hợp lệ (cho chạy AI)</button>
        <button type="button" class="btn btn-sm" data-susp-act="reset" ${disAttr}>↩ Xem xét lại</button>
        <button type="button" class="btn btn-sm btn-danger-outline" data-susp-act="delete" ${disAttr}>🗑 Xóa file</button>
      </div>
    `;
  } else {
    banner.className = "suspicious-review-banner is-pending";
    banner.innerHTML = `
      <div class="suspicious-review-title">⚠️ FILE NGHI HỦY — KHÔNG CHẠY AI TỰ ĐỘNG</div>
      <div class="suspicious-review-reasons">${reasonsHtml}</div>
      <div>Hãy đọc nội dung văn bản gốc ở cột bên dưới, sau đó tự quyết định file này có hợp lệ để chạy AI hay không:</div>
      <div class="suspicious-review-actions">
        <button type="button" class="btn btn-sm btn-susp-valid-run" data-susp-act="valid-and-run" ${disAttr}>✅ Hợp lệ &amp; Chạy AI ngay</button>
        <button type="button" class="btn btn-sm btn-susp-valid" data-susp-act="valid" ${disAttr}>✓ Xác nhận hợp lệ (để chạy sau)</button>
        <button type="button" class="btn btn-sm btn-susp-invalid" data-susp-act="invalid" ${disAttr}>⛔ Không hợp lệ (Hủy bài)</button>
        <button type="button" class="btn btn-sm btn-danger-outline" data-susp-act="delete" ${disAttr}>🗑 Xóa file</button>
      </div>
    `;
  }

  banner.querySelectorAll("button[data-susp-act]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const act = btn.dataset.suspAct;
      const stem = store.CURRENT_STEM;
      if (!stem || isStemBusy(stem)) return;
      if (act === "valid-and-run") {
        submitSuspiciousDecision("valid", { runAfter: true });
      } else if (act === "valid") {
        submitSuspiciousDecision("valid");
      } else if (act === "invalid") {
        submitSuspiciousDecision("invalid");
      } else if (act === "reset") {
        submitSuspiciousDecision("");
      } else if (act === "delete") {
        deleteFiles("selected", [stem], `Bạn có chắc muốn xóa file '${stem}.docx'?`);
      }
    });
  });
}

export async function submitSuspiciousDecision(decision, opts = {}) {
  if (!store.CURRENT_STEM) return;
  const stem = store.CURRENT_STEM;
  if (isStemBusy(stem)) {
    showToast(`File ${stem}.docx đang chạy AI, vui lòng đợi hoàn tất.`, true);
    return;
  }
  try {
    const bodyPayload = { decision };
    if (opts && opts.note) {
      bodyPayload.note = String(opts.note).trim();
    }
    const data = await api(`/api/file/${encodeURIComponent(stem)}/suspicious-decision`, {
      method: "POST",
      body: JSON.stringify(bodyPayload),
    });
    if (store.CURRENT_STEM === stem && data.state) {
      store.CURRENT_STATE = data.state;
      store.CURRENT_UNITS = data.units || store.CURRENT_UNITS;
      initSelectionsFromState();
      renderEditor(data.versions || store.CURRENT_VERSIONS || []);
    }
    await loadFileList(true);
    if (decision === "valid") {
      const stAfter = data.state || store.CURRENT_STATE || {};
      const stStatus = String(stAfter.status || "");
      const needsAiRun = stStatus !== "da_co_nhap" && !isApprovedStatus(stStatus);
      if (data.enqueued_in_batch) {
        showToast(
          `✓ Đã xác nhận ${stem}.docx hợp lệ — đã tự động xếp vào hàng đợi chạy AI hàng loạt!`
        );
        if (_ensureTrackingHandler) {
          _ensureTrackingHandler();
        }
      } else if (opts.runAfter || (opts.runAfter !== false && needsAiRun)) {
        showToast(`✓ Đã xác nhận ${stem}.docx hợp lệ — đang bắt đầu chạy AI...`);
        _skipNextAiControls = true;
        try {
          await rerunStep("all", stem);
        } finally {
          _skipNextAiControls = false;
        }
      } else {
        showToast(`✓ Đã xác nhận ${stem}.docx hợp lệ — file này giờ có thể chạy AI.`);
      }
    } else if (decision === "invalid") {
      showToast(`⛔ Đã đánh dấu ${stem}.docx là HỦY BÀI và lưu vào lịch sử tự học — chặn chạy AI & duyệt xuất.`, "warn");
    } else {
      showToast(`Đã bỏ đánh dấu / đặt lại trạng thái cho ${stem}.docx (và gỡ khỏi lịch sử học nghi hủy).`);
    }
  } catch (err) {
    showToast(err.message, true);
  }
}

export function renderFlagsAndStale() {
  const st = store.CURRENT_STATE;
  if (!st) return;
  renderSuspiciousBanner();
  const staleSteps = Array.isArray(st.stale_steps) ? st.stale_steps : [];
  const staleSet = new Set(staleSteps);
  const isRunning = isStemBusy(store.CURRENT_STEM);

  const syncStaleCard = (cardId, badgeId, stepKey) => {
    const card = $(cardId);
    const badge = $(badgeId);
    const isStale = staleSet.has(stepKey);
    if (card) card.classList.toggle("card-stale", isStale);
    if (badge) badge.classList.toggle("hidden", !isStale);
  };
  syncStaleCard("card-extract", "stale-badge-extract", "extract");
  syncStaleCard("card-abstract", "stale-badge-abstract", "abstract");
  syncStaleCard("judge-card", "stale-badge-judge", "judge");

  const staleReasonStr = String(st.stale_reason || "");
  const isLabelReason =
    staleReasonStr.startsWith("Nhãn phong cách") || staleReasonStr.startsWith("Đã gán nhãn phong cách");
  const promptHtml = staleSteps.length ? buildStalePromptHtml(staleSteps, st.stale_reason, isRunning) : "";

  const normalFlags = [...(st.flags || [])];
  const fbox = $("flags-box");
  if (fbox) {
    if (normalFlags.length || staleSteps.length) {
      fbox.classList.remove("hidden");
      const flagsHtml = normalFlags.map((x) => `<div>• ${escapeHtml(x)}</div>`).join("");
      fbox.innerHTML = flagsHtml + promptHtml;
      bindStalePromptActions(fbox);
    } else {
      fbox.classList.add("hidden");
      fbox.innerHTML = "";
    }
  }

  const inlinePrompt = $("label-stale-prompt");
  if (inlinePrompt) {
    if (staleSet.has("extract") || ((staleSet.has("abstract") || staleSet.has("judge")) && isLabelReason)) {
      inlinePrompt.classList.remove("hidden");
      inlinePrompt.innerHTML = promptHtml;
      bindStalePromptActions(inlinePrompt);
    } else {
      inlinePrompt.classList.add("hidden");
      inlinePrompt.innerHTML = "";
    }
  }

  const abstractPrompt = $("abstract-stale-prompt");
  if (abstractPrompt) {
    if (!staleSet.has("extract") && staleSet.has("abstract") && !isLabelReason) {
      abstractPrompt.classList.remove("hidden");
      abstractPrompt.innerHTML = promptHtml;
      bindStalePromptActions(abstractPrompt);
    } else {
      abstractPrompt.classList.add("hidden");
      abstractPrompt.innerHTML = "";
    }
  }
}

export async function dismissStalePrompt() {
  if (!store.CURRENT_STEM) return;
  await autoSaveSilent({ dismissStale: true, refreshFlags: true });
}

export async function onStyleChange() {
  clearTimeout(checkTimer);
  syncVersionControls();
  await runLiveCheck();
  await autoSaveSilent({ refreshFlags: true, refreshLabel: true });
}

function setStepBadge(elId, modelName) {
  const el = $(elId);
  if (!el) return;
  if (modelName) {
    el.textContent = `🤖 ${modelName}`;
    el.style.background = "#dbeafe";
    el.style.color = "#1e40af";
    el.classList.remove("hidden");
  } else {
    el.textContent = "";
    el.classList.add("hidden");
  }
}

export function renderSummaryMeta(st, u) {
  if (!st || !u || !$("cur-meta")) return;
  const nDocs = (u.docs || []).length;
  const lb = st.label || {};
  const isManualLabel = Boolean(lb.manual_edited || lb.confidence === "thu_cong");
  const mLabel = isManualLabel ? "" : lb.model_used;
  const mExt = (st.extract || {}).model_used;
  const mAbs = (st.abstract || {}).model_used;
  const mJudge = (st.judge || {}).model_used;
  const modelParts = [];
  if (mLabel) modelParts.push(`Nhãn: ${mLabel}`);
  else if (isManualLabel && (mExt || mAbs)) modelParts.push("Nhãn: thủ công");
  if (mExt) modelParts.push(`Trích: ${mExt}`);
  if (mAbs) modelParts.push(`Biên soạn: ${mAbs}`);
  if (mJudge) modelParts.push(`G-Eval: ${mJudge}`);
  const modelSummary = modelParts.length
    ? ` · 🤖 Model đã chạy: ${modelParts.join(" | ")}`
    : st.model_used
      ? ` · 🤖 Model: ${st.model_used}`
      : "";
  $("cur-meta").textContent = `${nDocs > 1 ? "Đa văn bản" : "Đơn văn bản"} (${nDocs} văn bản, ${u.budget.total_words} từ gốc)${modelSummary}`;
}

export function renderLabelSection(st, opts = {}) {
  const lb = (st && st.label) || {};
  const isManual = Boolean(lb.manual_edited || lb.confidence === "thu_cong");
  setStepBadge("model-badge-label", isManual ? "" : lb.model_used);
  if (!opts.skipSelectValue && $("sel-style")) {
    $("sel-style").value = lb.value || "";
  }
  const confEl = $("label-conf");
  if (confEl) {
    if (isManual) {
      confEl.textContent = "👤 Người duyệt chỉnh sửa";
      confEl.title = lb.ai_confidence ? `Độ chắc chắn ban đầu của AI: ${lb.ai_confidence}` : "";
    } else {
      confEl.textContent = lb.confidence ? `Độ chắc chắn: ${lb.confidence}` : "Chưa có độ chắc chắn";
      confEl.title = "";
    }
  }
  if ($("label-reason")) {
    $("label-reason").textContent = lb.reason || "";
  }
  const perDocDiv = $("label-per-doc");
  if (perDocDiv) {
    if (!isManual && lb.per_doc && lb.per_doc.length > 1) {
      perDocDiv.innerHTML = lb.per_doc
        .map((p) => `<div>- Văn bản ${p.doc} (${p.words} từ): <strong>${escapeHtml(p.label)}</strong> — ${escapeHtml(p.reason || "")}</div>`)
        .join("");
    } else {
      perDocDiv.innerHTML = "";
    }
  }
}

export function renderEditor(versions) {
  $("empty-state").classList.add("hidden");
  $("editor-pane").classList.remove("hidden");

  const st = store.CURRENT_STATE;
  const u = store.CURRENT_UNITS;
  $("cur-filename").textContent = st.file;
  const mExt = (st.extract || {}).model_used;
  const mAbs = (st.abstract || {}).model_used;
  renderSummaryMeta(st, u);

  const pill = $("cur-status");
  pill.textContent = st.status_vi;
  pill.className = `status-pill st-${st.status}`;

  renderFlagsAndStale();

  $("query-box").textContent = u.query || "(Không có câu truy vấn)";
  $("budget-hint").textContent =
    `Ngân sách trích chọn: ${u.budget.extract_min}–${u.budget.extract_max} từ (nhắm ${u.budget.extract_target_low}–${u.budget.extract_target_high} từ, lý tưởng ~${u.budget.extract_target_mid} từ)`;

  $("ai-extract-ref").textContent = u.ai_extract || "(trống)";
  $("ai-abstract-ref").textContent = u.ai_abstract || "(trống)";

  setStepBadge("model-badge-extract", mExt);
  setStepBadge("model-badge-abstract", mAbs);
  renderLabelSection(st);

  $("txt-extract").value = (st.extract || {}).text || "";
  $("txt-abstract").value = (st.abstract || {}).text || "";
  const stemChanged = _lastRenderedStem !== st.stem;
  if (stemChanged) {
    if ($("version-note")) $("version-note").value = "";
    if ($("ai-note")) $("ai-note").value = "";
    _lastRenderedStem = st.stem;
  }
  syncAiRerunControlsUI();

  renderDocsUnits({ preserveScroll: !stemChanged });
  renderChecks(st.checks);
  renderJudge(st.judge);
  renderVersions(versions, { resetScroll: stemChanged });
  syncRerunButtonsState();
}

export function renderDocsUnits(opts = {}) {
  const box = $("docs-container");
  if (!box) return;
  withPreservedScroll(
    box,
    () => {
      box.innerHTML = "";
      const frag = typeof document.createDocumentFragment === "function" ? document.createDocumentFragment() : null;
      const target = frag || box;
      for (const d of store.CURRENT_UNITS.docs || []) {
        const selSet = store.SELECTIONS[d.n] || new Set();
        const block = document.createElement("div");
        block.className = "doc-block";
        const head = document.createElement("div");
        head.className = "doc-header";
        head.innerHTML = `
          <span>Văn bản ${d.n} (${d.words} từ, ${d.units.length} câu/đề mục)</span>
          <span>
            <button class="btn btn-sm" data-doc-act="all" data-doc="${d.n}">Chọn hết</button>
            <button class="btn btn-sm" data-doc-act="none" data-doc="${d.n}">Bỏ hết</button>
          </span>
        `;
        block.appendChild(head);

        for (const unit of d.units) {
          const row = document.createElement("div");
          const checked = selSet.has(unit.id);
          row.className = "unit-item" + (checked ? " selected" : "");
          row.dataset.doc = d.n;
          row.dataset.uid = unit.id;
          const canSplit = String(unit.text || "").trim().length >= 6;
          row.innerHTML = `
            <label class="unit-main">
              <input type="checkbox" ${checked ? "checked" : ""}>
              <span class="unit-id">[${unit.id}] (${unit.words}w)</span>
              <span class="unit-text">${escapeHtml(unit.text)}</span>
            </label>
            ${
              canSplit
                ? `<button type="button" class="btn-unit-split" title="Tách câu [${unit.id}] thành 2 câu">✂</button>`
                : ""
            }
          `;
          const cb = row.querySelector("input");
          cb.addEventListener("change", () => onToggleUnit(d.n, unit.id, cb.checked));
          const splitBtn = row.querySelector(".btn-unit-split");
          if (splitBtn) {
            splitBtn.disabled = isStemBusy(store.CURRENT_STEM);
            splitBtn.addEventListener("click", (e) => {
              e.preventDefault();
              e.stopPropagation();
              openSplitUnitModal(d.n, unit);
            });
          }
          block.appendChild(row);
        }
        target.appendChild(block);
      }
      if (frag) box.appendChild(frag);
      box.querySelectorAll("button[data-doc-act]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const dn = Number(btn.dataset.doc);
          const act = btn.dataset.docAct;
          const docObj = store.CURRENT_UNITS.docs.find((x) => x.n === dn);
          if (!docObj) return;
          store.SELECTIONS[dn] = act === "all" ? new Set(docObj.units.map((u) => u.id)) : new Set();
          assembleFromSelections();
        });
      });
    },
    { reset: !opts.preserveScroll }
  );
}

export async function onToggleUnit(docN, unitId, isChecked) {
  if (!store.SELECTIONS[docN]) store.SELECTIONS[docN] = new Set();
  if (isChecked) store.SELECTIONS[docN].add(unitId);
  else store.SELECTIONS[docN].delete(unitId);
  await assembleFromSelections();
}

function countWordsRough(text) {
  return String(text || "")
    .trim()
    .split(/\s+/)
    .filter((t) => /[\p{L}\p{N}_]/u.test(t)).length;
}

function detectSplitCandidates(text) {
  const s = String(text || "");
  const found = [];
  const seen = new Set();
  const addPos = (pos) => {
    if (pos <= 2 || pos >= s.length - 2) return;
    const left = s.slice(0, pos).trim();
    const right = s.slice(pos).trim();
    if (!left || !right) return;
    if (seen.has(pos)) return;
    seen.add(pos);
    found.push({
      pos,
      leftTail: left.length > 26 ? `…${left.slice(-26)}` : left,
      rightHead: right.length > 28 ? `${right.slice(0, 28)}…` : right,
    });
  };
  const patterns = [
    /[.!?…]["”’')\]]*\s+/g,
    /[.!?…]["”’')\]]*(?=\p{Lu})/gu,
    /;\s+/g,
  ];
  for (const re of patterns) {
    let m;
    while ((m = re.exec(s)) !== null) {
      addPos(m.index + m[0].length);
    }
  }
  found.sort((a, b) => a.pos - b.pos);
  return found.slice(0, 12);
}

export function openSplitUnitModal(docN, unit) {
  if (!store.CURRENT_STEM) return;
  if (isStemBusy(store.CURRENT_STEM)) {
    showToast(`File ${store.CURRENT_STEM}.docx đang chạy AI, vui lòng đợi hoàn tất.`, true);
    return;
  }
  const text = String(unit.text || "");
  if (text.length < 4) return;

  const old = $("split-unit-modal");
  if (old) old.remove();

  const candidates = detectSplitCandidates(text);
  let selectedPos = candidates.length ? candidates[0].pos : Math.floor(text.length / 2);

  const modal = document.createElement("div");
  modal.id = "split-unit-modal";
  modal.className = "modal";
  modal.innerHTML = `
    <div class="modal-backdrop" id="split-modal-bg"></div>
    <div class="modal-box split-modal-box">
      <div class="modal-header">
        <h3>✂ Tách câu [${unit.id}] (Văn bản ${docN})</h3>
        <button type="button" id="btn-close-split-modal" class="btn btn-sm">Đóng</button>
      </div>
      <div class="modal-body">
        <div class="muted" style="font-size:12.5px">
          Chọn nhanh mốc gợi ý bên dưới, hoặc click đặt con trỏ vào đúng vị trí muốn tách trong ô văn bản:
        </div>
        <div id="split-suggestions" class="split-suggestions"></div>
        <textarea id="split-cursor-input" class="split-cursor-input" rows="4" readonly></textarea>
        <div class="split-preview-grid">
          <div class="split-preview-box">
            <h4>Câu 1 mới — [${unit.id}] (<span id="split-w1">0</span>w)</h4>
            <div id="split-p1"></div>
          </div>
          <div class="split-preview-box">
            <h4>Câu 2 mới — [${unit.id + 1}] (<span id="split-w2">0</span>w)</h4>
            <div id="split-p2"></div>
          </div>
        </div>
        <div class="split-modal-footer">
          <button type="button" id="btn-cancel-split" class="btn btn-sm">Hủy</button>
          <button type="button" id="btn-confirm-split" class="btn btn-sm btn-primary">✂ Tách thành 2 câu</button>
        </div>
      </div>
    </div>
  `;
  document.body.appendChild(modal);

  const closeModal = () => modal.remove();
  $("split-modal-bg").addEventListener("click", closeModal);
  $("btn-close-split-modal").addEventListener("click", closeModal);
  $("btn-cancel-split").addEventListener("click", closeModal);

  const inp = $("split-cursor-input");
  inp.value = text;
  const sugBox = $("split-suggestions");
  const confirmBtn = $("btn-confirm-split");

  const updatePreview = (pos) => {
    const clamped = Math.max(1, Math.min(text.length - 1, Number(pos) || 1));
    selectedPos = clamped;
    const left = text.slice(0, clamped).trim();
    const right = text.slice(clamped).trim();
    $("split-p1").textContent = left || "(trống)";
    $("split-p2").textContent = right || "(trống)";
    $("split-w1").textContent = String(countWordsRough(left));
    $("split-w2").textContent = String(countWordsRough(right));
    confirmBtn.disabled = !left || !right;
    sugBox.querySelectorAll(".split-chip").forEach((chip) => {
      chip.classList.toggle("active", Number(chip.dataset.pos) === clamped);
    });
  };

  if (candidates.length) {
    for (const c of candidates) {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "split-chip";
      chip.dataset.pos = String(c.pos);
      chip.innerHTML = `${escapeHtml(c.leftTail)} <strong>|</strong> ${escapeHtml(c.rightHead)}`;
      chip.title = "Bấm để chọn vị trí tách này (bấm đúp để tách ngay)";
      chip.addEventListener("click", () => {
        updatePreview(c.pos);
        inp.focus();
        inp.setSelectionRange(c.pos, c.pos);
      });
      chip.addEventListener("dblclick", () => {
        updatePreview(c.pos);
        confirmBtn.click();
      });
      sugBox.appendChild(chip);
    }
  } else {
    sugBox.innerHTML = `<span class="muted" style="font-size:12px">Không tìm thấy dấu câu gợi ý — hãy click đặt con trỏ vào vị trí muốn tách trong ô bên dưới.</span>`;
  }

  const syncFromCursor = () => {
    const pos = inp.selectionStart;
    if (pos > 0 && pos < text.length) {
      updatePreview(pos);
    }
  };
  inp.addEventListener("click", syncFromCursor);
  inp.addEventListener("keyup", syncFromCursor);

  confirmBtn.addEventListener("click", async () => {
    const stem = store.CURRENT_STEM;
    if (!stem) return;
    confirmBtn.disabled = true;
    try {
      const data = await api(`/api/file/${encodeURIComponent(stem)}/units/split`, {
        method: "POST",
        body: JSON.stringify({
          doc: docN,
          unit_id: unit.id,
          split_pos: selectedPos,
        }),
      });
      store.CURRENT_STATE = data.state;
      store.CURRENT_UNITS = data.units;
      initSelectionsFromState();
      renderSummaryMeta(store.CURRENT_STATE, store.CURRENT_UNITS);
      if (store.CURRENT_UNITS && store.CURRENT_UNITS.budget && $("budget-hint")) {
        const b = store.CURRENT_UNITS.budget;
        $("budget-hint").textContent =
          `Ngân sách trích chọn: ${b.extract_min}–${b.extract_max} từ (nhắm ${b.extract_target_low}–${b.extract_target_high} từ, lý tưởng ~${b.extract_target_mid} từ)`;
      }
      renderDocsUnits({ preserveScroll: true });
      renderChecks(data.checks);
      syncVersionControls();
      closeModal();
      const pair = data.new_unit_ids || [unit.id, unit.id + 1];
      showToast(`✓ Đã tách câu [${pair[0]}] thành [${pair[0]}] và [${pair[1]}].`);
    } catch (err) {
      confirmBtn.disabled = false;
      showToast(err.message, true);
    }
  });

  updatePreview(selectedPos);
  setTimeout(() => {
    inp.focus();
    inp.setSelectionRange(selectedPos, selectedPos);
  }, 0);
}

export async function resplitUnitsFromDocx() {
  if (!store.CURRENT_STEM) return;
  const stem = store.CURRENT_STEM;
  if (isStemBusy(stem)) {
    showToast(`File ${stem}.docx đang chạy AI, vui lòng đợi hoàn tất.`, true);
    return;
  }
  const btn = $("btn-resplit-units");
  if (btn) btn.disabled = true;
  try {
    const data = await api(`/api/file/${encodeURIComponent(stem)}/units/resplit`, {
      method: "POST",
      body: JSON.stringify({}),
    });
    store.CURRENT_STATE = data.state;
    store.CURRENT_UNITS = data.units;
    initSelectionsFromState();
    renderSummaryMeta(store.CURRENT_STATE, store.CURRENT_UNITS);
    if (store.CURRENT_UNITS && store.CURRENT_UNITS.budget && $("budget-hint")) {
      const b = store.CURRENT_UNITS.budget;
      $("budget-hint").textContent =
        `Ngân sách trích chọn: ${b.extract_min}–${b.extract_max} từ (nhắm ${b.extract_target_low}–${b.extract_target_high} từ, lý tưởng ~${b.extract_target_mid} từ)`;
    }
    renderDocsUnits({ preserveScroll: true });
    renderChecks(data.checks);
    syncVersionControls();
    const oldN = Number(data.old_unit_count || 0);
    const newN = Number(data.new_unit_count || 0);
    showToast(
      oldN === newN
        ? `✓ Đã kiểm tra tách lại câu (${newN} câu — không thay đổi số câu).`
        : `✓ Đã tách lại câu từ file gốc: ${oldN} → ${newN} câu (giữ nguyên bản nháp).`
    );
  } catch (err) {
    showToast(err.message, true);
  } finally {
    if (btn) btn.disabled = isStemBusy(store.CURRENT_STEM);
  }
}

export function selectionsPayload() {
  const out = {};
  for (const [k, setObj] of Object.entries(store.SELECTIONS)) {
    out[k] = Array.from(setObj).sort((a, b) => a - b);
  }
  return out;
}

export async function assembleFromSelections() {
  if (!store.CURRENT_STEM) return;
  try {
    const data = await api(`/api/file/${encodeURIComponent(store.CURRENT_STEM)}/assemble`, {
      method: "POST",
      body: JSON.stringify({
        selections: selectionsPayload(),
        style: $("sel-style").value,
        abstract: $("txt-abstract").value,
      }),
    });
    store.CUSTOM_EDITED = false;
    $("txt-extract").value = data.extract || "";
    renderDocsUnits({ preserveScroll: true });
    renderChecks(data.checks);
    syncVersionControls();
    await autoSaveSilent();
  } catch (err) {
    showToast(err.message, true);
  }
}

export function scheduleCheck() {
  clearTimeout(checkTimer);
  checkTimer = setTimeout(async () => {
    await runLiveCheck();
    await autoSaveSilent();
  }, 300);
}

export async function runLiveCheck() {
  if (!store.CURRENT_STEM) return;
  try {
    const data = await api(`/api/file/${encodeURIComponent(store.CURRENT_STEM)}/check`, {
      method: "POST",
      body: JSON.stringify({
        style: $("sel-style").value,
        extract: $("txt-extract").value,
        abstract: $("txt-abstract").value,
      }),
    });
    if (data.checks && data.checks.matched_units) {
      store.SELECTIONS = {};
      for (const d of store.CURRENT_UNITS.docs || []) store.SELECTIONS[d.n] = new Set();
      for (const u of data.checks.matched_units) {
        if (!store.SELECTIONS[u.doc]) store.SELECTIONS[u.doc] = new Set();
        store.SELECTIONS[u.doc].add(Number(u.id));
      }
      updateUnitHighlights();
    }
    renderChecks(data.checks);
    syncVersionControls();
  } catch (err) {
    showToast(err.message, true);
  }
}

export function updateUnitHighlights() {
  document.querySelectorAll(".unit-item").forEach((el) => {
    const dn = Number(el.dataset.doc);
    const uid = Number(el.dataset.uid);
    const on = store.SELECTIONS[dn] && store.SELECTIONS[dn].has(uid);
    el.classList.toggle("selected", Boolean(on));
    const cb = el.querySelector("input");
    if (cb) cb.checked = Boolean(on);
  });
}

export function renderChecks(chk) {
  if (!chk) return;
  const m = chk.metrics || {};
  $("m-total").textContent = m.total_words ?? 0;
  $("m-ext").textContent = m.extract_words ?? 0;
  $("ext-word-inline").textContent = m.extract_words ?? 0;
  $("m-compress").textContent = m.compress !== undefined ? `${(m.compress * 100).toFixed(1)}%` : "0%";
  $("m-abs").textContent = m.abstract_words ?? 0;
  $("abs-word-inline").textContent = m.abstract_words ?? 0;

  const t = m.abstract_targets || {};
  if (t.short_max !== undefined) {
    const hint = t.allow_longer
      ? `Cần ≤ ${t.short_max} từ hoặc ≥ ${t.long_min} từ`
      : `Mục tiêu: ${t.short_low}–${t.short_high} từ (tối đa ${t.short_max} từ)`;
    $("m-abs-target").textContent = `≤ ${t.short_max} từ (nên ${t.short_low}–${t.short_high})`;
    $("abs-target-inline").textContent = hint;
  }

  $("m-ratio-label").textContent = `Tỉ lệ ${m.ratio_name || "B/T"}`;
  $("m-ratio").textContent = m.ratio !== undefined ? `${(m.ratio * 100).toFixed(1)}%` : "—";
  const editStr = m.edit !== undefined ? m.edit.toFixed(2) : "—";
  const covStr = m.coverage !== undefined ? `${(m.coverage * 100).toFixed(0)}%` : "—";
  $("m-edit-cov").textContent = `${editStr} / ${covStr}`;

  if ($("m-rouge2")) {
    const r2 = m.rouge2_est;
    $("m-rouge2").textContent = r2 !== undefined ? `${r2.toFixed(2)}%` : "—";
    $("m-rouge2").style.color = r2 !== undefined ? (r2 >= 33.0 ? "#047857" : "#b91c1c") : "";
  }
  if ($("m-bart")) {
    const bs = m.bartscore_est;
    $("m-bart").textContent = bs !== undefined ? bs.toFixed(2) : "—";
    $("m-bart").style.color = bs !== undefined ? (bs >= -2.56 ? "#047857" : "#b91c1c") : "";
  }
  if ($("m-geval")) {
    const jAvg = store.CURRENT_STATE && store.CURRENT_STATE.judge && store.CURRENT_STATE.judge.average;
    const hasAiJudge = typeof jAvg === "number" && !Number.isNaN(jAvg);
    const ge = hasAiJudge ? jAvg : m.geval_est;
    const hasGe = ge !== undefined && ge !== null && !Number.isNaN(Number(ge));
    const suffix = hasAiJudge ? " (AI)" : " (tạm tính)";
    $("m-geval").textContent = hasGe ? `${Number(ge).toFixed(2)}${suffix}` : "—";
    $("m-geval").style.color = hasGe ? (Number(ge) >= 4.25 ? "#047857" : "#b91c1c") : "";
  }

  const sents = chk.extract_sentences || [];
  const badVerb = sents.filter((s) => s.status === "not_verbatim").length;
  const badOrd = sents.filter((s) => s.status === "out_of_order").length;
  const partialCut = sents.filter((s) => s.status === "lead_cut" || s.status === "partial").length;
  const vbar = $("verbatim-bar");
  if (!sents.length) {
    vbar.innerHTML = `<span class="muted">Chưa có câu trích chọn.</span>`;
  } else if (badVerb || badOrd) {
    vbar.innerHTML = `<span style="color:#b91c1c;font-weight:600">⚠ Có ${badVerb} câu/đoạn không nguyên văn, ${badOrd} câu/đoạn sai thứ tự!</span>`;
  } else {
    vbar.innerHTML = `<span style="color:#047857">✓ Tất cả ${sents.length} đoạn/câu đều nguyên văn và đúng thứ tự gốc${partialCut ? ` (${partialCut} đoạn trích lọc phần ý chính trong câu)` : ""}.</span>`;
  }

  const list = $("issues-list");
  list.innerHTML = "";
  const suspDec = (store.CURRENT_STATE && store.CURRENT_STATE.suspicious_decision) || m.suspicious_decision || "";
  const isSuspConfirmedValid = suspDec === "valid";
  const isSuspIssue = (iss) =>
    Boolean(iss && (iss.code === "suspicious_file" || (iss.message && iss.message.includes("[CẢNH BÁO HỦY BÀI]"))));
  const rawIssues = chk.issues || [];
  const issues = isSuspConfirmedValid ? rawIssues.filter((iss) => !isSuspIssue(iss)) : rawIssues;
  const showSuspBanner = Boolean((m.is_suspicious && !isSuspConfirmedValid) || suspDec === "invalid");

  if (showSuspBanner) {
    const banner = document.createElement("div");
    const suspNote = (store.CURRENT_STATE && store.CURRENT_STATE.suspicious_note) || "";
    const reasonsStr =
      (m.suspicious_reasons || []).join(" · ") ||
      (suspNote ? `Người duyệt đánh dấu hủy thủ công (${suspNote})` : "Người duyệt đã đánh dấu hủy bài thủ công");
    if (suspDec === "invalid") {
      banner.className = "alert-suspicious";
      banner.innerHTML = `⛔ <strong>ĐÃ ĐÁNH DẤU HỦY BÀI:</strong> ${escapeHtml(reasonsStr)}.`;
    } else {
      banner.className = "alert-suspicious";
      banner.innerHTML = `⚠️ <strong>CẢNH BÁO HỦY BÀI:</strong> ${escapeHtml(reasonsStr)}. Người duyệt hãy xem kỹ nội dung trước khi quyết định!`;
    }
    list.appendChild(banner);
  }

  if (!issues.length && !showSuspBanner) {
    list.innerHTML = `<div class="issue-item issue-ok">✓ Không có lỗi hay cảnh báo cơ học.</div>`;
  } else {
    for (const iss of issues) {
      const div = document.createElement("div");
      const isSusp = isSuspIssue(iss);
      div.className = `issue-item issue-${iss.level}${isSusp ? " issue-suspicious" : ""}`;
      div.textContent = `[${iss.level_vi}] ${iss.message}`;
      list.appendChild(div);
    }
  }
  const approveBtn = $("btn-approve");
  if (approveBtn) {
    approveBtn.disabled = isStemBusy(store.CURRENT_STEM) || (chk.n_errors || 0) > 0 || suspDec === "invalid";
  }
}

export function renderJudge(j) {
  const card = $("judge-card");
  const box = $("judge-content");
  setStepBadge("model-badge-judge", j && j.model_used);
  if (!j || j.average === undefined) {
    card.classList.add("hidden");
    return;
  }
  card.classList.remove("hidden");
  const issuesHtml = (j.issues || []).length
    ? `<ul>${j.issues.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul>`
    : `<div class="muted">Không phát hiện vấn đề nội dung.</div>`;
  box.innerHTML = `
    <div><strong>Trung bình: ${j.average} / 5.0</strong>
      (Phù hợp: ${j.relevance} · Liền mạch: ${j.coherence} · Nhất quán: ${j.consistency} · Trôi chảy: ${j.fluency})
      ${j.rewritten ? '<span class="badge">Đã tự viết lại 1 lần</span>' : ""}
    </div>
    <div class="small-mt">${escapeHtml(j.summary || "")}</div>
    ${issuesHtml}
  `;
}

export function syncVersionControls() {
  const versions = store.CURRENT_VERSIONS || [];
  const curVer = Number((store.CURRENT_STATE || {}).current_version || 0);
  const dirty = hasUnsavedVersionChanges();
  const prevTarget = computePrevRollbackTarget();
  const isRunning = isStemBusy(store.CURRENT_STEM);

  const badge = $("cur-version-badge");
  if (badge) {
    badge.textContent = curVer > 0 ? formatVerTag(curVer) : versions.length ? formatVerTag(versions[0].version) : "Chưa lưu";
  }
  const dirtyEl = $("version-dirty-badge");
  if (dirtyEl) {
    dirtyEl.classList.toggle("hidden", !dirty);
  }
  const cntEl = $("versions-count");
  if (cntEl) cntEl.textContent = String(versions.length);
  const cntBtnEl = $("versions-count-btn");
  if (cntBtnEl) cntBtnEl.textContent = String(versions.length);

  const btnSave = $("btn-save");
  if (btnSave) btnSave.disabled = isRunning || !store.CURRENT_STEM;

  const btnPrev = $("btn-rollback-prev");
  if (btnPrev) {
    if (prevTarget) {
      const targetTag = formatVerTag(prevTarget.version);
      btnPrev.disabled = isRunning;
      btnPrev.textContent = `↩ Rollback về ${targetTag}`;
      btnPrev.title = `Quay lại phiên bản ${targetTag} (${VERSION_SOURCE_VI[prevTarget.source] || prevTarget.source || ""})`;
    } else {
      btnPrev.disabled = true;
      btnPrev.textContent = "↩ Rollback version trước";
      btnPrev.title = "Chưa có phiên bản trước đó để rollback";
    }
  }

  const ul = $("versions-list");
  if (ul) {
    ul.querySelectorAll("button[data-ver-restore]").forEach((btn) => {
      const vNum = Number(btn.dataset.verRestore || 0);
      const isExactCurrent = !dirty && curVer > 0 && vNum === curVer;
      btn.disabled = isRunning || isExactCurrent;
      btn.textContent = isExactCurrent ? "Đang dùng" : "↩ Rollback";
    });
  }
}

export function renderVersions(versions, opts = {}) {
  store.CURRENT_VERSIONS = Array.isArray(versions) ? versions : [];
  const ul = $("versions-list");
  if (!ul) {
    syncVersionControls();
    return;
  }
  withPreservedScroll(
    ul,
    () => {
      ul.innerHTML = "";
      const list = store.CURRENT_VERSIONS;
      const curVer = Number((store.CURRENT_STATE || {}).current_version || 0);
      const dirty = hasUnsavedVersionChanges();

      if (!list.length) {
        ul.innerHTML = `<li class="muted" style="padding:8px 4px">Chưa có version nào được lưu cho file này. Bấm <strong>💾 Lưu version</strong> hoặc chạy AI để tạo mốc đầu tiên.</li>`;
        syncVersionControls();
        return;
      }

      for (const v of list) {
        const vNum = Number(v.version || 0);
        const vTag = formatVerTag(vNum);
        const isExactCurrent = !dirty && curVer > 0 && vNum === curVer;
        const srcLabel = VERSION_SOURCE_VI[v.source] || v.source || "Nháp";
        const srcCls = versionSourceClass(v.source);
        const extraApproveBadge =
          v.approved && v.source !== "approve"
            ? '<span class="badge ver-badge-src ver-badge-src-approve">✅ Đã duyệt</span>'
            : "";
        const lbVal = (v.label || {}).value || "(chưa nhãn)";
        const ew = (v.extract || {}).words ?? 0;
        const aw = (v.abstract || {}).words ?? 0;
        const chk = v.checks_summary || {};
        const chkTxt = chk.ok === true ? "✓ Đạt" : chk.ok === false ? `✕ ${chk.n_errors || 0} lỗi` : "—";
        const modelTxt = v.model_used || (v.abstract || {}).model_used || (v.extract || {}).model_used || "";
        const noteTxt = v.note ? ` · "${v.note}"` : "";

        const li = document.createElement("li");
        if (isExactCurrent) li.className = "ver-active";
        li.innerHTML = `
          <div class="ver-item-main">
            <div class="ver-item-head">
              <strong>${escapeHtml(vTag)}</strong>
              ${isExactCurrent ? '<span class="badge ver-badge-cur">Đang dùng</span>' : ""}
              <span class="badge ver-badge-src ${srcCls}">${escapeHtml(srcLabel)}</span>
              ${extraApproveBadge}
              <span class="muted">${escapeHtml(formatVersionTime(v.saved_at))}</span>
            </div>
            <div class="ver-item-meta">
              ${escapeHtml(lbVal)} · Trích ${ew}w · BSoạn ${aw}w · ${escapeHtml(chkTxt)}${modelTxt ? ` · 🤖 ${escapeHtml(modelTxt)}` : ""}${escapeHtml(noteTxt)}
            </div>
          </div>
          <div class="ver-item-actions">
            <button type="button" class="btn btn-sm" data-ver-preview="${vNum}" title="Xem nội dung &amp; so sánh với bản hiện tại">👁 Xem</button>
            <button type="button" class="btn btn-sm" data-ver-restore="${vNum}" ${isExactCurrent ? "disabled" : ""}>${isExactCurrent ? "Đang dùng" : "↩ Rollback"}</button>
          </div>
        `;
        const btnPrev = li.querySelector("button[data-ver-preview]");
        if (btnPrev) {
          btnPrev.addEventListener("click", () => {
            if (_previewVersionHandler) _previewVersionHandler(vNum);
          });
        }
        const btnRest = li.querySelector("button[data-ver-restore]");
        if (btnRest) {
          btnRest.addEventListener("click", () => restoreVersion(vNum));
        }
        ul.appendChild(li);
      }
      syncVersionControls();
    },
    { reset: Boolean(opts.resetScroll) }
  );
}

export async function autoSaveSilent(opts = {}) {
  if (!store.CURRENT_STEM) return;
  if (isStemBusy(store.CURRENT_STEM)) return;
  const seq = ++_autoSaveSeq;
  try {
    const body = {
      style: $("sel-style").value,
      extract: $("txt-extract").value,
      abstract: $("txt-abstract").value,
      selections: selectionsPayload(),
      custom_edited: store.CUSTOM_EDITED,
      auto_save: true,
      create_version: false,
    };
    if (opts.dismissStale) body.dismiss_stale = true;
    const data = await api(`/api/file/${encodeURIComponent(store.CURRENT_STEM)}/save`, {
      method: "POST",
      body: JSON.stringify(body),
    });
    if (seq !== _autoSaveSeq) return;
    if (
      data &&
      data.state &&
      store.CURRENT_STATE &&
      store.CURRENT_STATE.stem === store.CURRENT_STEM &&
      !isStemBusy(store.CURRENT_STEM)
    ) {
      const prevStale = JSON.stringify(store.CURRENT_STATE.stale_steps || []);
      const prevReason = store.CURRENT_STATE.stale_reason || null;
      const prevFlags = JSON.stringify(store.CURRENT_STATE.flags || []);
      const prevLabelSig = JSON.stringify(store.CURRENT_STATE.label || {});
      store.CURRENT_STATE.updated_at = data.state.updated_at;
      store.CURRENT_STATE.status = data.state.status;
      store.CURRENT_STATE.status_vi = data.state.status_vi;
      store.CURRENT_STATE.checks = data.state.checks;
      store.CURRENT_STATE.flags = data.state.flags || [];
      store.CURRENT_STATE.stale_steps = data.state.stale_steps || [];
      store.CURRENT_STATE.stale_reason = data.state.stale_reason || null;
      const curSelectVal = $("sel-style") ? $("sel-style").value : "";
      const respLabelVal = (data.state.label || {}).value || "";
      if (curSelectVal === respLabelVal) {
        store.CURRENT_STATE.label = data.state.label;
      }
      if (Array.isArray(data.versions)) {
        store.CURRENT_VERSIONS = data.versions;
      }
      syncVersionControls();
      const nextStale = JSON.stringify(store.CURRENT_STATE.stale_steps || []);
      const nextFlags = JSON.stringify(store.CURRENT_STATE.flags || []);
      const nextLabelSig = JSON.stringify(store.CURRENT_STATE.label || {});
      if (opts.refreshLabel || prevLabelSig !== nextLabelSig) {
        renderLabelSection(store.CURRENT_STATE, { skipSelectValue: true });
        renderSummaryMeta(store.CURRENT_STATE, store.CURRENT_UNITS);
      }
      if (
        opts.refreshFlags ||
        prevStale !== nextStale ||
        prevReason !== store.CURRENT_STATE.stale_reason ||
        prevFlags !== nextFlags
      ) {
        renderFlagsAndStale();
      }
    }
  } catch (_) {
    // Lưu ngầm không làm phiền người dùng
  }
}

export async function saveDraft() {
  if (!store.CURRENT_STEM) return;
  if (isStemBusy(store.CURRENT_STEM)) {
    showToast(`File ${store.CURRENT_STEM}.docx đang chạy hoặc đang chờ lượt AI, vui lòng đợi hoàn tất.`, true);
    return;
  }
  clearTimeout(checkTimer);
  ++_autoSaveSeq;
  const noteInput = $("version-note");
  const noteVal = noteInput ? noteInput.value.trim() : "";
  try {
    const data = await api(`/api/file/${encodeURIComponent(store.CURRENT_STEM)}/save`, {
      method: "POST",
      body: JSON.stringify({
        style: $("sel-style").value,
        extract: $("txt-extract").value,
        abstract: $("txt-abstract").value,
        selections: selectionsPayload(),
        custom_edited: store.CUSTOM_EDITED,
        note: noteVal,
        auto_save: false,
        create_version: true,
      }),
    });
    if (noteInput) noteInput.value = "";
    store.CURRENT_STATE = data.state;
    renderEditor(data.versions || []);
    await loadFileList(true);
    showToast(`✓ Đã lưu phiên bản ${formatVerTag(data.version)}.`);
  } catch (err) {
    showToast(err.message, true);
  }
}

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
  document.querySelectorAll(".btn-unit-split").forEach((b) => {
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
  const skipAiControls = _skipNextAiControls;
  _skipNextAiControls = false;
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
    clearTimeout(checkTimer);
    ++_autoSaveSeq;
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
          showToast(
            `⏳ Đang chạy đủ ${activeW}/${allowW} luồng AI — '${labelVi}'${modelTag} cho ${stem}.docx đã vào hàng chờ (#${store.QUEUED_POSITIONS[stem]}) và sẽ tự chạy khi 1 luồng hoàn thành.`,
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
      if (_ensureTrackingHandler) {
        _ensureTrackingHandler();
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

export async function restoreVersion(ver = null) {
  if (!store.CURRENT_STEM) return false;
  if (isStemBusy(store.CURRENT_STEM)) {
    showToast(`File ${store.CURRENT_STEM}.docx đang chạy hoặc đang chờ lượt AI, vui lòng đợi hoàn tất.`, true);
    return false;
  }
  clearTimeout(checkTimer);
  ++_autoSaveSeq;
  const payload = { version: ver };
  if (hasUnsavedVersionChanges()) {
    payload.style = $("sel-style").value;
    payload.extract = $("txt-extract").value;
    payload.abstract = $("txt-abstract").value;
    payload.selections = selectionsPayload();
    payload.custom_edited = store.CUSTOM_EDITED;
  }
  try {
    const data = await api(`/api/file/${encodeURIComponent(store.CURRENT_STEM)}/restore`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    store.CURRENT_STATE = data.state;
    store.CUSTOM_EDITED = Boolean((store.CURRENT_STATE.extract || {}).custom_edited);
    initSelectionsFromState();
    renderEditor(data.versions || []);
    await loadFileList(true);
    const restoredTag = formatVerTag(data.restored_from || ver);
    const newTag = formatVerTag(data.version);
    showToast(`✓ Đã rollback về ${restoredTag} (ghi thành ${newTag}).`);
    return true;
  } catch (err) {
    showToast(err.message, true);
    return false;
  }
}

export async function rollbackPreviousVersion() {
  if (!store.CURRENT_STEM) return false;
  const target = computePrevRollbackTarget();
  return await restoreVersion(target ? target.version : null);
}

export async function approveAndExport(confirmWarnings = false) {
  if (!store.CURRENT_STEM || _approvingInFlight) return;
  if (isStemBusy(store.CURRENT_STEM)) {
    showToast(`File ${store.CURRENT_STEM}.docx đang chạy hoặc đang chờ lượt AI, vui lòng đợi hoàn tất.`, true);
    return;
  }
  clearTimeout(checkTimer);
  ++_autoSaveSeq;
  const approvedStem = store.CURRENT_STEM;
  const prevPendingStems = pendingFiles().map((r) => r.file.replace(/\.docx$/i, ""));
  const prevIdx = prevPendingStems.indexOf(approvedStem);
  const approveBtn = $("btn-approve");
  _approvingInFlight = true;
  if (approveBtn) approveBtn.disabled = true;

  try {
    const data = await api(`/api/file/${encodeURIComponent(approvedStem)}/approve`, {
      method: "POST",
      body: JSON.stringify({
        style: $("sel-style").value,
        extract: $("txt-extract").value,
        abstract: $("txt-abstract").value,
        confirm_warnings: confirmWarnings,
        allow_overwrite_content: true,
      }),
    });
    if (data.need_confirm) {
      _approvingInFlight = false;
      syncRerunButtonsState();
      if (window.confirm(data.message)) {
        await approveAndExport(true);
      }
      return;
    }
    store.CURRENT_STATE = data.state;

    // Cập nhật ngay trạng thái file vừa duyệt trong bộ nhớ để xác định nhanh file kế tiếp
    const curRow = (store.FILES || []).find((r) => r.file.replace(/\.docx$/i, "") === approvedStem);
    if (curRow && data.state) {
      curRow.status = data.state.status;
      curRow.status_vi = data.state.status_vi;
      curRow.updated_at = data.state.updated_at;
      if (data.state.current_version !== undefined) {
        curRow.current_version = data.state.current_version;
      }
    }

    const predictedPendingStems = pendingFiles()
      .map((r) => r.file.replace(/\.docx$/i, ""))
      .filter((s) => s !== approvedStem);

    let nextStem = null;
    if (predictedPendingStems.length > 0) {
      const targetIdx = prevIdx >= 0 ? Math.min(prevIdx, predictedPendingStems.length - 1) : 0;
      nextStem = predictedPendingStems[targetIdx];
      // Tải song song danh sách cột trái & nội dung file kế tiếp để chuyển bài tức thì
      await Promise.all([
        loadFileList(true, { skipCurrentSync: true }),
        selectFile(nextStem),
      ]);
    } else {
      await loadFileList(true, { skipCurrentSync: true });
      const nextPendingStems = pendingFiles()
        .map((r) => r.file.replace(/\.docx$/i, ""))
        .filter((s) => s !== approvedStem);
      if (nextPendingStems.length > 0) {
        const targetIdx = prevIdx >= 0 ? Math.min(prevIdx, nextPendingStems.length - 1) : 0;
        nextStem = nextPendingStems[targetIdx];
      } else {
        // Nếu bộ lọc trạng thái hiện tại hết file nhưng vẫn còn file chờ duyệt ở trạng thái khác
        const allUnapproved = sortFiles(store.FILES.filter((r) => !isApprovedStatus(r.status)))
          .map((r) => r.file.replace(/\.docx$/i, ""))
          .filter((s) => s !== approvedStem);
        if (allUnapproved.length > 0) {
          if ($("filter-status") && $("filter-status").value) {
            $("filter-status").value = "";
            renderFileList();
          }
          nextStem = allUnapproved[0];
        }
      }
      if (nextStem) {
        await selectFile(nextStem);
      }
    }

    if (nextStem) {
      const activeItem = document.querySelector("#file-list .file-item.active");
      if (activeItem) {
        activeItem.scrollIntoView({ block: "nearest", behavior: "smooth" });
      }
      showToast(`Đã duyệt ${approvedStem}.docx → Chuyển sang ${nextStem}.docx`);
    } else {
      renderEditor(data.versions || []);
      showToast(`Đã duyệt và ghi: ${data.fill.output} (Đã hết file chờ duyệt!)`);
    }
  } catch (err) {
    showToast(err.message, true);
  } finally {
    _approvingInFlight = false;
    syncRerunButtonsState();
  }
}
