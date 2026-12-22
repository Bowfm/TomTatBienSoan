// Ghép trích chọn từ các câu đã tick, gọi kiểm tra cơ học thời gian thực & hiển thị G-Eval
import { isStemBusy, store } from "../state.js";
import { $, api, escapeHtml, showToast } from "../utils.js";
import { editorCtx } from "./context.js";
import { autoSaveSilent, renderDocsUnits, setStepBadge } from "./core.js";
import {
  describeUnitDisplay,
  excerptsPayload,
  normalizeExcerptMap,
  selectFullUnit,
  setRememberedExcerpt,
} from "./excerpt.js";
import { isCurrentSuspiciousBlocked } from "./suspicious.js";
import { syncVersionControls } from "./versions.js";

export function selectionsPayload() {
  const out = {};
  for (const [k, setObj] of Object.entries(store.SELECTIONS)) {
    out[k] = Array.from(setObj).sort((a, b) => a - b);
  }
  return out;
}

export async function assembleFromSelections(opts = {}) {
  if (!store.CURRENT_STEM) return;
  clearTimeout(editorCtx.checkTimer);
  editorCtx.checkTimer = null;
  const seq = ++editorCtx.assembleSeq;
  const fullUnits = Array.isArray(opts.fullUnits) ? opts.fullUnits : [];
  const overrideUnits = Array.isArray(opts.overrideUnits) ? opts.overrideUnits : [];
  try {
    const data = await api(`/api/file/${encodeURIComponent(store.CURRENT_STEM)}/assemble`, {
      method: "POST",
      body: JSON.stringify({
        selections: selectionsPayload(),
        current_extract: $("txt-extract") ? $("txt-extract").value : "",
        excerpts: excerptsPayload(),
        full_units: fullUnits,
        override_units: overrideUnits,
        style: $("sel-style").value,
        abstract: $("txt-abstract").value,
      }),
    });
    if (seq !== editorCtx.assembleSeq) return;
    store.CUSTOM_EDITED = false;
    const nextExcerpts = normalizeExcerptMap(
      data.excerpts || (data.checks && data.checks.matched_excerpts) || {}
    );
    store.EXCERPTS = nextExcerpts;
    for (const u of fullUnits) {
      setRememberedExcerpt(Number(u.doc), Number(u.id), null);
    }
    for (const [dnKey, uMap] of Object.entries(nextExcerpts)) {
      const dn = Number(dnKey);
      for (const [uidKey, spans] of Object.entries(uMap || {})) {
        setRememberedExcerpt(dn, Number(uidKey), spans);
      }
    }
    $("txt-extract").value = data.extract || "";
    renderDocsUnits({ preserveScroll: true });
    renderChecks(data.checks);
    syncVersionControls();
    await autoSaveSilent();
  } catch (err) {
    if (seq === editorCtx.assembleSeq) {
      showToast(err.message, true);
    }
  }
}

export function scheduleCheck() {
  clearTimeout(editorCtx.checkTimer);
  editorCtx.checkTimer = setTimeout(async () => {
    editorCtx.checkTimer = null;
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
        selections: selectionsPayload(),
        excerpts: excerptsPayload(),
      }),
    });
    if (data.checks && data.checks.matched_units) {
      const prevExcerpts = store.EXCERPTS || {};
      const nextSelections = {};
      for (const d of store.CURRENT_UNITS.docs || []) nextSelections[d.n] = new Set();
      for (const u of data.checks.matched_units) {
        if (!nextSelections[u.doc]) nextSelections[u.doc] = new Set();
        nextSelections[u.doc].add(Number(u.id));
      }
      const nextExcerpts = normalizeExcerptMap(data.checks.matched_excerpts || {});

      // Giữ nhớ phần trích 1 phần của các câu vừa rời khỏi bản trích chọn
      for (const [dnKey, uMap] of Object.entries(prevExcerpts)) {
        const dn = Number(dnKey);
        for (const [uidKey, spans] of Object.entries(uMap || {})) {
          const uid = Number(uidKey);
          if (!(nextSelections[dn] && nextSelections[dn].has(uid)) && spans && spans.length) {
            setRememberedExcerpt(dn, uid, spans);
          }
        }
      }
      // Đồng bộ trí nhớ với các câu đang khớp hiện tại (nếu người duyệt tự gõ trả về trọn câu -> xóa trí nhớ cũ)
      for (const [dnKey, selSet] of Object.entries(nextSelections)) {
        const dn = Number(dnKey);
        for (const uid of selSet) {
          const curSpans = nextExcerpts[dn] && nextExcerpts[dn][uid];
          if (curSpans && curSpans.length) {
            setRememberedExcerpt(dn, uid, curSpans);
          } else {
            setRememberedExcerpt(dn, uid, null);
          }
        }
      }

      store.SELECTIONS = nextSelections;
      store.EXCERPTS = nextExcerpts;
      updateUnitHighlights();
    }
    renderChecks(data.checks);
    syncVersionControls();
  } catch (err) {
    showToast(err.message, true);
  }
}

export function updateUnitHighlights() {
  const unitLookup = {};
  for (const d of (store.CURRENT_UNITS && store.CURRENT_UNITS.docs) || []) {
    unitLookup[d.n] = {};
    for (const u of d.units || []) {
      unitLookup[d.n][u.id] = u;
    }
  }
  const busy = isStemBusy(store.CURRENT_STEM);
  document.querySelectorAll(".unit-item").forEach((el) => {
    const dn = Number(el.dataset.doc);
    const uid = Number(el.dataset.uid);
    const on = Boolean(store.SELECTIONS[dn] && store.SELECTIONS[dn].has(uid));
    const unit = unitLookup[dn] && unitLookup[dn][uid];
    const cb = el.querySelector("input");
    if (cb) cb.checked = on;

    if (!unit) {
      el.classList.toggle("selected", on);
      el.classList.remove("is-partial");
      return;
    }

    const desc = describeUnitDisplay(dn, unit, on);
    el.classList.toggle("selected", on);
    el.classList.toggle("is-partial", desc.isPartial);

    const idEl = el.querySelector(".unit-id");
    if (idEl) idEl.innerHTML = desc.idHtml;
    const txtEl = el.querySelector(".unit-text");
    if (txtEl) txtEl.innerHTML = desc.textHtml;

    const actions = el.querySelector(".unit-actions");
    if (actions) {
      let fullBtn = actions.querySelector(".btn-unit-full");
      if (desc.isPartial) {
        if (!fullBtn) {
          fullBtn = document.createElement("button");
          fullBtn.type = "button";
          fullBtn.className = "btn-unit-full";
          fullBtn.textContent = "Cả câu";
          fullBtn.addEventListener("click", (e) => {
            e.preventDefault();
            e.stopPropagation();
            selectFullUnit(dn, unit.id);
          });
          actions.insertBefore(fullBtn, actions.firstChild);
        }
        fullBtn.disabled = busy;
        fullBtn.title = `Chuyển câu [${unit.id}] sang trích trọn cả câu (${desc.totalWords} từ)`;
      } else if (fullBtn) {
        fullBtn.remove();
      }
      const excBtn = actions.querySelector(".btn-unit-excerpt");
      if (excBtn) {
        excBtn.disabled = busy;
        excBtn.classList.toggle("is-active", desc.isPartial);
        excBtn.textContent = desc.isPartial ? "✎ 1 phần" : "1 phần";
        excBtn.title = desc.isPartial
          ? `Chỉnh sửa vùng trích 1 phần của câu [${unit.id}]`
          : `Chọn trích 1 phần ý chính của câu [${unit.id}]`;
      }
    }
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

  const riskBox = $("eval-risk-box");
  if (riskBox) {
    const er = m.eval_risk;
    if (er && er.available) {
      const lvl = er.risk_level || "low";
      const pct = er.pass_prob !== undefined && er.pass_prob !== null ? `${Math.round(Number(er.pass_prob) * 100)}%` : "—";
      const rPct = er.rouge_fail_prob !== undefined && er.rouge_fail_prob !== null ? `${Math.round(Number(er.rouge_fail_prob) * 100)}%` : "—";
      const gPct = er.geval_fail_prob !== undefined && er.geval_fail_prob !== null ? `${Math.round(Number(er.geval_fail_prob) * 100)}%` : "—";
      const bPct = er.bart_fail_prob !== undefined && er.bart_fail_prob !== null ? `${Math.round(Number(er.bart_fail_prob) * 100)}%` : "—";
      const lbl = lvl === "high" ? "🔴 Rủi ro trượt cao" : lvl === "medium" ? "🟡 Cần lưu ý" : "🟢 Vùng an toàn";
      const reasons = Array.isArray(er.top_reasons) ? er.top_reasons.filter(Boolean) : [];
      const reasonsHtml = reasons.length
        ? `<ul class="eval-risk-reasons">${reasons.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul>`
        : "";
      riskBox.className = `eval-risk-box eval-risk-box-${lvl}`;
      riskBox.innerHTML = `
        <div class="eval-risk-head">
          <strong>🎯 Dự báo Đạt: ${pct} (${lbl})</strong>
          <span class="eval-risk-sub">P(trượt ROUGE): <strong${er.rouge_high_risk ? ' style="color:#b91c1c"' : ""}>${rPct}</strong> · P(trượt G-Eval): <strong${er.geval_high_risk ? ' style="color:#b91c1c"' : ""}>${gPct}</strong> · P(trượt BART): <strong${er.bart_high_risk ? ' style="color:#b91c1c"' : ""}>${bPct}</strong></span>
        </div>
        ${reasonsHtml}
      `;
    } else {
      riskBox.className = "eval-risk-box hidden";
      riskBox.innerHTML = "";
    }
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
  const extractIssueHtml =
    j.extract_ok === false && j.extract_issue
      ? `<div class="issue-item issue-warning small-mt"><strong>[Bản trích chọn]</strong> ${escapeHtml(j.extract_issue)}</div>`
      : "";
  const issuesHtml = (j.issues || []).length
    ? `<ul>${j.issues.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul>`
    : `<div class="muted">Không phát hiện vấn đề nội dung.</div>`;
  box.innerHTML = `
    <div><strong>Trung bình: ${j.average} / 5.0</strong>
      (Phù hợp: ${j.relevance} · Liền mạch: ${j.coherence} · Nhất quán: ${j.consistency} · Trôi chảy: ${j.fluency})
      ${j.rewritten ? '<span class="badge">Đã tự viết lại 1 lần</span>' : ""}
    </div>
    <div class="small-mt">${escapeHtml(j.summary || "")}</div>
    ${extractIssueHtml}
    ${issuesHtml}
  `;
}

