// Hộp thoại lịch sử phiên bản bản nháp (xem chi tiết & khôi phục)
import {
  VERSION_SOURCE_VI,
  computePrevRollbackTarget,
  formatVersionTime,
  hasUnsavedVersionChanges,
  registerPreviewVersionHandler,
  restoreVersion,
} from "../editor.js";
import { isStemBusy, store } from "../state.js";
import { $, api, escapeHtml, showToast } from "../utils.js";
import { stopLogsPolling } from "./logs.js";
import { closePreviewModal } from "./preview.js";
import { setPreviewModalWide } from "./shell.js";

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

