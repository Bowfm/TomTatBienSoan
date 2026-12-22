// Hộp thoại Tối ưu Tỷ lệ Đạt (Eval-Driven Pass-Rate Optimizer): Hiệu chỉnh, Backtest, Phân tích, Rà rủi ro & Nhập kho
import { selectFile } from "../editor.js";
import { loadFileList, renderRpdStatus } from "../sidebar.js";
import { $, api, escapeHtml, showToast } from "../utils.js";
import { stopLogsPolling } from "./logs.js";
import { buildDistillUiMeta } from "./memory.js";
import { closePreviewModal } from "./preview.js";
import { setPreviewModalWide } from "./shell.js";

function fmtPct(val, digits = 1) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
  return `${(Number(val) * 100).toFixed(digits)}%`;
}

function fmtNum(val, digits = 3) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
  return Number(val).toFixed(digits);
}

function renderRiskBadgeHtml(riskLevel, passProb) {
  const pctText = passProb !== null && passProb !== undefined ? fmtPct(passProb, 0) : "—";
  if (riskLevel === "high") {
    return `<span class="eval-risk-pill eval-risk-high">🔴 ${pctText} · Rủi ro cao</span>`;
  }
  if (riskLevel === "medium") {
    return `<span class="eval-risk-pill eval-risk-med">🟡 ${pctText} · Cần lưu ý</span>`;
  }
  return `<span class="eval-risk-pill eval-risk-low">🟢 ${pctText} · An toàn</span>`;
}

function renderBreakdownCard(title, rows, firstColLabel) {
  const list = Array.isArray(rows) ? rows : [];
  if (!list.length) return "";
  const bodyRows = list
    .map((r) => {
      const rate = Number(r.pass_rate || 0);
      const cls = rate >= 0.85 ? "arch-rate-ok" : rate >= 0.65 ? "arch-rate-warn" : "arch-rate-bad";
      return `<tr>
        <td><strong>${escapeHtml(r.key || "")}</strong></td>
        <td style="text-align:right">${Number(r.total || 0)}</td>
        <td style="text-align:right">${Number(r.passed || 0)}</td>
        <td style="text-align:right">${Number(r.failed || 0)}</td>
        <td style="text-align:right"><span class="arch-rate-pill ${cls}">${fmtPct(rate)}</span></td>
        <td style="text-align:right">${Number(r.rouge_fail || 0)}</td>
        <td style="text-align:right">${Number(r.geval_fail || 0)}</td>
        <td style="text-align:right">${Number(r.bartscore_fail || 0)}</td>
      </tr>`;
    })
    .join("");
  return `
    <div class="arch-card">
      <div class="arch-card-title">${escapeHtml(title)}</div>
      <div class="rpd-table-wrap">
        <table class="mem-table">
          <thead>
            <tr>
              <th>${escapeHtml(firstColLabel)}</th>
              <th style="text-align:right">Tổng</th>
              <th style="text-align:right">Đạt</th>
              <th style="text-align:right">Không đạt</th>
              <th style="text-align:right">Tỷ lệ đạt</th>
              <th style="text-align:right">ROUGE</th>
              <th style="text-align:right">G-Eval</th>
              <th style="text-align:right">BART</th>
            </tr>
          </thead>
          <tbody>${bodyRows}</tbody>
        </table>
      </div>
    </div>
  `;
}

export async function openEvalOptModal(initialTab = "overview") {
  stopLogsPolling();
  setPreviewModalWide(true);
  if ($("preview-modal-title")) {
    $("preview-modal-title").textContent = "🎯 Tối ưu Tỷ lệ Đạt (Kho bài chấm · Hiệu chỉnh · Dự báo Rủi ro)";
  }
  const body = $("preview-modal-body");
  if (!body) return;
  body.innerHTML = `<div class="muted" style="padding:16px">Đang tải dữ liệu Tối ưu Tỷ lệ Đạt...</div>`;
  $("preview-modal").classList.remove("hidden");

  let activeTab = initialTab || "overview";
  let statusData = null;
  let analysisData = null;
  let predictData = null;
  let busyOp = false;
  let statusBanner = null;

  // Giữ trạng thái form tab Nhập kho qua các lần render
  let importExcelPath = "";
  let importDocxDirs = "";
  let importReportName = "";
  let importIncludeArchive = false;
  let importSyncMemory = true;
  let importAutoCalibrate = true;
  let importPassedText = "";
  let importFailedText = "";

  const loadStatus = async () => {
    statusData = await api("/api/eval-opt/status");
  };

  const ensureAnalysisLoaded = async () => {
    if (analysisData !== null) return;
    analysisData = await api("/api/eval-opt/analysis");
  };

  const loadPredictLive = async () => {
    predictData = await api("/api/eval-opt/predict");
  };

  const renderOverviewTab = () => {
    const corpus = (statusData && statusData.corpus) || {};
    const cal = statusData ? statusData.calibration : null;
    const eoCfg = (statusData && statusData.eval_opt_config) || {};
    const distillUi = buildDistillUiMeta(statusData || {});
    const totalGraded = Number(corpus.verified_pass || 0) + Number(corpus.verified_fail || 0);
    const hasCorpus = totalGraded > 0;
    const calEnabled = Boolean(cal && cal.enabled);

    const kpiHtml = `
      <div class="mem-kpi-grid">
        <div class="mem-kpi">
          <span>Kho dữ liệu chấm</span>
          <strong>${Number(corpus.total_samples || 0)} mẫu</strong>
          <small class="muted" style="font-size:11px">${Number(corpus.reports_count || 0)} đợt chấm · ${Number(corpus.ungraded || 0)} chưa chấm</small>
        </div>
        <div class="mem-kpi">
          <span>Đạt xác thực (Verified Pass)</span>
          <strong style="color:#047857">${Number(corpus.verified_pass || 0)} (${fmtPct(corpus.pass_rate)})</strong>
          <small class="muted" style="font-size:11px">Ưu tiên làm mẫu chuẩn (Few-Shot)</small>
        </div>
        <div class="mem-kpi">
          <span>Không đạt (Verified Fail)</span>
          <strong style="color:#b91c1c">${Number(corpus.verified_fail || 0)} bài</strong>
          <small class="muted" style="font-size:11px">Cấm làm mẫu dương · học tránh lỗi</small>
        </div>
        <div class="mem-kpi">
          <span>Cặp cải thiện (Trượt → Đạt)</span>
          <strong style="color:#1d4ed8">${Number(corpus.paired_improvements || 0)} cặp</strong>
          <small class="muted" style="font-size:11px">Tự phát hiện khi nhập nhiều đợt</small>
        </div>
      </div>
    `;

    const pipelineFlagsHtml = `
      <div class="eval-gate-pills">
        <span class="mem-tag ${calEnabled ? "mem-tag-on" : "mem-tag-suppressed"}">
          Hồ sơ hiệu chỉnh: ${calEnabled ? "ĐANG BẬT" : cal ? "ĐANG TẮT" : "CHƯA CHẠY"}
        </span>
        <span class="mem-tag ${eoCfg.extract_risk_retry !== false ? "mem-tag-on" : "mem-tag-suppressed"}">
          Tự tinh chỉnh Trích chọn khi ROUGE rủi ro cao: ${eoCfg.extract_risk_retry !== false ? "Bật" : "Tắt"}
        </span>
        <span class="mem-tag ${eoCfg.smart_auto_judge !== false ? "mem-tag-on" : "mem-tag-suppressed"}">
          Smart Auto-Judge (G-Eval/BART rủi ro cao): ${eoCfg.smart_auto_judge !== false ? "Bật" : "Tắt"}
        </span>
      </div>
    `;

    let cvTableHtml = `<div class="muted" style="padding:10px">Chưa có mô hình hiệu chỉnh. Hãy nhập kho bài đã chấm rồi bấm <strong>⚙️ Hiệu chỉnh &amp; Backtest (0 API)</strong>.</div>`;
    let backtestHtml = "";
    let segmentsHtml = "";

    if (cal && cal.risk_models) {
      const modelOrder = [
        ["rouge", "ROUGE-2 (Trích chọn)"],
        ["geval", "G-Eval (Biên soạn)"],
        ["bartscore", "BARTScore (Bám nguồn)"],
      ];
      const cvRows = modelOrder
        .map(([key, label]) => {
          const m = cal.risk_models[key];
          if (!m) return "";
          const hm = m.high_risk_metrics || {};
          const badge = m.active
            ? `<span class="mem-tag mem-tag-on">ACTIVE</span>`
            : `<span class="mem-tag mem-tag-suppressed">${escapeHtml(m.mode || "heuristic")}</span>`;
          return `<tr>
            <td><strong>${escapeHtml(label)}</strong>${m.reason ? `<div class="muted" style="font-size:11px">${escapeHtml(m.reason)}</div>` : ""}</td>
            <td style="text-align:center">${badge}</td>
            <td style="text-align:right">${Number(m.n_fail || 0)}</td>
            <td style="text-align:right"><strong>${m.cv_auc != null ? fmtNum(m.cv_auc, 3) : "—"}</strong></td>
            <td style="text-align:right">${m.cv_ap != null ? fmtNum(m.cv_ap, 3) : "—"}</td>
            <td style="text-align:right">${hm.recall != null ? fmtPct(hm.recall) : "—"}</td>
            <td style="text-align:right">${hm.precision != null ? fmtPct(hm.precision) : "—"}</td>
            <td style="text-align:right">${hm.fpr != null ? fmtPct(hm.fpr) : "—"}</td>
          </tr>`;
        })
        .join("");
      cvTableHtml = `
        <div class="rpd-table-wrap">
          <table class="mem-table">
            <thead>
              <tr>
                <th>Mô hình dự báo rủi ro (5-fold CV)</th>
                <th style="text-align:center">Trạng thái</th>
                <th style="text-align:right">Mẫu lỗi</th>
                <th style="text-align:right">CV AUC</th>
                <th style="text-align:right">CV AP</th>
                <th style="text-align:right">Bắt trượt (High)</th>
                <th style="text-align:right">Độ chính xác</th>
                <th style="text-align:right">Báo nhầm Đạt (FPR)</th>
              </tr>
            </thead>
            <tbody>${cvRows}</tbody>
          </table>
        </div>
      `;

      const bt = cal.backtest || {};
      const btPass = bt.on_verified_pass || {};
      const btFail = bt.on_verified_fail_all || {};
      if (btFail.total) {
        const gainStr = btFail.current_error_caught
          ? `${(Number(btFail.high_risk_flagged || 0) / Number(btFail.current_error_caught)).toFixed(1)}×`
          : "—";
        backtestHtml = `
          <div class="eval-backtest-box">
            <strong>📊 So sánh hiệu quả Backtest trên ${Number(cal.sample_count || 0)} bài đã chấm:</strong>
            <div class="eval-backtest-grid">
              <div class="eval-bt-item">
                <span>Luật ERROR cũ bắt trúng bài trượt</span>
                <strong>${Number(btFail.current_error_caught || 0)}/${Number(btFail.total || 0)} (${fmtPct(btFail.current_error_rate)})</strong>
              </div>
              <div class="eval-bt-item">
                <span>Bộ dự báo Rủi ro Cao (🔴) bắt trúng</span>
                <strong style="color:#047857">${Number(btFail.high_risk_flagged || 0)}/${Number(btFail.total || 0)} (${fmtPct(btFail.high_risk_rate)}) · tăng ${gainStr}</strong>
              </div>
              <div class="eval-bt-item">
                <span>Tổng Đỏ + Vàng (🔴+🟡) bắt trúng</span>
                <strong style="color:#1d4ed8">${Number(btFail.medium_or_high_flagged || 0)}/${Number(btFail.total || 0)} (${fmtPct(btFail.medium_or_high_rate)})</strong>
              </div>
              <div class="eval-bt-item">
                <span>Tỷ lệ báo nhầm (🔴) trên bài Đạt thật</span>
                <strong>${Number(btPass.high_risk_flagged || 0)}/${Number(btPass.total || 0)} (${fmtPct(btPass.high_risk_rate)})</strong>
              </div>
            </div>
          </div>
        `;
      }

      const segsObj = (cal.budget_profile && cal.budget_profile.segments) || {};
      const segEntries = Object.entries(segsObj)
        .filter(([, s]) => s && Number(s.n || 0) >= 10)
        .sort((a, b) => {
          const sa = a[1].style === "*" ? "0" : a[1].style;
          const sb = b[1].style === "*" ? "0" : b[1].style;
          if (sa !== sb) return sa.localeCompare(sb);
          return String(a[1].length_bucket || "").localeCompare(String(b[1].length_bucket || ""));
        });
      if (segEntries.length) {
        const segRows = segEntries
          .map(([, s]) => {
            const changed =
              Number(s.mid_scale || 1) !== 1 || Number(s.high_scale || 1) !== 1 || Number(s.low_scale || 1) !== 1;
            const styleLbl = s.style === "*" ? "Tất cả phong cách" : s.style;
            const rateCls =
              Number(s.pass_rate || 0) >= 0.85
                ? "arch-rate-ok"
                : Number(s.pass_rate || 0) >= 0.65
                  ? "arch-rate-warn"
                  : "arch-rate-bad";
            return `<tr>
              <td><strong>${escapeHtml(styleLbl)}</strong></td>
              <td><code>${escapeHtml(s.length_bucket || "")}</code></td>
              <td style="text-align:right">${Number(s.n || 0)}</td>
              <td style="text-align:right"><span class="arch-rate-pill ${rateCls}">${fmtPct(s.pass_rate)}</span></td>
              <td style="text-align:right">${s.base_target_low}–${s.base_target_high} từ</td>
              <td style="text-align:right">${changed ? `<strong style="color:#1d4ed8">${s.target_low}–${s.target_high} từ (${Number(s.mid_scale || 1).toFixed(2)}×)</strong>` : `${s.target_low}–${s.target_high} từ`}</td>
              <td class="muted" style="font-size:11.5px">${escapeHtml(s.note || "")}</td>
            </tr>`;
          })
          .join("");
        segmentsHtml = `
          <section class="mem-section">
            <div class="mem-sec-head">
              <h4>3. Khoảng vàng Ngân sách Trích chọn (Empirical Bayes — khóa cứng 10%–50%, sàn dài ≥ 12%)</h4>
              <span class="muted" style="font-size:12px">${segEntries.length} phân khúc đủ mẫu (n ≥ 10)</span>
            </div>
            <div class="rpd-table-wrap" style="max-height:280px;overflow-y:auto">
              <table class="mem-table">
                <thead>
                  <tr>
                    <th>Phong cách</th>
                    <th>Độ dài gốc</th>
                    <th style="text-align:right">Mẫu</th>
                    <th style="text-align:right">Tỷ lệ Đạt</th>
                    <th style="text-align:right">Ngân sách nền</th>
                    <th style="text-align:right">Sau hiệu chỉnh</th>
                    <th>Ghi chú điều chỉnh</th>
                  </tr>
                </thead>
                <tbody>${segRows}</tbody>
              </table>
            </div>
          </section>
        `;
      }
    }

    const reports = Array.isArray(corpus.reports) ? corpus.reports : [];
    const reportsHtml = reports.length
      ? `<section class="mem-section">
          <div class="mem-sec-head">
            <h4>4. Lịch sử các đợt chấm đã nhập (${reports.length})</h4>
          </div>
          <div class="rpd-table-wrap">
            <table class="mem-table">
              <thead>
                <tr>
                  <th>Đợt chấm</th>
                  <th>File Excel</th>
                  <th style="text-align:right">Tổng</th>
                  <th style="text-align:right">Đạt</th>
                  <th style="text-align:right">Không đạt</th>
                  <th style="text-align:right">Tỷ lệ đạt</th>
                  <th>Thời gian nhập</th>
                </tr>
              </thead>
              <tbody>
                ${reports
                  .map(
                    (rp) => `<tr>
                      <td><strong>${escapeHtml(rp.report_name || rp.report_id || "")}</strong></td>
                      <td class="muted">${escapeHtml(rp.excel_file || "—")}</td>
                      <td style="text-align:right">${Number(rp.total_files || 0)}</td>
                      <td style="text-align:right;color:#047857">${Number(rp.matched_pass || 0)}</td>
                      <td style="text-align:right;color:#b91c1c">${Number(rp.matched_fail || 0)}</td>
                      <td style="text-align:right"><strong>${fmtPct(rp.pass_rate)}</strong></td>
                      <td class="muted" style="font-size:11.5px">${escapeHtml(rp.imported_at || "")}</td>
                    </tr>`
                  )
                  .join("")}
              </tbody>
            </table>
          </div>
        </section>`
      : "";

    return `
      <section class="mem-section">
        <div class="mem-sec-head">
          <h4>1. Tổng quan Kho bài đã chấm &amp; Điều khiển Hồ sơ Hiệu chỉnh</h4>
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
            <button type="button" id="btn-eval-calibrate" class="btn btn-sm btn-primary" ${busyOp || !hasCorpus ? "disabled" : ""}
              title="Hiệu chỉnh lại ngân sách thực nghiệm và huấn luyện 5-fold CV bộ dự báo rủi ro (0 API, <1s)">
              ${busyOp ? "⏳ Đang xử lý..." : "⚙️ Hiệu chỉnh & Backtest (0 API)"}
            </button>
            <button type="button" id="btn-eval-distill" class="btn btn-sm" ${busyOp || !hasCorpus ? "disabled" : ""}
              title="${escapeHtml(distillUi.buttonTitle)} (có đối chiếu cặp Đạt vs Trượt)">
              ✨ Đúc kết Quy tắc Đối chiếu
            </button>
          </div>
        </div>
        ${kpiHtml}
        ${pipelineFlagsHtml}
        <div style="margin-top:8px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px">
          <label class="chk-inline" style="margin:0;font-size:13px">
            <input type="checkbox" id="chk-eval-cal-enabled" ${calEnabled ? "checked" : ""} ${busyOp || !cal ? "disabled" : ""}>
            <strong>Bật áp dụng Hồ sơ Hiệu chỉnh &amp; Dự báo Rủi ro (<code>work/eval_calibration.json</code>)</strong>
          </label>
          ${cal && cal.updated_at ? `<span class="muted" style="font-size:11.5px">Lần chạy #${cal.run_id || 1} · Cập nhật: ${escapeHtml(cal.updated_at)}</span>` : ""}
        </div>
      </section>

      <section class="mem-section">
        <div class="mem-sec-head">
          <h4>2. Kết quả Kiểm định chéo 5-fold CV &amp; Backtest Bộ Dự báo Rủi ro</h4>
          <span class="muted" style="font-size:12px">Chỉ tự kích hoạt khi n_fail ≥ 20 và CV AUC ≥ 0,72</span>
        </div>
        ${cvTableHtml}
        ${backtestHtml}
      </section>

      ${segmentsHtml}
      ${reportsHtml}
    `;
  };

  const renderAnalysisTab = () => {
    if (!analysisData) {
      return `<div class="muted" style="padding:16px">Đang phân tích dữ liệu Đạt vs Không đạt...</div>`;
    }
    const ov = analysisData.overview || {};
    if (!ov.total_graded) {
      return `<div class="muted" style="padding:16px">Chưa có bài đã chấm trong kho <code>work/eval_corpus.sqlite</code>. Chuyển sang tab <strong>📥 Nhập kho</strong> để nạp dữ liệu.</div>`;
    }

    const metricPills = Object.entries(ov.by_metric || {})
      .map(([k, v]) => `<span class="arch-metric-pill"><strong>${escapeHtml(k)}</strong>: ${Number(v || 0)} bài</span>`)
      .join("");

    const sepRows = (list, label) => {
      const arr = Array.isArray(list) ? list.slice(0, 8) : [];
      if (!arr.length) return "";
      return `
        <div class="arch-card">
          <div class="arch-card-title">${escapeHtml(label)}</div>
          <div class="rpd-table-wrap">
            <table class="mem-table">
              <thead>
                <tr>
                  <th>Đặc trưng</th>
                  <th style="text-align:right">AUC</th>
                  <th style="text-align:right">Trung vị Lỗi</th>
                  <th style="text-align:right">Trung vị Đạt (p25–p75)</th>
                </tr>
              </thead>
              <tbody>
                ${arr
                  .map(
                    (f) => `<tr>
                      <td><code>${escapeHtml(f.feature)}</code></td>
                      <td style="text-align:right"><strong>${fmtNum(f.auc_fail_higher, 3)}</strong></td>
                      <td style="text-align:right">${f.fail_median != null ? fmtNum(f.fail_median, 3) : "—"}</td>
                      <td style="text-align:right">${f.ok_median != null ? fmtNum(f.ok_median, 3) : "—"} <span class="muted">(${f.ok_p25 ?? "—"}–${f.ok_p75 ?? "—"})</span></td>
                    </tr>`
                  )
                  .join("")}
              </tbody>
            </table>
          </div>
        </div>
      `;
    };

    return `
      <section class="mem-section">
        <div class="mem-sec-head">
          <h4>Phân bổ lỗi theo tiêu chí (${ov.verified_pass || 0} Đạt / ${ov.verified_fail || 0} Không đạt — ${fmtPct(ov.pass_rate)})</h4>
          <button type="button" id="btn-eval-refresh-analysis" class="btn btn-sm" ${busyOp ? "disabled" : ""}>🔄 Tính lại</button>
        </div>
        <div class="arch-metric-row">${metricPills || '<span class="muted">Không có dữ liệu lỗi.</span>'}</div>
        <div class="eval-analysis-grid">
          ${renderBreakdownCard("Theo Phong cách chức năng", analysisData.by_style, "Phong cách")}
          ${renderBreakdownCard("Theo Bậc độ dài văn bản gốc", analysisData.by_length_bucket, "Độ dài gốc (từ)")}
          ${renderBreakdownCard("Theo Số từ Bản trích chọn", analysisData.by_extract_words, "Số từ trích chọn")}
          ${renderBreakdownCard("Theo Tỷ lệ nén (Compress)", analysisData.by_compress, "Compress")}
          ${renderBreakdownCard("Theo Mật độ cụm phê phán ngoài nguồn", analysisData.by_critical_framing, "Cụm phê phán")}
          ${renderBreakdownCard("Theo Câu truy vấn (Query)", analysisData.by_query, "Nhóm Query")}
        </div>
        <div class="eval-analysis-grid" style="margin-top:10px">
          ${sepRows(analysisData.rouge_feature_separation, "Top đặc trưng tách biệt trượt ROUGE-2")}
          ${sepRows(analysisData.geval_feature_separation, "Top đặc trưng tách biệt trượt G-Eval")}
        </div>
      </section>
    `;
  };

  const renderPredictTab = () => {
    if (!predictData) {
      return `<div class="muted" style="padding:16px">Đang chấm điểm rủi ro cho các bài hiện có trong workspace...</div>`;
    }
    if (!predictData.available) {
      return `<div class="mem-banner mem-banner-info">${escapeHtml(predictData.reason || "Chưa bật hồ sơ hiệu chỉnh.")}</div>`;
    }
    const counts = predictData.counts || {};
    const items = Array.isArray(predictData.items) ? predictData.items : [];
    const rowsHtml = items.length
      ? items
          .map(
            (it) => `<tr>
              <td><strong>${escapeHtml(it.file)}</strong><div class="muted" style="font-size:11px">${escapeHtml(it.label || "(chưa nhãn)")}</div></td>
              <td>${renderRiskBadgeHtml(it.risk_level, it.pass_prob)}</td>
              <td style="text-align:right;${it.rouge_high_risk ? "color:#b91c1c;font-weight:700" : ""}">${fmtPct(it.rouge_fail_prob, 0)}</td>
              <td style="text-align:right;${it.geval_high_risk ? "color:#b91c1c;font-weight:700" : ""}">${fmtPct(it.geval_fail_prob, 0)}</td>
              <td style="font-size:11.8px;color:#334155">${(it.top_reasons || []).map((r) => `<div>• ${escapeHtml(r)}</div>`).join("") || '<span class="muted">Các chỉ số nằm trong vùng an toàn</span>'}</td>
              <td style="text-align:center">
                <button type="button" class="btn btn-sm" data-eval-open-stem="${escapeHtml(it.stem)}">👁 Mở duyệt</button>
              </td>
            </tr>`
          )
          .join("")
      : `<tr><td colspan="6" class="muted" style="text-align:center;padding:14px">Chưa có bài nào có nháp trong <code>input/</code> để dự báo.</td></tr>`;

    return `
      <section class="mem-section">
        <div class="mem-sec-head">
          <h4>Dự báo xác suất Đạt cho toàn bộ bài hiện có trong workspace (0 API)</h4>
          <button type="button" id="btn-eval-refresh-predict" class="btn btn-sm" ${busyOp ? "disabled" : ""}>🔄 Chấm lại</button>
        </div>
        <div class="mem-kpi-grid">
          <div class="mem-kpi"><span>Tổng bài có nháp</span><strong>${Number(counts.total || 0)}</strong></div>
          <div class="mem-kpi"><span>🔴 Rủi ro cao (cần rà ngay)</span><strong style="color:#b91c1c">${Number(counts.high || 0)}</strong></div>
          <div class="mem-kpi"><span>🟡 Cần lưu ý</span><strong style="color:#b45309">${Number(counts.medium || 0)}</strong></div>
          <div class="mem-kpi"><span>🟢 An toàn</span><strong style="color:#047857">${Number(counts.low || 0)}</strong></div>
        </div>
        <div class="rpd-table-wrap" style="max-height:420px;overflow-y:auto">
          <table class="mem-table">
            <thead>
              <tr>
                <th>File</th>
                <th>Dự báo Đạt</th>
                <th style="text-align:right">P(trượt ROUGE)</th>
                <th style="text-align:right">P(trượt G-Eval)</th>
                <th>Lý do chính</th>
                <th style="width:92px;text-align:center">Thao tác</th>
              </tr>
            </thead>
            <tbody>${rowsHtml}</tbody>
          </table>
        </div>
      </section>
    `;
  };

  const renderImportTab = () => `
    <section class="mem-section">
      <div class="mem-sec-head">
        <h4>Nhập kho bài đã chấm (.docx + Báo cáo Excel) vào <code>work/eval_corpus.sqlite</code></h4>
        <span class="muted" style="font-size:12px">Chỉ cần file <code>.docx</code> đã điền nhãn, không cần <code>state.json</code></span>
      </div>
      <div class="arch-form-grid">
        <div>
          <label class="mem-label" for="inp-eo-excel-file">Tải lên file Excel báo cáo chấm điểm (.xlsx/.xlsm):</label>
          <input type="file" id="inp-eo-excel-file" accept=".xlsx,.xlsm" class="arch-input">
          <div class="muted" style="font-size:11.5px;margin-top:3px">Hoặc nhập đường dẫn file cục bộ bên cạnh (ưu tiên file upload nếu chọn cả hai).</div>
        </div>
        <div>
          <label class="mem-label" for="inp-eo-excel-path">Đường dẫn file Excel cục bộ (tùy chọn):</label>
          <input type="text" id="inp-eo-excel-path" class="arch-input" value="${escapeHtml(importExcelPath)}" placeholder="vd: report/labeling_report_dot15_chamlan2ngay4_12.xlsx">
        </div>
      </div>

      <div class="arch-form-grid" style="margin-top:8px">
        <div>
          <label class="mem-label" for="txt-eo-docx-dirs">Thư mục chứa file .docx đã chấm (mỗi dòng 1 thư mục, quét đệ quy):</label>
          <textarea id="txt-eo-docx-dirs" rows="3" class="arch-textarea" placeholder="vd: work/graded_docx/dot15">${escapeHtml(importDocxDirs)}</textarea>
        </div>
        <div>
          <label class="mem-label" for="inp-eo-report-name">Tên đợt chấm (tùy chọn, dùng phân biệt lịch sử nhiều đợt):</label>
          <input type="text" id="inp-eo-report-name" class="arch-input" value="${escapeHtml(importReportName)}" placeholder="vd: dot16_ngay12_12">
          <div class="arch-check-row">
            <label class="chk-inline">
              <input type="checkbox" id="chk-eo-include-archive" ${importIncludeArchive ? "checked" : ""}>
              <span>Quét thêm các file đã xuất trong kho <code>archive/*/output/</code></span>
            </label>
            <label class="chk-inline">
              <input type="checkbox" id="chk-eo-sync-mem" ${importSyncMemory ? "checked" : ""}>
              <span>Đồng bộ Đạt thật / Không đạt vào <code>work/learned_memory.json</code></span>
            </label>
            <label class="chk-inline">
              <input type="checkbox" id="chk-eo-auto-cal" ${importAutoCalibrate ? "checked" : ""}>
              <span>Tự động chạy Hiệu chỉnh &amp; Backtest (0 API) ngay sau khi nhập</span>
            </label>
          </div>
        </div>
      </div>

      <details style="margin-top:8px">
        <summary style="cursor:pointer;font-size:12.5px;font-weight:600;color:#334155">Tùy chọn nâng cao: Dán danh sách stem Đạt / Không đạt bổ sung (khi không có file Excel)</summary>
        <div class="arch-form-grid" style="margin-top:6px">
          <div>
            <label class="mem-label" for="txt-eo-passed">Danh sách stem Đạt (tùy chọn):</label>
            <textarea id="txt-eo-passed" rows="3" class="arch-textarea" placeholder="S80123&#10;S80124">${escapeHtml(importPassedText)}</textarea>
          </div>
          <div>
            <label class="mem-label" for="txt-eo-failed">Danh sách stem Không đạt (tùy chọn):</label>
            <textarea id="txt-eo-failed" rows="3" class="arch-textarea" placeholder="S80999&#10;S81001">${escapeHtml(importFailedText)}</textarea>
          </div>
        </div>
      </details>

      <div style="margin-top:10px;display:flex;align-items:center;gap:10px;flex-wrap:wrap">
        <button type="button" id="btn-eo-import-run" class="btn btn-primary" ${busyOp ? "disabled" : ""}>
          ${busyOp ? "⏳ Đang đọc .docx & nhập kho..." : "📥 Nhập kho & Đồng bộ ngay"}
        </button>
        <span class="muted" style="font-size:12px">Hệ thống tự cache theo SHA-256 nên nhập lại hoặc nhập bổ sung đợt mới rất nhanh.</span>
      </div>
    </section>
  `;

  const render = () => {
    const bannerHtml = statusBanner
      ? `<div class="mem-banner mem-banner-${escapeHtml(statusBanner.tone || "info")}">
           <strong>${escapeHtml(statusBanner.title || "")}</strong>
           ${statusBanner.message ? ` — ${escapeHtml(statusBanner.message)}` : ""}
         </div>`
      : "";

    let tabBodyHtml = "";
    if (activeTab === "overview") tabBodyHtml = renderOverviewTab();
    else if (activeTab === "analysis") tabBodyHtml = renderAnalysisTab();
    else if (activeTab === "predict") tabBodyHtml = renderPredictTab();
    else if (activeTab === "import") tabBodyHtml = renderImportTab();

    body.innerHTML = `
      <div class="mem-modal-wrap">
        <div class="arch-tabs">
          <button type="button" class="arch-tab-btn ${activeTab === "overview" ? "active" : ""}" data-eo-tab="overview">⚙️ Hiệu chỉnh &amp; Backtest</button>
          <button type="button" class="arch-tab-btn ${activeTab === "analysis" ? "active" : ""}" data-eo-tab="analysis">📈 Phân tích Đạt vs Trượt</button>
          <button type="button" class="arch-tab-btn ${activeTab === "predict" ? "active" : ""}" data-eo-tab="predict">🎯 Rà rủi ro bài hiện tại</button>
          <button type="button" class="arch-tab-btn ${activeTab === "import" ? "active" : ""}" data-eo-tab="import">📥 Nhập kho (.docx + Excel)</button>
        </div>
        ${bannerHtml}
        ${tabBodyHtml}
      </div>
    `;

    // Lưu giá trị form tab Nhập kho khi gõ
    const bindInput = (id, setter, isChk = false) => {
      const el = $(id);
      if (!el) return;
      el.addEventListener(isChk ? "change" : "input", (e) => {
        setter(isChk ? Boolean(e.target.checked) : String(e.target.value || ""));
      });
    };
    bindInput("inp-eo-excel-path", (v) => { importExcelPath = v; });
    bindInput("txt-eo-docx-dirs", (v) => { importDocxDirs = v; });
    bindInput("inp-eo-report-name", (v) => { importReportName = v; });
    bindInput("chk-eo-include-archive", (v) => { importIncludeArchive = v; }, true);
    bindInput("chk-eo-sync-mem", (v) => { importSyncMemory = v; }, true);
    bindInput("chk-eo-auto-cal", (v) => { importAutoCalibrate = v; }, true);
    bindInput("txt-eo-passed", (v) => { importPassedText = v; });
    bindInput("txt-eo-failed", (v) => { importFailedText = v; });

    // Chuyển tab
    body.querySelectorAll("button[data-eo-tab]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const nextTab = btn.dataset.eoTab;
        if (!nextTab || nextTab === activeTab) return;
        activeTab = nextTab;
        render();
        if (activeTab === "analysis" && analysisData === null) {
          try {
            await ensureAnalysisLoaded();
          } catch (err) {
            statusBanner = { tone: "err", title: "Lỗi tải phân tích", message: err.message };
          }
          render();
        } else if (activeTab === "predict") {
          try {
            await loadPredictLive();
          } catch (err) {
            statusBanner = { tone: "err", title: "Lỗi dự báo bài hiện tại", message: err.message };
          }
          render();
        }
      });
    });

    // Bật/tắt hồ sơ hiệu chỉnh
    const chkEnabled = $("chk-eval-cal-enabled");
    if (chkEnabled) {
      chkEnabled.addEventListener("change", async () => {
        if (busyOp) return;
        const nextVal = Boolean(chkEnabled.checked);
        busyOp = true;
        render();
        try {
          const res = await api("/api/eval-opt/toggle", {
            method: "POST",
            body: JSON.stringify({ enabled: nextVal }),
          });
          statusData = res.status || statusData;
          predictData = null;
          statusBanner = {
            tone: "ok",
            title: nextVal ? "Đã BẬT hồ sơ hiệu chỉnh & dự báo rủi ro" : "Đã TẮT hồ sơ hiệu chỉnh (quay về chuẩn gốc)",
            message: "Không thay đổi config.yaml — bạn có thể bật/tắt bất cứ lúc nào.",
          };
          await loadFileList(true);
        } catch (err) {
          statusBanner = { tone: "err", title: "Không đổi được trạng thái", message: err.message };
        } finally {
          busyOp = false;
          render();
        }
      });
    }

    // Hiệu chỉnh & Backtest (0 API)
    const btnCal = $("btn-eval-calibrate");
    if (btnCal) {
      btnCal.addEventListener("click", async () => {
        if (busyOp) return;
        busyOp = true;
        statusBanner = { tone: "info", title: "Đang chạy hiệu chỉnh Empirical Bayes & kiểm định 5-fold CV..." };
        render();
        try {
          const res = await api("/api/eval-opt/calibrate", {
            method: "POST",
            body: JSON.stringify({ apply: true }),
          });
          statusData = res.status || statusData;
          predictData = null;
          const cal = res.calibration || {};
          const rAuc = cal.risk_models?.rouge?.cv_auc;
          const gAuc = cal.risk_models?.geval?.cv_auc;
          statusBanner = {
            tone: "ok",
            title: `Hiệu chỉnh & Backtest hoàn tất (${cal.sample_count || 0} bài)`,
            message: `5-fold CV AUC: ROUGE=${rAuc != null ? fmtNum(rAuc, 3) : "—"} · G-Eval=${gAuc != null ? fmtNum(gAuc, 3) : "—"}. Hồ sơ đã tự kích hoạt.`,
          };
          showToast("Đã cập nhật hồ sơ hiệu chỉnh & dự báo rủi ro.");
          await loadFileList(true);
        } catch (err) {
          statusBanner = { tone: "err", title: "Hiệu chỉnh thất bại", message: err.message };
          showToast(err.message, true);
        } finally {
          busyOp = false;
          render();
        }
      });
    }

    // Đúc kết quy tắc đối chiếu (AI)
    const btnDistill = $("btn-eval-distill");
    if (btnDistill) {
      btnDistill.addEventListener("click", async () => {
        if (busyOp) return;
        const distillUi = buildDistillUiMeta(statusData || {});
        busyOp = true;
        statusBanner = {
          tone: "info",
          title: distillUi.runningTitle,
          message: `${distillUi.runningMessage} (đối chiếu cặp Đạt vs Trượt + thống kê lỗi)`,
        };
        render();
        try {
          const res = await api("/api/eval-opt/distill", {
            method: "POST",
            body: JSON.stringify({}),
          });
          if (res.status) statusData = res.status;
          if (res.rpd_status) renderRpdStatus(res.rpd_status);
          statusBanner = {
            tone: "ok",
            title: `Đã đúc kết Quy tắc Đối chiếu bằng ${res.model_used || distillUi.doneFallbackModel} (${res.duration_s || 0}s)`,
            message: `Sử dụng ${res.contrastive_pairs_used || 0} cặp Đạt vs Trượt. Quy tắc mới cho Nhãn, Trích chọn, Biên soạn & G-Eval đã được bật tự động.`,
          };
          showToast("Đã đúc kết xong Sổ tay quy tắc đối chiếu.");
          await loadFileList(true);
        } catch (err) {
          statusBanner = { tone: "err", title: "Không thể đúc kết quy tắc", message: err.message };
          showToast(err.message, true);
        } finally {
          busyOp = false;
          render();
        }
      });
    }

    // Làm mới Phân tích
    const btnRefAnalysis = $("btn-eval-refresh-analysis");
    if (btnRefAnalysis) {
      btnRefAnalysis.addEventListener("click", async () => {
        if (busyOp) return;
        busyOp = true;
        render();
        try {
          analysisData = await api("/api/eval-opt/analysis");
        } catch (err) {
          statusBanner = { tone: "err", title: "Lỗi tải phân tích", message: err.message };
        } finally {
          busyOp = false;
          render();
        }
      });
    }

    // Làm mới Dự báo bài hiện tại
    const btnRefPred = $("btn-eval-refresh-predict");
    if (btnRefPred) {
      btnRefPred.addEventListener("click", async () => {
        if (busyOp) return;
        busyOp = true;
        render();
        try {
          await loadPredictLive();
        } catch (err) {
          statusBanner = { tone: "err", title: "Lỗi dự báo", message: err.message };
        } finally {
          busyOp = false;
          render();
        }
      });
    }

    // Mở duyệt nhanh 1 bài từ bảng Rà rủi ro
    body.querySelectorAll("button[data-eval-open-stem]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const stem = btn.dataset.evalOpenStem;
        if (!stem) return;
        closePreviewModal();
        await selectFile(stem);
      });
    });

    // Chạy nhập kho .docx + Excel
    const btnImport = $("btn-eo-import-run");
    if (btnImport) {
      btnImport.addEventListener("click", async () => {
        if (busyOp) return;
        const excelInput = $("inp-eo-excel-file");
        const hasUpload = Boolean(excelInput && excelInput.files && excelInput.files.length > 0);
        if (!importDocxDirs.trim() && !importIncludeArchive) {
          statusBanner = {
            tone: "err",
            title: "Thiếu nguồn file .docx",
            message: "Hãy nhập ít nhất 1 đường dẫn thư mục chứa file .docx hoặc tick 'Quét thêm kho archive/'.",
          };
          render();
          return;
        }
        busyOp = true;
        statusBanner = {
          tone: "info",
          title: "Đang quét .docx, trích xuất đặc trưng và nhập vào kho chấm điểm...",
          message: "Với hàng trăm file mới lần đầu có thể mất 10–30 giây.",
        };
        render();
        try {
          let data;
          if (hasUpload) {
            const fd = new FormData();
            fd.append("excel", excelInput.files[0]);
            if (importExcelPath.trim()) fd.append("excel_path", importExcelPath.trim());
            fd.append("docx_dirs", importDocxDirs.trim());
            fd.append("include_archive", importIncludeArchive ? "true" : "false");
            fd.append("report_name", importReportName.trim());
            fd.append("sync_memory", importSyncMemory ? "true" : "false");
            fd.append("auto_calibrate", importAutoCalibrate ? "true" : "false");
            if (importPassedText.trim()) fd.append("passed_text", importPassedText.trim());
            if (importFailedText.trim()) fd.append("failed_text", importFailedText.trim());
            const resp = await fetch("/api/eval-opt/import", { method: "POST", body: fd });
            data = await resp.json().catch(() => ({}));
            if (!resp.ok) throw new Error(data.error || `Lỗi HTTP ${resp.status}`);
          } else {
            data = await api("/api/eval-opt/import", {
              method: "POST",
              body: JSON.stringify({
                excel_path: importExcelPath.trim(),
                docx_dirs: importDocxDirs.trim(),
                include_archive: importIncludeArchive,
                report_name: importReportName.trim(),
                sync_memory: importSyncMemory,
                auto_calibrate: importAutoCalibrate,
                passed_text: importPassedText.trim(),
                failed_text: importFailedText.trim(),
              }),
            });
          }
          if (data.status) statusData = data.status;
          analysisData = null;
          predictData = null;
          const imp = data.import || {};
          const nTotalImp = Number(imp.imported_pass || 0) + Number(imp.imported_fail || 0) + Number(imp.imported_ungraded || 0);
          const calMsg = data.calibration_run
            ? ` · đã tự động hiệu chỉnh lại trên ${data.calibration_run.sample_count || 0} bài`
            : "";
          statusBanner = {
            tone: "ok",
            title: `Nhập kho thành công: ${nTotalImp} bài (Đạt: ${imp.imported_pass || 0} · Không đạt: ${imp.imported_fail || 0} · Chưa chấm: ${imp.imported_ungraded || 0})`,
            message: `Tái dùng cache SHA-256: ${imp.cache_hits || 0} · bỏ qua: ${imp.skipped_count || 0}${calMsg}.`,
          };
          activeTab = "overview";
          showToast("Đã nhập kho dữ liệu chấm điểm thành công.");
          await loadFileList(true);
        } catch (err) {
          statusBanner = { tone: "err", title: "Nhập kho thất bại", message: err.message };
          showToast(err.message, true);
        } finally {
          busyOp = false;
          render();
        }
      });
    }
  };

  try {
    await loadStatus();
    if (activeTab === "analysis") {
      await ensureAnalysisLoaded();
    } else if (activeTab === "predict") {
      await loadPredictLive();
    }
    render();
  } catch (err) {
    body.innerHTML = `<div class="mem-banner mem-banner-err">Không tải được dữ liệu Tối ưu Tỷ lệ Đạt: ${escapeHtml(err.message)}</div>`;
  }
}
