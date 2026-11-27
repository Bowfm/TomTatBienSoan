// Tách câu gộp thủ công (✂) và tách lại câu từ file .docx gốc
import { isStemBusy, store } from "../state.js";
import { $, api, escapeHtml, showToast } from "../utils.js";
import { initSelectionsFromState, renderDocsUnits, renderSummaryMeta } from "./core.js";
import { renderChecks, scheduleCheck } from "./checks.js";
import { syncVersionControls } from "./versions.js";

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

