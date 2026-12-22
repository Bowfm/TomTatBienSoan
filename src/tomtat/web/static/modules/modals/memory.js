// Hộp thoại Bộ nhớ tự học, Sổ tay quy tắc đúc kết và Hiệu chỉnh file nghi hủy
import { loadFileList, renderRpdStatus } from "../sidebar.js";
import { $, api, escapeHtml, showToast } from "../utils.js";
import { stopLogsPolling } from "./logs.js";
import { setPreviewModalWide } from "./shell.js";

export function buildDistillUiMeta(memInfo) {
  const isProxy = memInfo?.llm_provider === "openai_compat";
  const rawChain = Array.isArray(memInfo?.distill_model_chain)
    ? memInfo.distill_model_chain.map((m) => String(m || "").trim()).filter(Boolean)
    : [];
  const fallbackChain = isProxy
    ? [String(memInfo?.distill_primary_model || "gemini-pro").trim() || "gemini-pro"]
    : ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"];
  const chainList = rawChain.length ? rawChain : fallbackChain;
  const primaryModel = String(memInfo?.distill_primary_model || chainList[0] || "").trim() || chainList[0];
  const chainText = chainList.join(" → ");
  const effort = String(memInfo?.distill_reasoning_effort || "").trim();

  if (isProxy) {
    const effortSuffix = effort ? ` (Thinking: ${effort})` : "";
    const effortNoteHtml = effort ? ` · Thinking: <strong>${escapeHtml(effort)}</strong>` : "";
    return {
      isProxy: true,
      primaryModel,
      chainText,
      effort,
      buttonLabel: `✨ Đúc kết quy tắc mới (${primaryModel})`,
      buttonTitle: `Dùng ${chainText} qua Proxy Web${effortSuffix} tổng hợp các ca sửa nhãn và bài duyệt thành quy tắc ngắn gọn`,
      noteLeadHtml: `🔌 Model đúc kết (Proxy Web): <strong>${escapeHtml(chainText)}</strong>${effortNoteHtml}`,
      runningTitle: `Đang đúc kết quy tắc bằng ${primaryModel}...`,
      runningMessage: `Đang gọi ${chainText} qua Proxy Web${effortSuffix}...`,
      doneFallbackModel: primaryModel,
    };
  }

  return {
    isProxy: false,
    primaryModel,
    chainText,
    effort: "",
    buttonLabel: "✨ Đúc kết quy tắc mới (Flash-Lite)",
    buttonTitle: `Dùng ${chainText} tổng hợp các ca sửa nhãn và bài duyệt thành quy tắc ngắn gọn (tốn 1 lượt Flash-Lite, 0 RPD model chính)`,
    noteLeadHtml: `🔒 Model đúc kết khóa cứng: <strong>${escapeHtml(chainText)}</strong> · <strong>0 RPD</strong> lên model chính (Hydrogen / 3.8 / 3.6).`,
    runningTitle: "Đang đúc kết quy tắc bằng Flash-Lite...",
    runningMessage: `Đang gọi ${chainText} (0 RPD model chính)...`,
    doneFallbackModel: "Flash-Lite",
  };
}

export async function openMemoryModal() {
  stopLogsPolling();
  setPreviewModalWide(true);
  if ($("preview-modal-title")) {
    $("preview-modal-title").textContent = "🧠 Bộ nhớ tự học & Sổ tay quy tắc";
  }
  const body = $("preview-modal-body");
  if (!body) return;
  body.innerHTML = `<div class="muted" style="padding:16px">Đang tải thông tin bộ nhớ tự học...</div>`;
  $("preview-modal").classList.remove("hidden");

  let memInfo = null;
  let busyOp = false;
  let statusBanner = null;

  const parseLines = (raw) =>
    String(raw || "")
      .split(/\r?\n/)
      .map((ln) => ln.replace(/^\s*[-•*]+\s*/, "").trim())
      .filter(Boolean);

  const renderContent = () => {
    if (!memInfo) {
      body.innerHTML = `<div class="muted" style="padding:16px">Không tải được dữ liệu bộ nhớ.</div>`;
      return;
    }
    const dr = memInfo.distilled_rules || {};
    const distillUi = buildDistillUiMeta(memInfo);
    const byStyle = memInfo.history_by_style || {};
    const stylePillsHtml = Object.entries(byStyle)
      .map(
        ([stName, cnt]) =>
          `<span class="mem-style-pill">${escapeHtml(stName)}: <strong>${Number(cnt || 0)}</strong></span>`
      )
      .join("");

    const bannerHtml = statusBanner
      ? `<div class="mem-banner mem-banner-${escapeHtml(statusBanner.tone || "info")}">
           <strong>${escapeHtml(statusBanner.title || "")}</strong>
           ${statusBanner.message ? ` — ${escapeHtml(statusBanner.message)}` : ""}
         </div>`
      : "";

    const labelRulesText = (dr.label_rules || []).join("\n");
    const extractRulesText = (dr.extract_rules || []).join("\n");
    const absRulesText = (dr.abstract_rules || []).join("\n");
    const judgeNotesText = (dr.judge_calibration_notes || []).join("\n");
    const vpCnt = Number(memInfo.verified_pass_count || 0);
    const vfCnt = Number(memInfo.verified_fail_count || 0);
    const styleRulesObj = dr.style_rules || {};
    const styleRulesEntries = Object.entries(styleRulesObj).filter(([, arr]) => Array.isArray(arr) && arr.length > 0);
    const styleRulesSummaryHtml = styleRulesEntries.length
      ? `<div class="mem-subrules-box">
           <div class="muted" style="font-size:12px;margin-bottom:4px"><strong>Quy tắc bổ sung theo từng phong cách:</strong></div>
           ${styleRulesEntries
        .map(
          ([sName, arr]) =>
            `<div class="mem-subrule-item"><em>${escapeHtml(sName)}:</em> ${arr.map((x) => escapeHtml(x)).join(" · ")}</div>`
        )
        .join("")}
         </div>`
      : "";

    const ruleStats = Array.isArray(memInfo.suspicious_rule_stats) ? memInfo.suspicious_rule_stats : [];
    const ruleStatsRows = ruleStats.length
      ? ruleStats
        .map((r) => {
          const pct = r.total ? `${Math.round((Number(r.precision || 0)) * 100)}%` : "—";
          const badge = r.hard
            ? `<span class="mem-tag mem-tag-hard">Luật cứng</span>`
            : r.suppressed && memInfo.calibration_enabled
              ? `<span class="mem-tag mem-tag-suppressed">Đã tự hạ (báo nhầm nhiều)</span>`
              : `<span class="mem-tag mem-tag-on">Đang bật</span>`;
          return `<tr>
              <td><strong>${escapeHtml(r.label_vi || r.rule_id)}</strong><div class="muted" style="font-size:11px">${escapeHtml(r.rule_id)}</div></td>
              <td style="text-align:center">${Number(r.tp || 0)}</td>
              <td style="text-align:center">${Number(r.fp || 0)}</td>
              <td style="text-align:center"><strong>${pct}</strong></td>
              <td style="text-align:center">${badge}</td>
            </tr>`;
        })
        .join("")
      : `<tr><td colspan="5" class="muted" style="text-align:center;padding:10px">Chưa có thống kê đánh giá luật nghi hủy nào.</td></tr>`;

    const recentSusp = Array.isArray(memInfo.suspicious_recent) ? memInfo.suspicious_recent : [];
    const recentSuspRows = recentSusp.length
      ? recentSusp
        .map((item) => {
          const isInv = item.decision === "invalid";
          const decBadge = isInv
            ? `<span class="badge-suspicious-invalid">⛔ Hủy bài</span>`
            : `<span class="badge-suspicious-valid">✓ Hợp lệ</span>`;
          const srcLabel =
            item.source === "manual" ? "Thủ công" : item.source === "learned" ? "Tự học" : "Luật cảnh báo";
          return `<tr>
              <td><strong>${escapeHtml(item.stem)}.docx</strong><div class="muted" style="font-size:11px">${escapeHtml(srcLabel)}</div></td>
              <td>${decBadge}</td>
              <td>${escapeHtml(item.user_reason || (item.triggered_rules || []).join(", ") || "—")}</td>
              <td class="mem-snip-cell">${escapeHtml(item.snippet || "")}</td>
              <td style="text-align:center">
                <button type="button" class="btn btn-sm" data-mem-del-susp="${escapeHtml(item.stem)}" ${busyOp ? "disabled" : ""}
                  title="Xóa mẫu này khỏi lịch sử tự học nghi hủy">✕ Gỡ</button>
              </td>
            </tr>`;
        })
        .join("")
      : `<tr><td colspan="5" class="muted" style="text-align:center;padding:10px">Chưa có mẫu file nghi hủy / hủy thủ công nào được ghi nhớ.</td></tr>`;

    body.innerHTML = `
      <div class="mem-modal-wrap">
        ${bannerHtml}

        <!-- PHẦN 1: TỔNG QUAN & KHO BÀI TƯƠNG ĐỒNG -->
        <section class="mem-section">
          <div class="mem-sec-head">
            <h4>1. Kho lịch sử bài duyệt &amp; Truy xuất ví dụ giống nhất (Offline — 0 API)</h4>
            <button type="button" id="btn-mem-backfill" class="btn btn-sm" ${busyOp ? "disabled" : ""}
              title="Quét thư mục work/ để nạp thêm các bài đã duyệt và file nghi hủy trước đây vào kho tìm kiếm">📥 Quét nạp lịch sử từ work/</button>
          </div>
          <div class="mem-kpi-grid">
            <div class="mem-kpi"><span>Tổng lượt duyệt</span><strong>${Number(memInfo.total_approved_learned || 0)}</strong></div>
            <div class="mem-kpi">
              <span>Kho tìm tương đồng</span>
              <strong>${Number(memInfo.history_count || 0)} bài</strong>
              ${vpCnt > 0 || vfCnt > 0 ? `<small class="muted" style="font-size:11px">✅ ${vpCnt} đạt thật · ⛔ ${vfCnt} không đạt (bị lọc)</small>` : ""}
            </div>
            <div class="mem-kpi"><span>Ca sửa nhãn đã nhớ</span><strong>${Number(memInfo.corrections_count || 0)} ca</strong></div>
            <div class="mem-kpi"><span>Lịch sử file hủy</span><strong>${Number(memInfo.suspicious_invalid_count || 0)} hủy / ${Number(memInfo.suspicious_valid_count || 0)} hợp lệ</strong></div>
          </div>
          <div class="mem-style-pills">${stylePillsHtml}</div>
          <div class="muted" style="font-size:12px;margin-top:6px">
            Khi chạy <strong>Gán nhãn</strong> và <strong>Biên soạn</strong>, hệ thống tự động dùng TF-IDF tiếng Việt chọn đúng các bài cũ tương đồng nhất (ưu tiên ca bạn từng sửa nhãn) để đưa vào prompt.
          </div>
        </section>

        <!-- PHẦN 2: SỔ TAY QUY TẮC RIÊNG (PHƯƠNG ÁN 3) -->
        <section class="mem-section">
          <div class="mem-sec-head">
            <h4>2. Sổ tay quy tắc đúc kết (Phương án 3)</h4>
            <button type="button" id="btn-mem-distill" class="btn btn-sm btn-primary" ${busyOp ? "disabled" : ""}
              title="${escapeHtml(distillUi.buttonTitle)}">
              ${busyOp ? "⏳ Đang xử lý..." : escapeHtml(distillUi.buttonLabel)}
            </button>
          </div>
          <div class="mem-model-note">
            ${distillUi.noteLeadHtml}
            ${dr.updated_at ? ` · Cập nhật gần nhất: <em>${escapeHtml(dr.updated_at)}</em> (${escapeHtml(dr.model_used || "thủ công")})` : ""}
          </div>
          ${dr.summary ? `<div class="mem-distill-summary">💡 ${escapeHtml(dr.summary)}</div>` : ""}
          <label class="chk-inline" style="margin:8px 0;font-size:13px">
            <input type="checkbox" id="chk-mem-rules-enabled" ${dr.enabled !== false ? "checked" : ""} ${busyOp ? "disabled" : ""}>
            <strong>Áp dụng Sổ tay quy tắc này vào prompt Gán nhãn, Trích chọn, Biên soạn &amp; G-Eval</strong>
          </label>
          <div class="mem-rules-grid">
            <div>
              <label for="txt-mem-label-rules" class="mem-label">Quy tắc phân loại nhãn (mỗi dòng 1 quy tắc):</label>
              <textarea id="txt-mem-label-rules" rows="5" spellcheck="false" placeholder="Chưa có quy tắc nhãn. Bấm '✨ Đúc kết quy tắc mới' hoặc tự nhập mỗi dòng 1 quy tắc...">${escapeHtml(labelRulesText)}</textarea>
            </div>
            <div>
              <label for="txt-mem-extract-rules" class="mem-label">Quy tắc trích chọn tối ưu ROUGE-2 (mỗi dòng 1 quy tắc):</label>
              <textarea id="txt-mem-extract-rules" rows="5" spellcheck="false" placeholder="Chưa có quy tắc trích chọn. Bấm '✨ Đúc kết quy tắc mới' (có đối chiếu Đạt vs Trượt) hoặc tự nhập...">${escapeHtml(extractRulesText)}</textarea>
            </div>
            <div>
              <label for="txt-mem-abs-rules" class="mem-label">Quy tắc biên soạn chung (mỗi dòng 1 quy tắc):</label>
              <textarea id="txt-mem-abs-rules" rows="5" spellcheck="false" placeholder="Chưa có quy tắc biên soạn. Bấm '✨ Đúc kết quy tắc mới' hoặc tự nhập mỗi dòng 1 quy tắc...">${escapeHtml(absRulesText)}</textarea>
            </div>
            <div>
              <label for="txt-mem-judge-notes" class="mem-label">Ghi chú hiệu chỉnh giám khảo G-Eval (mỗi dòng 1 ý):</label>
              <textarea id="txt-mem-judge-notes" rows="5" spellcheck="false" placeholder="Các điểm dễ làm tụt G-Eval dưới 4,25 rút ra từ dữ liệu chấm thật...">${escapeHtml(judgeNotesText)}</textarea>
            </div>
          </div>
          ${styleRulesSummaryHtml}
          <div style="margin-top:8px;display:flex;justify-content:flex-end">
            <button type="button" id="btn-mem-save-rules" class="btn btn-sm" ${busyOp ? "disabled" : ""}>💾 Lưu chỉnh sửa quy tắc</button>
          </div>
        </section>

        <!-- PHẦN 3: TỰ HỌC CẢNH BÁO FILE NGHI HỦY (PHƯƠNG ÁN 2) -->
        <section class="mem-section">
          <div class="mem-sec-head">
            <h4>3. Tự học cảnh báo File nghi hủy (Phương án 2 — Offline 0 API)</h4>
            <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
              <label class="chk-inline" style="margin:0;font-size:12.5px">
                <input type="checkbox" id="chk-mem-cal-enabled" ${memInfo.calibration_enabled !== false ? "checked" : ""} ${busyOp ? "disabled" : ""}>
                Tự hạ luật mềm hay báo oan
              </label>
              <button type="button" id="btn-mem-reset-cal" class="btn btn-sm" ${busyOp ? "disabled" : ""}
                title="Đặt lại thống kê báo nhầm để bật lại toàn bộ luật mềm">↺ Bật lại các luật mềm</button>
            </div>
          </div>
          <div class="muted" style="font-size:12px;margin-bottom:8px">
            Luật mềm tự động hạ khi đánh giá ≥ ${Number(memInfo.calibration_min_samples || 6)} lần và tỉ lệ đúng ≤ ${Math.round(Number(memInfo.calibration_max_precision || 0.25) * 100)}%. Các bài bạn bấm <strong>⛔ Đánh dấu hủy</strong> được dùng để đối chiếu và tự động gắn cờ <code>[Học từ bài đã hủy]</code> cho bài mới tương tự.
          </div>
          <table class="mem-table">
            <thead>
              <tr>
                <th>Luật cảnh báo</th>
                <th style="width:90px;text-align:center">Báo đúng (Hủy)</th>
                <th style="width:105px;text-align:center">Báo nhầm (Hợp lệ)</th>
                <th style="width:90px;text-align:center">Tỉ lệ đúng</th>
                <th style="width:160px;text-align:center">Trạng thái</th>
              </tr>
            </thead>
            <tbody>${ruleStatsRows}</tbody>
          </table>

          <h5 style="margin:12px 0 6px 0;font-size:13px">Các mẫu nghi hủy / hủy thủ công đã ghi nhớ gần đây (${recentSusp.length}):</h5>
          <table class="mem-table">
            <thead>
              <tr>
                <th style="width:130px">File</th>
                <th style="width:95px">Quyết định</th>
                <th style="width:180px">Lý do / Luật</th>
                <th>Đoạn trích</th>
                <th style="width:76px;text-align:center">Thao tác</th>
              </tr>
            </thead>
            <tbody>${recentSuspRows}</tbody>
          </table>
        </section>
      </div>
    `;

    const btnBackfill = $("btn-mem-backfill");
    if (btnBackfill) {
      btnBackfill.addEventListener("click", async () => {
        busyOp = true;
        renderContent();
        try {
          const res = await api("/api/memory/backfill", { method: "POST", body: JSON.stringify({}) });
          memInfo = { ...memInfo, ...(res.summary || {}) };
          statusBanner = {
            tone: "ok",
            title: "Đã quét nạp lịch sử từ work/",
            message: `Nạp thêm ${res.imported_approved || 0} bài đã duyệt và ${res.imported_suspicious || 0} quyết định file nghi hủy.`,
          };
          await loadFileList(true);
        } catch (err) {
          statusBanner = { tone: "err", title: "Lỗi quét nạp", message: err.message };
        } finally {
          busyOp = false;
          renderContent();
        }
      });
    }

    const btnDistill = $("btn-mem-distill");
    if (btnDistill) {
      btnDistill.addEventListener("click", async () => {
        busyOp = true;
        statusBanner = {
          tone: "info",
          title: distillUi.runningTitle,
          message: distillUi.runningMessage,
        };
        renderContent();
        try {
          const res = await api("/api/memory/distill", { method: "POST", body: JSON.stringify({}) });
          memInfo = { ...memInfo, ...(res.summary || {}) };
          if (res.rpd_status) renderRpdStatus(res.rpd_status);
          const pairsN = Number(res.contrastive_pairs_used || 0);
          statusBanner = {
            tone: "ok",
            title: `Đã đúc kết xong bằng ${res.model_used || distillUi.doneFallbackModel} (${res.duration_s || 0}s)`,
            message: pairsN > 0
              ? `Đã đối chiếu ${pairsN} cặp Đạt vs Trượt. Sổ tay quy tắc (Nhãn, Trích chọn, Biên soạn & G-Eval) đã lưu và bật tự động.`
              : "Sổ tay quy tắc đã được lưu và bật tự động cho các lần chạy sau.",
          };
          await loadFileList(true);
        } catch (err) {
          statusBanner = { tone: "err", title: "Không thể đúc kết quy tắc", message: err.message };
        } finally {
          busyOp = false;
          renderContent();
        }
      });
    }

    const btnSaveRules = $("btn-mem-save-rules");
    if (btnSaveRules) {
      btnSaveRules.addEventListener("click", async () => {
        busyOp = true;
        const enabledVal = $("chk-mem-rules-enabled") ? $("chk-mem-rules-enabled").checked : true;
        const lblRules = parseLines($("txt-mem-label-rules") ? $("txt-mem-label-rules").value : "");
        const extRules = parseLines($("txt-mem-extract-rules") ? $("txt-mem-extract-rules").value : "");
        const absRules = parseLines($("txt-mem-abs-rules") ? $("txt-mem-abs-rules").value : "");
        const jdgNotes = parseLines($("txt-mem-judge-notes") ? $("txt-mem-judge-notes").value : "");
        renderContent();
        try {
          const res = await api("/api/memory/rules", {
            method: "POST",
            body: JSON.stringify({
              enabled: enabledVal,
              label_rules: lblRules,
              extract_rules: extRules,
              abstract_rules: absRules,
              judge_calibration_notes: jdgNotes,
            }),
          });
          memInfo = { ...memInfo, ...(res.summary || {}) };
          statusBanner = {
            tone: "ok",
            title: "Đã lưu Sổ tay quy tắc",
            message: `${lblRules.length} nhãn · ${extRules.length} trích chọn · ${absRules.length} biên soạn · ${jdgNotes.length} G-Eval (${enabledVal ? "đang bật" : "đang tắt"}).`,
          };
          await loadFileList(true);
        } catch (err) {
          statusBanner = { tone: "err", title: "Lỗi lưu quy tắc", message: err.message };
        } finally {
          busyOp = false;
          renderContent();
        }
      });
    }

    const chkCal = $("chk-mem-cal-enabled");
    if (chkCal) {
      chkCal.addEventListener("change", async () => {
        busyOp = true;
        const nextVal = chkCal.checked;
        renderContent();
        try {
          const res = await api("/api/memory/suspicious/calibration", {
            method: "POST",
            body: JSON.stringify({ enabled: nextVal }),
          });
          memInfo = { ...memInfo, ...(res.summary || {}) };
          statusBanner = {
            tone: "ok",
            title: nextVal ? "Đã bật tự hiệu chỉnh luật mềm" : "Đã tắt tự hiệu chỉnh luật mềm",
            message: "",
          };
          await loadFileList(true);
        } catch (err) {
          statusBanner = { tone: "err", title: "Lỗi cập nhật", message: err.message };
        } finally {
          busyOp = false;
          renderContent();
        }
      });
    }

    const btnResetCal = $("btn-mem-reset-cal");
    if (btnResetCal) {
      btnResetCal.addEventListener("click", async () => {
        busyOp = true;
        renderContent();
        try {
          const res = await api("/api/memory/suspicious/reset-calibration", {
            method: "POST",
            body: JSON.stringify({}),
          });
          memInfo = { ...memInfo, ...(res.summary || {}) };
          statusBanner = {
            tone: "ok",
            title: "Đã đặt lại hiệu chỉnh",
            message: "Toàn bộ luật mềm nghi hủy đã được bật trở lại.",
          };
          await loadFileList(true);
        } catch (err) {
          statusBanner = { tone: "err", title: "Lỗi đặt lại", message: err.message };
        } finally {
          busyOp = false;
          renderContent();
        }
      });
    }

    body.querySelectorAll("button[data-mem-del-susp]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const stem = btn.dataset.memDelSusp;
        if (!stem) return;
        busyOp = true;
        renderContent();
        try {
          const res = await api("/api/memory/suspicious/delete", {
            method: "POST",
            body: JSON.stringify({ stem }),
          });
          memInfo = { ...memInfo, ...(res.summary || {}) };
          statusBanner = {
            tone: "ok",
            title: `Đã gỡ ${stem}.docx khỏi lịch sử học nghi hủy`,
            message: "",
          };
          await loadFileList(true);
        } catch (err) {
          statusBanner = { tone: "err", title: "Lỗi xóa mẫu", message: err.message };
        } finally {
          busyOp = false;
          renderContent();
        }
      });
    });
  };

  try {
    memInfo = await api("/api/memory");
    renderContent();
  } catch (err) {
    body.innerHTML = `<div class="mem-banner mem-banner-err">Không tải được thông tin bộ nhớ: ${escapeHtml(err.message)}</div>`;
  }
}
