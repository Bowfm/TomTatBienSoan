// Quản lý phiên bản bản nháp (chữ ký nội dung, so sánh, hiển thị lịch sử & rollback)
import { loadFileList } from "../sidebar.js";
import { isStemBusy, store } from "../state.js";
import { $, api, escapeHtml, showToast, withPreservedScroll } from "../utils.js";
import { VERSION_SOURCE_VI, editorCtx } from "./context.js";
import { initSelectionsFromState, renderEditor } from "./core.js";
import { selectionsPayload } from "./checks.js";
import { excerptsPayload } from "./excerpt.js";
import { syncRerunButtonsState } from "./rerun.js";

export function formatVersionTime(isoStr) {
  if (!isoStr) return "";
  const m = String(isoStr).match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2}:\d{2})/);
  if (m) return `${m[4]} ${m[3]}/${m[2]}`;
  return String(isoStr);
}

export function formatVerTag(ver) {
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

export function editorHasContent() {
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
            if (editorCtx.previewVersionHandler) editorCtx.previewVersionHandler(vNum);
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


export async function restoreVersion(ver = null) {
  if (!store.CURRENT_STEM) return false;
  if (isStemBusy(store.CURRENT_STEM)) {
    showToast(`File ${store.CURRENT_STEM}.docx đang chạy hoặc đang chờ lượt AI, vui lòng đợi hoàn tất.`, true);
    return false;
  }
  clearTimeout(editorCtx.checkTimer);
  ++editorCtx.autoSaveSeq;
  const payload = { version: ver };
  if (hasUnsavedVersionChanges()) {
    payload.style = $("sel-style").value;
    payload.extract = $("txt-extract").value;
    payload.abstract = $("txt-abstract").value;
    payload.selections = selectionsPayload();
    payload.excerpts = excerptsPayload();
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

