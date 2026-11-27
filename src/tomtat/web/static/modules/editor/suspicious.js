// Xác nhận file nghi hủy (Hợp lệ / Không hợp lệ) và hộp thoại Đánh dấu hủy thủ công
import { deleteFiles, isApprovedStatus, loadFileList } from "../sidebar.js";
import { isStemBusy, store } from "../state.js";
import { $, api, escapeHtml, showToast } from "../utils.js";
import { editorCtx } from "./context.js";
import { initSelectionsFromState, renderEditor } from "./core.js";
import { rerunStep, syncRerunButtonsState } from "./rerun.js";

export function isCurrentSuspiciousBlocked(st = store.CURRENT_STATE) {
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
        if (editorCtx.ensureTrackingHandler) {
          editorCtx.ensureTrackingHandler();
        }
      } else if (opts.runAfter || (opts.runAfter !== false && needsAiRun)) {
        showToast(`✓ Đã xác nhận ${stem}.docx hợp lệ — đang bắt đầu chạy AI...`);
        editorCtx.skipNextAiControls = true;
        try {
          await rerunStep("all", stem);
        } finally {
          editorCtx.skipNextAiControls = false;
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

