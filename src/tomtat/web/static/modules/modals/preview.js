// Hộp thoại xem trước bảng .docx đầu ra
import { store } from "../state.js";
import { $, escapeHtml, showToast } from "../utils.js";
import { stopLogsPolling } from "./logs.js";
import { setPreviewModalWide } from "./shell.js";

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

