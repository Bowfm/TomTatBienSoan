// Khung soạn thảo chính: chọn file, render văn bản & đơn vị câu, lưu nháp, duyệt & xuất .docx
import {
  deleteFiles,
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
} from "../sidebar.js";
import { isStemBusy, store } from "../state.js";
import { $, api, escapeHtml, showToast, withPreservedScroll } from "../utils.js";
import { STALE_PART_NAMES_VI, STEP_NAMES_VI, editorCtx } from "./context.js";
import {
  assembleFromSelections,
  renderChecks,
  renderJudge,
  runLiveCheck,
  scheduleCheck,
  selectionsPayload,
  updateUnitHighlights,
} from "./checks.js";
import {
  cloneExcerptMap,
  describeUnitDisplay,
  excerptsPayload,
  getActiveExcerptSpans,
  getRememberedExcerptSpans,
  normalizeExcerptMap,
  openExcerptModal,
  selectFullUnit,
  setActiveExcerpt,
  setRememberedExcerpt,
} from "./excerpt.js";
import { rerunStep, stopFileAI, syncAiRerunControlsUI, syncRerunButtonsState } from "./rerun.js";
import { openSplitUnitModal } from "./split.js";
import { isCurrentSuspiciousBlocked, renderSuspiciousBanner } from "./suspicious.js";
import { formatVerTag, renderVersions, syncVersionControls } from "./versions.js";

export async function selectFile(stem, opts = {}) {
  if (!stem) return;
  clearTimeout(editorCtx.checkTimer);
  editorCtx.checkTimer = null;
  ++editorCtx.autoSaveSeq;
  ++editorCtx.assembleSeq;
  const reqSeq = ++editorCtx.selectFileReqSeq;
  const prevStem = store.CURRENT_STEM;
  if (!opts.onlyIfCurrent && !opts.silent) {
    store.CURRENT_STEM = stem;
    if (!opts.skipSidebarRender) {
      syncActiveFileItem();
    }
  }
  try {
    const data = await api(`/api/file/${encodeURIComponent(stem)}`);
    if (reqSeq !== editorCtx.selectFileReqSeq) {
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
    if (reqSeq === editorCtx.selectFileReqSeq && !opts.onlyIfCurrent && !opts.silent && prevStem && prevStem !== stem) {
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

export function initSelectionsFromState(opts = {}) {
  store.SELECTIONS = {};
  store.EXCERPTS = {};
  if (!store.CURRENT_UNITS) {
    if (opts.resetMemory !== false) store.EXCERPT_MEMORY = {};
    return;
  }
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

  const savedExc = normalizeExcerptMap((store.CURRENT_STATE.extract || {}).excerpts);
  const matchedExc = normalizeExcerptMap(
    (store.CURRENT_STATE.checks && store.CURRENT_STATE.checks.matched_excerpts) || {}
  );
  // Ưu tiên excerpts khớp thực tế từ văn bản (tự cứu các file cũ / bản rollback bị thiếu trường excerpts)
  for (const src of [savedExc, matchedExc]) {
    for (const [dnKey, uMap] of Object.entries(src)) {
      const dn = Number(dnKey);
      const selSet = store.SELECTIONS[dn];
      if (!selSet) continue;
      for (const [uidKey, spans] of Object.entries(uMap || {})) {
        const uid = Number(uidKey);
        if (selSet.has(uid) && spans && spans.length) {
          setActiveExcerpt(dn, uid, spans);
        }
      }
    }
  }
  if (opts.resetMemory !== false) {
    store.EXCERPT_MEMORY = cloneExcerptMap(store.EXCERPTS);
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


const JUDGE_EXTRACT_FLAG_COLON_PREFIX = "G-Eval phát hiện Bản trích chọn chưa đạt: ";

export function resolveDisplayFlag(flag, st = store.CURRENT_STATE) {
  const raw = String(flag ?? "");
  const j = st && st.judge;
  if (!j || j.extract_ok !== false || !j.extract_issue) return raw;
  const fullMsg = String(j.extract_issue).normalize("NFC").trim();
  if (!fullMsg) return raw;
  const normFlag = raw.normalize("NFC");
  if (normFlag.startsWith(JUDGE_EXTRACT_FLAG_COLON_PREFIX)) {
    const part = normFlag.slice(JUDGE_EXTRACT_FLAG_COLON_PREFIX.length);
    if (part && fullMsg.length > part.length && fullMsg.startsWith(part)) {
      return `${JUDGE_EXTRACT_FLAG_COLON_PREFIX}${fullMsg}`;
    }
  }
  return raw;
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

  const normalFlags = (st.flags || []).map((x) => resolveDisplayFlag(x, st));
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
  clearTimeout(editorCtx.checkTimer);
  editorCtx.checkTimer = null;
  syncVersionControls();
  await runLiveCheck();
  await autoSaveSilent({ refreshFlags: true, refreshLabel: true });
}

export function setStepBadge(elId, modelName) {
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
  const stemChanged = editorCtx.lastRenderedStem !== st.stem;
  if (stemChanged) {
    if ($("version-note")) $("version-note").value = "";
    if ($("ai-note")) $("ai-note").value = "";
    editorCtx.lastRenderedStem = st.stem;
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

        const busy = isStemBusy(store.CURRENT_STEM);
        for (const unit of d.units) {
          const row = document.createElement("div");
          const checked = selSet.has(unit.id);
          const desc = describeUnitDisplay(d.n, unit, checked);
          row.className =
            "unit-item" + (checked ? " selected" : "") + (desc.isPartial ? " is-partial" : "");
          row.dataset.doc = d.n;
          row.dataset.uid = unit.id;
          const rawLen = String(unit.text || "").trim().length;
          const canExcerpt = rawLen >= 4;
          const canSplit = rawLen >= 6;
          row.innerHTML = `
            <label class="unit-main">
              <input type="checkbox" ${checked ? "checked" : ""}>
              <span class="unit-id">${desc.idHtml}</span>
              <span class="unit-text">${desc.textHtml}</span>
            </label>
            <span class="unit-actions">
              ${
                desc.isPartial
                  ? `<button type="button" class="btn-unit-full" title="Chuyển câu [${unit.id}] sang trích trọn cả câu (${desc.totalWords} từ)">Cả câu</button>`
                  : ""
              }
              ${
                canExcerpt
                  ? `<button type="button" class="btn-unit-excerpt${desc.isPartial ? " is-active" : ""}" title="${
                      desc.isPartial
                        ? `Chỉnh sửa vùng trích 1 phần của câu [${unit.id}]`
                        : `Chọn trích 1 phần ý chính của câu [${unit.id}]`
                    }">${desc.isPartial ? "✎ 1 phần" : "1 phần"}</button>`
                  : ""
              }
              ${
                canSplit
                  ? `<button type="button" class="btn-unit-split" title="Tách câu [${unit.id}] thành 2 câu">✂</button>`
                  : ""
              }
            </span>
          `;
          const cb = row.querySelector("input");
          cb.addEventListener("change", () => onToggleUnit(d.n, unit.id, cb.checked));
          const fullBtn = row.querySelector(".btn-unit-full");
          if (fullBtn) {
            fullBtn.disabled = busy;
            fullBtn.addEventListener("click", (e) => {
              e.preventDefault();
              e.stopPropagation();
              selectFullUnit(d.n, unit.id);
            });
          }
          const excerptBtn = row.querySelector(".btn-unit-excerpt");
          if (excerptBtn) {
            excerptBtn.disabled = busy;
            excerptBtn.addEventListener("click", (e) => {
              e.preventDefault();
              e.stopPropagation();
              openExcerptModal(d.n, unit);
            });
          }
          const splitBtn = row.querySelector(".btn-unit-split");
          if (splitBtn) {
            splitBtn.disabled = busy;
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
          if (act === "all") {
            const prevSel = store.SELECTIONS[dn] || new Set();
            store.SELECTIONS[dn] = new Set(docObj.units.map((u) => u.id));
            for (const u of docObj.units) {
              if (!prevSel.has(u.id)) {
                const memSpans = getRememberedExcerptSpans(dn, u.id);
                if (memSpans) setActiveExcerpt(dn, u.id, memSpans);
              }
            }
          } else {
            const curDocExc = (store.EXCERPTS && store.EXCERPTS[dn]) || {};
            for (const [uidKey, spans] of Object.entries(curDocExc)) {
              if (spans && spans.length) setRememberedExcerpt(dn, Number(uidKey), spans);
            }
            if (store.EXCERPTS) delete store.EXCERPTS[dn];
            store.SELECTIONS[dn] = new Set();
          }
          assembleFromSelections();
        });
      });
    },
    { reset: !opts.preserveScroll }
  );
}

export async function onToggleUnit(docN, unitId, isChecked) {
  if (!store.SELECTIONS[docN]) store.SELECTIONS[docN] = new Set();
  if (isChecked) {
    store.SELECTIONS[docN].add(unitId);
    const remembered = getRememberedExcerptSpans(docN, unitId);
    if (remembered) {
      setActiveExcerpt(docN, unitId, remembered);
    }
  } else {
    const active = getActiveExcerptSpans(docN, unitId);
    if (active) {
      setRememberedExcerpt(docN, unitId, active);
    }
    setActiveExcerpt(docN, unitId, null);
    store.SELECTIONS[docN].delete(unitId);
  }
  await assembleFromSelections();
}


function syncCurrentRowInSidebar(stem, st) {
  if (!stem || !st || !Array.isArray(store.FILES)) return false;
  const row = store.FILES.find((r) => r && String(r.file || "").replace(/\.docx$/i, "") === stem);
  if (!row) return false;
  const nextLabel = (st.label && st.label.value) || "";
  const nextStale = Array.isArray(st.stale_steps) ? [...st.stale_steps] : [];
  const nextReason = st.stale_reason || "";
  const nextErrors = Number((st.checks && st.checks.n_errors) || 0);
  const nextWarnings = Number((st.checks && st.checks.n_warnings) || 0);
  const changed =
    row.status !== st.status ||
    row.status_vi !== st.status_vi ||
    (row.label || "") !== nextLabel ||
    Number(row.n_errors || 0) !== nextErrors ||
    Number(row.n_warnings || 0) !== nextWarnings ||
    JSON.stringify(row.stale_steps || []) !== JSON.stringify(nextStale) ||
    (row.stale_reason || "") !== nextReason;
  row.updated_at = st.updated_at || row.updated_at;
  row.status = st.status;
  row.status_vi = st.status_vi;
  row.label = nextLabel;
  row.n_errors = nextErrors;
  row.n_warnings = nextWarnings;
  row.extract_words = Number((st.extract && st.extract.words) || 0);
  row.abstract_words = Number((st.abstract && st.abstract.words) || 0);
  row.stale_steps = nextStale;
  row.stale_reason = nextReason;
  if (st.current_version !== undefined) {
    row.current_version = Number(st.current_version || 0);
  }
  return changed;
}

export async function flushPendingAutoSave() {
  if (editorCtx.checkTimer) {
    clearTimeout(editorCtx.checkTimer);
    editorCtx.checkTimer = null;
    if (store.CURRENT_STEM && !isStemBusy(store.CURRENT_STEM)) {
      await autoSaveSilent({ refreshFlags: true });
      return;
    }
  }
  if (editorCtx.autoSavePromise) {
    try {
      await editorCtx.autoSavePromise;
    } catch (_) {
      // Bỏ qua lỗi lưu ngầm đã xử lý trong autoSaveSilent
    }
  }
  const st = store.CURRENT_STATE;
  if (store.CURRENT_STEM && st && st.stem === store.CURRENT_STEM && !isStemBusy(store.CURRENT_STEM)) {
    const styleEl = $("sel-style");
    const extEl = $("txt-extract");
    const absEl = $("txt-abstract");
    const domDiffers = Boolean(
      (styleEl && styleEl.value !== ((st.label && st.label.value) || "")) ||
        (extEl && extEl.value !== ((st.extract && st.extract.text) || "")) ||
        (absEl && absEl.value !== ((st.abstract && st.abstract.text) || ""))
    );
    if (domDiffers) {
      await autoSaveSilent({ refreshFlags: true, refreshLabel: true });
    }
  }
}

export async function autoSaveSilent(opts = {}) {
  if (!store.CURRENT_STEM) return;
  if (isStemBusy(store.CURRENT_STEM)) return;
  const stemAtCall = store.CURRENT_STEM;
  const seq = ++editorCtx.autoSaveSeq;
  const runPromise = (async () => {
    try {
      const body = {
        style: $("sel-style").value,
        extract: $("txt-extract").value,
        abstract: $("txt-abstract").value,
        selections: selectionsPayload(),
        excerpts: excerptsPayload(),
        custom_edited: store.CUSTOM_EDITED,
        auto_save: true,
        create_version: false,
      };
      if (opts.dismissStale) body.dismiss_stale = true;
      const data = await api(`/api/file/${encodeURIComponent(stemAtCall)}/save`, {
        method: "POST",
        body: JSON.stringify(body),
      });
      if (seq !== editorCtx.autoSaveSeq) return;
      if (
        data &&
        data.state &&
        store.CURRENT_STATE &&
        store.CURRENT_STATE.stem === stemAtCall &&
        store.CURRENT_STEM === stemAtCall &&
        !isStemBusy(stemAtCall)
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
        if (syncCurrentRowInSidebar(stemAtCall, data.state)) {
          renderFileList();
        }
      }
    } catch (_) {
      // Lưu ngầm không làm phiền người dùng
    } finally {
      if (editorCtx.autoSavePromise === runPromise) {
        editorCtx.autoSavePromise = null;
      }
    }
  })();
  editorCtx.autoSavePromise = runPromise;
  await runPromise;
}

export async function saveDraft() {
  if (!store.CURRENT_STEM) return;
  if (isStemBusy(store.CURRENT_STEM)) {
    showToast(`File ${store.CURRENT_STEM}.docx đang chạy hoặc đang chờ lượt AI, vui lòng đợi hoàn tất.`, true);
    return;
  }
  clearTimeout(editorCtx.checkTimer);
  editorCtx.checkTimer = null;
  ++editorCtx.autoSaveSeq;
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
        excerpts: excerptsPayload(),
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


export async function approveAndExport(confirmWarnings = false) {
  if (!store.CURRENT_STEM || editorCtx.approvingInFlight) return;
  if (isStemBusy(store.CURRENT_STEM)) {
    showToast(`File ${store.CURRENT_STEM}.docx đang chạy hoặc đang chờ lượt AI, vui lòng đợi hoàn tất.`, true);
    return;
  }
  clearTimeout(editorCtx.checkTimer);
  editorCtx.checkTimer = null;
  ++editorCtx.autoSaveSeq;
  const approvedStem = store.CURRENT_STEM;
  const prevPendingStems = pendingFiles().map((r) => r.file.replace(/\.docx$/i, ""));
  const prevIdx = prevPendingStems.indexOf(approvedStem);
  const approveBtn = $("btn-approve");
  editorCtx.approvingInFlight = true;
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
      editorCtx.approvingInFlight = false;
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
    editorCtx.approvingInFlight = false;
    syncRerunButtonsState();
  }
}
