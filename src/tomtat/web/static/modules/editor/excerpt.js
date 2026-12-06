// Quản lý trích chọn 1 phần câu (excerpts): tô sáng vùng chọn, ghi nhớ khi bỏ/tick lại, chuyển cả câu & hộp thoại chọn đoạn
import { isStemBusy, store } from "../state.js";
import { $, escapeHtml, showToast } from "../utils.js";
import { assembleFromSelections } from "./checks.js";

const WORD_CHAR_RE = /[\p{L}\p{N}]/u;
const LETTER_RE = /\p{L}/u;
const LOWER_RE = /\p{Ll}/u;
const UPPER_RE = /\p{Lu}/u;
const DECIMAL_RE = /\p{Nd}/u;
const METRIC_UNIT_ALNUM_TOKENS = new Set([
  "m2",
  "m3",
  "km2",
  "km3",
  "cm2",
  "cm3",
  "mm2",
  "mm3",
  "dm2",
  "dm3",
]);
const VI_VOWELS_LOWER = new Set(
  "aàáảãạăằắẳẵặâầấẩẫậeèéẻẽẹêềếểễệiìíỉĩịoòóỏõọôồốổỗộơờớởỡợuùúủũụưừứửữựyỳýỷỹỵ"
);
const OCR_GLUED_TITLE_KEYWORDS = new Set([
  "chương",
  "phần",
  "mục",
  "bài",
  "tiết",
  "điều",
  "khoản",
  "phụ",
  "chuong",
  "phan",
  "muc",
  "bai",
  "tiet",
  "dieu",
  "khoan",
  "phu",
]);

function hasViVowel(str) {
  const low = String(str || "").toLowerCase();
  for (let i = 0; i < low.length; i++) {
    if (VI_VOWELS_LOWER.has(low[i])) return true;
  }
  return false;
}

export function countWordsRough(text) {
  return String(text || "")
    .trim()
    .split(/\s+/)
    .filter((t) => /[\p{L}\p{N}_]/u.test(t)).length;
}

export function normalizeExcerptMap(raw) {
  const out = {};
  if (!raw || typeof raw !== "object") return out;
  for (const [dnKey, uMap] of Object.entries(raw)) {
    const dn = Number(dnKey);
    if (!Number.isFinite(dn) || !uMap || typeof uMap !== "object") continue;
    for (const [uidKey, spans] of Object.entries(uMap)) {
      const uid = Number(uidKey);
      if (!Number.isFinite(uid)) continue;
      const arr = Array.isArray(spans)
        ? spans.map((s) => String(s || "").trim()).filter(Boolean)
        : typeof spans === "string" && spans.trim()
          ? [spans.trim()]
          : [];
      if (arr.length) {
        if (!out[dn]) out[dn] = {};
        out[dn][uid] = arr;
      }
    }
  }
  return out;
}

export function cloneExcerptMap(mapObj) {
  const out = {};
  if (!mapObj || typeof mapObj !== "object") return out;
  for (const [dnKey, uMap] of Object.entries(mapObj)) {
    const dn = Number(dnKey);
    if (!Number.isFinite(dn) || !uMap || typeof uMap !== "object") continue;
    for (const [uidKey, spans] of Object.entries(uMap)) {
      const uid = Number(uidKey);
      if (!Number.isFinite(uid) || !Array.isArray(spans) || !spans.length) continue;
      if (!out[dn]) out[dn] = {};
      out[dn][uid] = spans.slice();
    }
  }
  return out;
}

export function excerptsPayload(mapObj = store.EXCERPTS) {
  const out = {};
  if (!mapObj || typeof mapObj !== "object") return out;
  for (const [dnKey, uMap] of Object.entries(mapObj)) {
    if (!uMap || typeof uMap !== "object") continue;
    const cleanDoc = {};
    for (const [uidKey, spans] of Object.entries(uMap)) {
      if (Array.isArray(spans) && spans.length) {
        cleanDoc[String(uidKey)] = spans.slice();
      }
    }
    if (Object.keys(cleanDoc).length) {
      out[String(dnKey)] = cleanDoc;
    }
  }
  return out;
}

export function getActiveExcerptSpans(docN, unitId) {
  const sel = store.SELECTIONS && store.SELECTIONS[docN];
  if (!sel || !sel.has(unitId)) return null;
  const spans = store.EXCERPTS && store.EXCERPTS[docN] && store.EXCERPTS[docN][unitId];
  return Array.isArray(spans) && spans.length ? spans : null;
}

export function getRememberedExcerptSpans(docN, unitId) {
  const spans = store.EXCERPT_MEMORY && store.EXCERPT_MEMORY[docN] && store.EXCERPT_MEMORY[docN][unitId];
  return Array.isArray(spans) && spans.length ? spans : null;
}

export function setActiveExcerpt(docN, unitId, spans) {
  if (!store.EXCERPTS) store.EXCERPTS = {};
  if (!spans || !spans.length) {
    if (store.EXCERPTS[docN]) {
      delete store.EXCERPTS[docN][unitId];
      if (!Object.keys(store.EXCERPTS[docN]).length) delete store.EXCERPTS[docN];
    }
    return;
  }
  if (!store.EXCERPTS[docN]) store.EXCERPTS[docN] = {};
  store.EXCERPTS[docN][unitId] = spans.slice();
}

export function setRememberedExcerpt(docN, unitId, spans) {
  if (!store.EXCERPT_MEMORY) store.EXCERPT_MEMORY = {};
  if (!spans || !spans.length) {
    if (store.EXCERPT_MEMORY[docN]) {
      delete store.EXCERPT_MEMORY[docN][unitId];
      if (!Object.keys(store.EXCERPT_MEMORY[docN]).length) delete store.EXCERPT_MEMORY[docN];
    }
    return;
  }
  if (!store.EXCERPT_MEMORY[docN]) store.EXCERPT_MEMORY[docN] = {};
  store.EXCERPT_MEMORY[docN][unitId] = spans.slice();
}

function isWordChar(ch) {
  return Boolean(ch && WORD_CHAR_RE.test(ch));
}

function isLetter(ch) {
  return Boolean(ch && LETTER_RE.test(ch));
}

function isLower(ch) {
  return Boolean(ch && LOWER_RE.test(ch));
}

function isUpper(ch) {
  return Boolean(ch && UPPER_RE.test(ch));
}

function isDecimal(ch) {
  return Boolean(ch && DECIMAL_RE.test(ch));
}

function hasNonAscii(str) {
  for (let i = 0; i < str.length; i++) {
    if (str.charCodeAt(i) > 127) return true;
  }
  return false;
}

function nextTokenIsAllCaps(text, pos) {
  const n = text.length;
  let i = pos;
  while (i < n && /\s/.test(text[i])) i++;
  if (i === pos || i >= n || !isLetter(text[i])) return false;
  const start = i;
  while (i < n && isLetter(text[i])) {
    if (!isUpper(text[i])) return false;
    i++;
  }
  return i - start >= 2 && (i === n || !isWordChar(text[i]));
}

export function isWordBoundaryAt(text, pos) {
  const n = text.length;
  if (pos <= 0 || pos >= n) return true;
  const left = text[pos - 1];
  const right = text[pos];
  if (!isWordChar(left) || !isWordChar(right)) return true;

  // 1. Chữ cái -> 1..4 chữ số cuối token (vd. đã|69, đạo|71, địch|1., cho|63, TUẤN|716)
  if (isLetter(left) && isDecimal(right)) {
    let dEnd = pos;
    while (dEnd < n && isDecimal(text[dEnd])) dEnd++;
    const dLen = dEnd - pos;
    if (dLen >= 1 && dLen <= 4 && (dEnd === n || !isWordChar(text[dEnd]))) {
      let aStart = pos - 1;
      while (aStart > 0 && isLetter(text[aStart - 1])) aStart--;
      if (aStart > 0 && (text[aStart - 1] === "@" || text[aStart - 1] === "#" || isWordChar(text[aStart - 1]))) {
        return false;
      }
      if (METRIC_UNIT_ALNUM_TOKENS.has(text.slice(aStart, dEnd).toLowerCase())) {
        return false;
      }
      const aPart = text.slice(aStart, pos);
      if (isLower(left) && (aPart.length >= 2 || left.charCodeAt(0) > 127)) return true;
      if (isUpper(left) && aPart.length >= 2 && hasNonAscii(aPart)) return true;
    }
    return false;
  }

  // 2. 1..4 chữ số đầu token -> chữ cái (vd. 239|KỶ, 69|họp, 71|Trải)
  if (isDecimal(left) && isLetter(right)) {
    let dStart = pos - 1;
    while (dStart > 0 && isDecimal(text[dStart - 1])) dStart--;
    const dLen = pos - dStart;
    if (dLen >= 1 && dLen <= 4 && (dStart === 0 || !isWordChar(text[dStart - 1]))) {
      let aEnd = pos;
      while (aEnd < n && isLetter(text[aEnd])) aEnd++;
      if (aEnd < n && isWordChar(text[aEnd])) return false;
      const aPart = text.slice(pos, aEnd);
      if (aPart.length >= 2 && (isUpper(right) || hasNonAscii(aPart))) return true;
    }
    return false;
  }

  // 3. Chữ thường -> chữ HOA dính liền OCR/sách in (đồng bộ 100% với Python textutil/core.py - BUG-129 & BUG-137)
  if (isLower(left) && isUpper(right)) {
    let uEnd = pos;
    while (uEnd < n && isUpper(text[uEnd])) uEnd++;
    const uLen = uEnd - pos;
    // 3a. Cụm >= 2 chữ IN HOA tiêu đề đầu trang (vd. tác|KỶ YẾU, trong|TĂNG CƯỜNG)
    if (uLen >= 2 && (uEnd === n || !isLower(text[uEnd]))) {
      const uPart = text.slice(pos, uEnd);
      if (uLen >= 3 || hasNonAscii(uPart) || nextTokenIsAllCaps(text, uEnd)) return true;
      return false;
    }
    // 3b. Từ Title-Case tiếng Việt dính sau từ chữ thường/Title-Case (vd. sự|Chương 2: NGHIÊN CỨU...,
    //     cụ|Chương 2..., Đảng|Chương 2..., Nam|Chương 1...)
    if (uLen === 1 && uEnd < n && isLower(text[uEnd])) {
      let aStart = pos - 1;
      while (aStart > 0 && isLower(text[aStart - 1])) aStart--;
      if (aStart > 0 && isUpper(text[aStart - 1])) aStart--;
      if (aStart > 0 && (isWordChar(text[aStart - 1]) || text[aStart - 1] === "@" || text[aStart - 1] === "#" || text[aStart - 1] === "/")) {
        return false;
      }
      let wEnd = uEnd;
      while (wEnd < n && isLower(text[wEnd])) wEnd++;
      if (wEnd < n && isWordChar(text[wEnd])) return false;
      const leftPart = text.slice(aStart, pos);
      const titleWord = text.slice(pos, wEnd);
      const leftLow = leftPart.toLowerCase();
      if (leftLow === "qu" || leftLow === "gi") return false;
      if (!hasViVowel(leftLow) || !hasViVowel(titleWord)) return false;
      if (leftPart.length < 2 && leftPart.charCodeAt(0) <= 127) return false;
      if (hasNonAscii(leftPart) || hasNonAscii(titleWord)) return true;
      if (OCR_GLUED_TITLE_KEYWORDS.has(titleWord.toLowerCase())) {
        let k = wEnd;
        while (k < n && (text[k] === " " || text[k] === "\t")) k++;
        if (k < n && (isDecimal(text[k]) || text[k] === ":" || "IVXLCDM".includes(text[k]))) {
          return true;
        }
      }
    }
    return false;
  }

  return false;
}

function isWordBoundaryMatch(text, start, end) {
  if (start < 0 || end <= start || end > text.length) return false;
  return isWordBoundaryAt(text, start) && isWordBoundaryAt(text, end);
}

function escapeRegExp(s) {
  return String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

export function findSpanRangeInText(rawText, span, fromPos = 0) {
  const text = String(rawText || "");
  const needle = String(span || "").trim();
  if (!text || !needle) return null;

  // 1. Tìm trực tiếp theo chuỗi nguyên văn đúng ranh giới từ
  let searchFrom = Math.max(0, fromPos);
  while (searchFrom <= text.length - needle.length) {
    const idx = text.indexOf(needle, searchFrom);
    if (idx < 0) break;
    const end = idx + needle.length;
    if (isWordBoundaryMatch(text, idx, end)) {
      return { start: idx, end };
    }
    searchFrom = idx + 1;
  }

  // 2. Dự phòng khi rawText có nhiều khoảng trắng liên tiếp so với bản chuẩn hóa
  const tokens = needle.split(/\s+/).filter(Boolean);
  if (!tokens.length) return null;
  const pattern = tokens.map(escapeRegExp).join("\\s+");
  const re = new RegExp(pattern, "g");
  re.lastIndex = Math.max(0, fromPos);
  let m;
  while ((m = re.exec(text)) !== null) {
    const start = m.index;
    const end = start + m[0].length;
    if (isWordBoundaryMatch(text, start, end)) {
      return { start, end };
    }
    re.lastIndex = start + 1;
  }
  return null;
}

export function mergeTextRanges(text, ranges) {
  const s = String(text || "");
  const valid = (ranges || [])
    .map((r) => ({
      start: Math.max(0, Math.min(s.length, Number(r.start) || 0)),
      end: Math.max(0, Math.min(s.length, Number(r.end) || 0)),
    }))
    .filter((r) => r.end > r.start)
    .sort((a, b) => a.start - b.start || a.end - b.end);

  const merged = [];
  for (const cur of valid) {
    if (!merged.length) {
      merged.push(cur);
      continue;
    }
    const prev = merged[merged.length - 1];
    if (cur.start <= prev.end || s.slice(prev.end, cur.start).trim() === "") {
      prev.end = Math.max(prev.end, cur.end);
    } else {
      merged.push(cur);
    }
  }
  return merged;
}

export function resolveExcerptRanges(rawText, spans) {
  const text = String(rawText || "");
  if (!text || !Array.isArray(spans) || !spans.length) return [];
  const rawRanges = [];
  let cursor = 0;
  for (const sp of spans) {
    const found = findSpanRangeInText(text, sp, cursor);
    if (!found) continue;
    rawRanges.push(found);
    cursor = found.end;
  }
  return mergeTextRanges(text, rawRanges);
}

export function snapRangeToWordBoundaries(rawText, rawStart, rawEnd) {
  const text = String(rawText || "");
  let start = Math.max(0, Math.min(text.length, Math.min(Number(rawStart) || 0, Number(rawEnd) || 0)));
  let end = Math.max(0, Math.min(text.length, Math.max(Number(rawStart) || 0, Number(rawEnd) || 0)));
  if (end <= start) return null;

  // Bỏ khoảng trắng thừa ở 2 đầu vùng bôi đen
  while (start < end && /\s/.test(text[start])) start++;
  while (end > start && /\s/.test(text[end - 1])) end--;
  if (end <= start) return null;

  // Tự động bám gọn theo ranh giới từ (hỗ trợ tách nhiễu OCR dính liền như đã|69, tác|KỶ YẾU)
  while (start > 0 && !isWordBoundaryAt(text, start)) {
    start--;
  }
  while (end < text.length && !isWordBoundaryAt(text, end)) {
    end++;
  }
  return end > start ? { start, end } : null;
}

export function buildRangesHighlightHtml(rawText, ranges, opts = {}) {
  const text = String(rawText || "");
  const cleanRanges = mergeTextRanges(text, ranges);
  if (!cleanRanges.length) {
    return opts.emptyAsOmitted
      ? `<span class="unit-excerpt-omitted">${escapeHtml(text)}</span>`
      : escapeHtml(text);
  }
  const parts = [];
  let pos = 0;
  for (const r of cleanRanges) {
    if (r.start > pos) {
      parts.push(`<span class="unit-excerpt-omitted">${escapeHtml(text.slice(pos, r.start))}</span>`);
    }
    parts.push(`<mark class="unit-excerpt-kept">${escapeHtml(text.slice(r.start, r.end))}</mark>`);
    pos = r.end;
  }
  if (pos < text.length) {
    parts.push(`<span class="unit-excerpt-omitted">${escapeHtml(text.slice(pos))}</span>`);
  }
  return parts.join("");
}

function isFullTextCovered(rawText, ranges) {
  const text = String(rawText || "");
  const trimmed = text.trim();
  if (!trimmed || !ranges.length) return false;
  if (ranges.length !== 1) return false;
  const r = ranges[0];
  return text.slice(0, r.start).trim() === "" && text.slice(r.end).trim() === "";
}

function previewSpanEdges(spanText) {
  const s = String(spanText || "").trim();
  if (s.length <= 46) return `«${s}»`;
  return `«${s.slice(0, 22).trimEnd()} … ${s.slice(-20).trimStart()}»`;
}

export function describeUnitDisplay(docN, unit, checked) {
  const rawText = String((unit && unit.text) || "");
  const totalWords = Number((unit && unit.words) || countWordsRough(rawText));
  const activeSpans = checked ? getActiveExcerptSpans(docN, unit.id) : null;
  const rememberedSpans = !checked ? getRememberedExcerptSpans(docN, unit.id) : null;

  let isPartial = false;
  let keptWords = checked ? totalWords : 0;
  let textHtml = escapeHtml(rawText);
  let partialTooltip = "";
  let ranges = [];

  if (activeSpans && activeSpans.length) {
    ranges = resolveExcerptRanges(rawText, activeSpans);
    if (ranges.length && !isFullTextCovered(rawText, ranges)) {
      isPartial = true;
      const keptPieces = ranges.map((r) => rawText.slice(r.start, r.end));
      keptWords = keptPieces.reduce((acc, p) => acc + countWordsRough(p), 0);
      textHtml = buildRangesHighlightHtml(rawText, ranges);
      const listDesc = keptPieces.map(previewSpanEdges).join(" + ");
      partialTooltip = `Chỉ đang trích 1 phần (${keptWords}/${totalWords} từ): ${listDesc}. Bấm "Cả câu" để lấy trọn câu hoặc "1 phần" để chỉnh vùng chọn.`;
    }
  }

  let rememberedWords = 0;
  let rememberedTooltip = "";
  if (rememberedSpans && rememberedSpans.length) {
    const memRanges = resolveExcerptRanges(rawText, rememberedSpans);
    if (memRanges.length && !isFullTextCovered(rawText, memRanges)) {
      const memPieces = memRanges.map((r) => rawText.slice(r.start, r.end));
      rememberedWords = memPieces.reduce((acc, p) => acc + countWordsRough(p), 0);
      rememberedTooltip = `Đang nhớ vùng chọn 1 phần trước đó (${rememberedWords}/${totalWords} từ): ${memPieces.map(previewSpanEdges).join(" + ")}. Tick lại sẽ khôi phục đúng phần này.`;
    }
  }

  const idHtml = isPartial
    ? `[${unit.id}] <span class="unit-partial-badge" title="${escapeHtml(partialTooltip)}">${keptWords}/${totalWords}w · 1 phần</span>`
    : rememberedWords > 0
      ? `[${unit.id}] (${totalWords}w) <span class="unit-remember-badge" title="${escapeHtml(rememberedTooltip)}">nhớ ${rememberedWords}w</span>`
      : `[${unit.id}] (${totalWords}w)`;

  return {
    isPartial,
    keptWords,
    totalWords,
    textHtml,
    idHtml,
    partialTooltip,
    rememberedWords,
    rememberedTooltip,
  };
}

export async function selectFullUnit(docN, unitId) {
  if (!store.CURRENT_STEM) return;
  if (isStemBusy(store.CURRENT_STEM)) {
    showToast(`File ${store.CURRENT_STEM}.docx đang chạy AI, vui lòng đợi hoàn tất.`, true);
    return;
  }
  if (!store.SELECTIONS[docN]) store.SELECTIONS[docN] = new Set();
  store.SELECTIONS[docN].add(unitId);
  setActiveExcerpt(docN, unitId, null);
  setRememberedExcerpt(docN, unitId, null);
  await assembleFromSelections({ fullUnits: [{ doc: docN, id: unitId }] });
}

export async function applyUnitExcerpt(docN, unitId, spans) {
  if (!store.CURRENT_STEM) return;
  if (isStemBusy(store.CURRENT_STEM)) {
    showToast(`File ${store.CURRENT_STEM}.docx đang chạy AI, vui lòng đợi hoàn tất.`, true);
    return;
  }
  const cleanSpans = (spans || []).map((s) => String(s || "").trim()).filter(Boolean);
  if (!cleanSpans.length) {
    await selectFullUnit(docN, unitId);
    return;
  }
  if (!store.SELECTIONS[docN]) store.SELECTIONS[docN] = new Set();
  store.SELECTIONS[docN].add(unitId);
  setActiveExcerpt(docN, unitId, cleanSpans);
  setRememberedExcerpt(docN, unitId, cleanSpans);
  await assembleFromSelections({ overrideUnits: [{ doc: docN, id: unitId }] });
}

export function openExcerptModal(docN, unit) {
  if (!store.CURRENT_STEM) return;
  if (isStemBusy(store.CURRENT_STEM)) {
    showToast(`File ${store.CURRENT_STEM}.docx đang chạy AI, vui lòng đợi hoàn tất.`, true);
    return;
  }
  const text = String((unit && unit.text) || "");
  if (!text.trim()) return;
  const totalWords = Number((unit && unit.words) || countWordsRough(text));

  const old = $("excerpt-unit-modal");
  if (old) old.remove();

  const existingSpans =
    getActiveExcerptSpans(docN, unit.id) || getRememberedExcerptSpans(docN, unit.id) || [];
  let selectedRanges = resolveExcerptRanges(text, existingSpans);
  let draftHighlight = null;

  const modal = document.createElement("div");
  modal.id = "excerpt-unit-modal";
  modal.className = "modal";
  modal.innerHTML = `
    <div class="modal-backdrop" id="excerpt-modal-bg"></div>
    <div class="modal-box excerpt-modal-box">
      <div class="modal-header">
        <h3>🖍 Chọn phần trích chọn — Câu [${unit.id}] (Văn bản ${docN})</h3>
        <button type="button" id="btn-close-excerpt-modal" class="btn btn-sm">Đóng</button>
      </div>
      <div class="modal-body">
        <div class="muted" style="font-size:12.5px">
          Bôi đen (quét chuột) đoạn ý chính trong câu gốc bên dưới rồi bấm <strong>+ Thêm vùng bôi đen</strong> (hỗ trợ chọn 1 hoặc nhiều đoạn rời nhau — tự động bám gọn ranh giới từ). Hoặc bấm <strong>Trích cả câu</strong> để lấy trọn câu gốc.
        </div>
        <textarea id="excerpt-source-input" class="split-cursor-input excerpt-source-input" rows="4" readonly></textarea>
        <div class="excerpt-toolbar">
          <div id="excerpt-selection-status" class="muted" style="font-size:12.5px">
            Quét chuột bôi đen đoạn muốn giữ trong ô trên…
          </div>
          <div class="excerpt-toolbar-btns">
            <button type="button" id="btn-excerpt-add" class="btn btn-sm btn-primary" disabled>+ Thêm vùng bôi đen</button>
            <button type="button" id="btn-excerpt-replace" class="btn btn-sm" disabled title="Thay toàn bộ vùng chọn cũ bằng riêng đoạn vừa bôi đen">↺ Chỉ lấy vùng bôi đen</button>
            <button type="button" id="btn-excerpt-clear" class="btn btn-sm" disabled>Xóa hết vùng chọn</button>
          </div>
        </div>
        <div class="excerpt-preview-card">
          <div class="excerpt-preview-head">
            <span>Xem trước vùng được chọn trong câu gốc (vàng = giữ, mờ = bỏ)</span>
            <strong id="excerpt-word-counter">0 / ${totalWords} từ</strong>
          </div>
          <div id="excerpt-preview-text" class="excerpt-preview-text"></div>
          <div id="excerpt-spans-chips" class="excerpt-spans-chips"></div>
        </div>
        <div class="split-modal-footer">
          <button type="button" id="btn-cancel-excerpt" class="btn btn-sm">Hủy</button>
          <button type="button" id="btn-excerpt-full" class="btn btn-sm">📄 Trích cả câu (${totalWords}w)</button>
          <button type="button" id="btn-confirm-excerpt" class="btn btn-sm btn-primary">✓ Áp dụng trích 1 phần</button>
        </div>
      </div>
    </div>
  `;
  document.body.appendChild(modal);

  const closeModal = () => modal.remove();
  $("excerpt-modal-bg").addEventListener("click", closeModal);
  $("btn-close-excerpt-modal").addEventListener("click", closeModal);
  $("btn-cancel-excerpt").addEventListener("click", closeModal);

  const inp = $("excerpt-source-input");
  inp.value = text;
  const statusEl = $("excerpt-selection-status");
  const addBtn = $("btn-excerpt-add");
  const replaceBtn = $("btn-excerpt-replace");
  const clearBtn = $("btn-excerpt-clear");
  const previewEl = $("excerpt-preview-text");
  const counterEl = $("excerpt-word-counter");
  const chipsEl = $("excerpt-spans-chips");
  const fullBtn = $("btn-excerpt-full");
  const confirmBtn = $("btn-confirm-excerpt");

  const getEffectiveRangesForPreview = () => {
    if (selectedRanges.length) return selectedRanges;
    if (draftHighlight) return [draftHighlight];
    return [];
  };

  const renderModalState = () => {
    const effRanges = getEffectiveRangesForPreview();
    const keptSpans = effRanges.map((r) => text.slice(r.start, r.end));
    const keptWords = keptSpans.reduce((acc, s) => acc + countWordsRough(s), 0);
    const fullCovered = isFullTextCovered(text, effRanges);

    previewEl.innerHTML = buildRangesHighlightHtml(text, effRanges, { emptyAsOmitted: true });
    if (!effRanges.length) {
      counterEl.textContent = `Chưa chọn đoạn nào (0 / ${totalWords} từ)`;
    } else if (fullCovered) {
      counterEl.textContent = `Đang phủ trọn cả câu (${totalWords} / ${totalWords} từ)`;
    } else {
      counterEl.textContent = `Đã chọn ${keptWords} / ${totalWords} từ (${effRanges.length} đoạn)`;
    }

    clearBtn.disabled = selectedRanges.length === 0;
    addBtn.disabled = !draftHighlight;
    replaceBtn.disabled = !draftHighlight || selectedRanges.length === 0;
    confirmBtn.disabled = effRanges.length === 0;
    confirmBtn.textContent = fullCovered
      ? `✓ Áp dụng (trọn cả câu ${totalWords}w)`
      : `✓ Áp dụng trích 1 phần${effRanges.length ? ` (${keptWords}/${totalWords}w)` : ""}`;

    chipsEl.innerHTML = "";
    if (!selectedRanges.length) {
      if (draftHighlight) {
        const draftTxt = text.slice(draftHighlight.start, draftHighlight.end);
        chipsEl.innerHTML = `<span class="muted" style="font-size:12px">Đang chọn nhanh 1 đoạn: ${escapeHtml(previewSpanEdges(draftTxt))} (${countWordsRough(draftTxt)}w) — có thể bấm <strong>Áp dụng</strong> ngay hoặc bấm <strong>+ Thêm vùng bôi đen</strong> để chọn thêm đoạn thứ 2.</span>`;
      } else {
        chipsEl.innerHTML = `<span class="muted" style="font-size:12px">Chưa có đoạn nào được thêm. Hãy bôi đen chữ ở khung trên.</span>`;
      }
      return;
    }

    selectedRanges.forEach((r, idx) => {
      const seg = text.slice(r.start, r.end);
      const chip = document.createElement("span");
      chip.className = "excerpt-span-chip";
      chip.innerHTML = `
        <span>#${idx + 1}: ${escapeHtml(previewSpanEdges(seg))} (${countWordsRough(seg)}w)</span>
        <button type="button" class="excerpt-chip-del" data-idx="${idx}" title="Xóa đoạn này">×</button>
      `;
      chip.querySelector(".excerpt-chip-del").addEventListener("click", () => {
        selectedRanges = selectedRanges.filter((_, i) => i !== idx);
        renderModalState();
      });
      chipsEl.appendChild(chip);
    });
  };

  const syncDraftSelection = () => {
    const s = inp.selectionStart;
    const e = inp.selectionEnd;
    const snapped = snapRangeToWordBoundaries(text, s, e);
    draftHighlight = snapped;
    if (snapped) {
      const piece = text.slice(snapped.start, snapped.end);
      const w = countWordsRough(piece);
      statusEl.innerHTML = `Đang bôi đen (${w}w): <strong>${escapeHtml(previewSpanEdges(piece))}</strong>`;
    } else {
      statusEl.textContent = "Quét chuột bôi đen đoạn muốn giữ trong ô trên…";
    }
    renderModalState();
  };

  inp.addEventListener("select", syncDraftSelection);
  inp.addEventListener("mouseup", syncDraftSelection);
  inp.addEventListener("keyup", syncDraftSelection);

  addBtn.addEventListener("click", () => {
    if (!draftHighlight) return;
    selectedRanges = mergeTextRanges(text, [...selectedRanges, draftHighlight]);
    draftHighlight = null;
    try {
      inp.setSelectionRange(0, 0);
    } catch (_) {
      // Ignore selection reset errors in headless DOM
    }
    statusEl.textContent = "Đã thêm đoạn vào danh sách — bạn có thể bôi đen thêm đoạn khác hoặc bấm Áp dụng.";
    renderModalState();
  });

  replaceBtn.addEventListener("click", () => {
    if (!draftHighlight) return;
    selectedRanges = mergeTextRanges(text, [draftHighlight]);
    draftHighlight = null;
    try {
      inp.setSelectionRange(0, 0);
    } catch (_) {
      // Ignore selection reset errors in headless DOM
    }
    statusEl.textContent = "Đã thay bằng riêng vùng vừa bôi đen — bấm Áp dụng hoặc thêm đoạn khác.";
    renderModalState();
  });

  clearBtn.addEventListener("click", () => {
    selectedRanges = [];
    renderModalState();
  });

  fullBtn.addEventListener("click", async () => {
    fullBtn.disabled = true;
    confirmBtn.disabled = true;
    closeModal();
    await selectFullUnit(docN, unit.id);
    showToast(`✓ Đã chuyển câu [${unit.id}] sang trích trọn cả câu (${totalWords} từ).`);
  });

  confirmBtn.addEventListener("click", async () => {
    const finalRanges = selectedRanges.length
      ? selectedRanges.slice()
      : draftHighlight
        ? [draftHighlight]
        : [];
    if (!finalRanges.length) return;
    confirmBtn.disabled = true;
    fullBtn.disabled = true;
    closeModal();
    if (isFullTextCovered(text, finalRanges)) {
      await selectFullUnit(docN, unit.id);
      showToast(`✓ Đã chọn trọn câu [${unit.id}] (${totalWords} từ).`);
    } else {
      const spans = finalRanges.map((r) => text.slice(r.start, r.end));
      const keptW = spans.reduce((acc, s) => acc + countWordsRough(s), 0);
      await applyUnitExcerpt(docN, unit.id, spans);
      showToast(`✓ Đã áp dụng trích 1 phần cho câu [${unit.id}] (${keptW}/${totalWords} từ).`);
    }
  });

  renderModalState();
  setTimeout(() => {
    inp.focus();
  }, 0);
}
