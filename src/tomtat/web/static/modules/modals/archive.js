// Hộp thoại Kho Batch theo ngày, Đối chiếu báo cáo chấm điểm Excel và Khôi phục bài không đạt
import { approvedFiles, isApprovedStatus, loadFileList } from "../sidebar.js";
import { store } from "../state.js";
import { $, api, escapeHtml, showToast } from "../utils.js";
import { stopLogsPolling } from "./logs.js";
import { setPreviewModalWide } from "./shell.js";

function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (!Number.isFinite(n) || n <= 0) return "0 B";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function formatPct(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
  return `${(Number(val) * 100).toFixed(1)}%`;
}

function formatNum(val, digits = 2) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
  return Number(val).toFixed(digits);
}

function localDateIso(offsetDays = 0) {
  const d = new Date();
  d.setDate(d.getDate() + Number(offsetDays || 0));
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

function shiftIsoDate(isoDate, deltaDays) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(isoDate || "").trim());
  if (!m) return localDateIso(deltaDays);
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]) + Number(deltaDays || 0));
  const y = d.getFullYear();
  const mo = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${mo}-${day}`;
}

function shiftDateInBatchId(batchId, deltaDays) {
  const s = String(batchId || "").trim();
  const m = /^(\d{4}-\d{2}-\d{2})(.*)$/.exec(s);
  if (!m) return s;
  return `${shiftIsoDate(m[1], deltaDays)}${m[2]}`;
}

function sanitizeTagPreview(rawTag) {
  const norm = String(rawTag || "")
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .replace(/đ/g, "d")
    .replace(/Đ/g, "D")
    .trim();
  return norm.replace(/[^0-9A-Za-z_-]+/g, "_").replace(/^[_-]+|[_-]+$/g, "").slice(0, 40);
}

function computeAutoBatchName(dateStr, tagStr, fileCount) {
  const d = /^\d{4}-\d{2}-\d{2}$/.test(String(dateStr || "")) ? dateStr : localDateIso(0);
  const cnt = Math.max(0, Number(fileCount || 0));
  const cleanTag = sanitizeTagPreview(tagStr);
  return cleanTag ? `${d}-${cnt}file_${cleanTag}` : `${d}-${cnt}file`;
}

function renderBreakdownTable(title, rows, firstColLabel) {
  const list = Array.isArray(rows) ? rows : [];
  if (!list.length) return "";
  const bodyRows = list
    .map((r) => {
      const rate = Number(r.pass_rate || 0);
      const cls = rate >= 0.85 ? "arch-rate-ok" : rate >= 0.65 ? "arch-rate-warn" : "arch-rate-bad";
      return `<tr>
        <td><strong>${escapeHtml(r.batch_id || r.key || "")}</strong></td>
        <td style="text-align:right">${Number(r.total || 0)}</td>
        <td style="text-align:right">${Number(r.passed || 0)}</td>
        <td style="text-align:right">${Number(r.failed || 0)}</td>
        <td style="text-align:right"><span class="arch-rate-pill ${cls}">${formatPct(rate)}</span></td>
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

export async function openArchiveModal(initialTab = "batches") {
  stopLogsPolling();
  setPreviewModalWide(true);
  if ($("preview-modal-title")) {
    $("preview-modal-title").textContent = "📦 Kho Batch theo ngày & Đối chiếu chấm điểm";
  }
  const body = $("preview-modal-body");
  if (!body) return;
  body.innerHTML = `<div class="muted" style="padding:16px">Đang tải thông tin kho lưu trữ batch...</div>`;
  $("preview-modal").classList.remove("hidden");

  let activeTab = initialTab || "batches";
  let batchesData = null;
  let selectedBatchDetail = null;
  let analyzeReport = null;
  let lookupResult = null;
  let lookupQuery = "";
  let busyOp = false;
  let statusBanner = null;
  let restoreMode = "clean";
  let restoreOverwrite = false;

  // Giữ trạng thái form lưu batch qua các lần render
  let saveDate = localDateIso(0);
  let saveTag = "";
  let saveNote = "";
  let saveCustomName = "";
  let saveCustomDirty = false;
  let saveIncludeDrafts = false;
  let saveClearAfter = false;

  // Trạng thái đổi tên batch đã lưu
  let editingBatchId = null;
  let renameValue = "";
  let renameNote = "";

  // Giữ lựa chọn file trong chi tiết batch hoặc danh sách trượt
  let selectedDetailStems = new Set();
  let selectedFailedStems = new Set();

  const loadBatches = async () => {
    batchesData = await api("/api/archive/batches");
  };

  const renderBatchesTab = () => {
    const files = Array.isArray(store.FILES) ? store.FILES : [];
    const approvedCnt = approvedFiles().length;
    const draftCnt = files.filter((r) => r && r.status === "da_co_nhap" && r.suspicious_decision !== "invalid").length;
    const pendingCnt = files.filter((r) => r && !isApprovedStatus(r.status) && r.status !== "da_co_nhap").length;

    const batches = (batchesData && Array.isArray(batchesData.batches)) ? batchesData.batches : [];
    const batchRowsHtml = batches.length
      ? batches
        .map((b) => {
          const isSelected = selectedBatchDetail && selectedBatchDetail.batch_id === b.batch_id;
          const isEditing = editingBatchId === b.batch_id;
          const compStr = b.avg_compress != null ? formatPct(b.avg_compress) : "—";
          const modelStr = b.model_primary || Object.keys(b.models || {})[0] || "—";
          const mainRow = `<tr class="${isSelected ? "arch-row-selected" : ""}">
            <td>
              <strong>${escapeHtml(b.batch_id)}</strong>
              ${b.note ? `<div class="muted" style="font-size:11.5px">${escapeHtml(b.note)}</div>` : ""}
            </td>
            <td style="text-align:center">
              <strong>${Number(b.file_count || 0)}</strong>
              <div class="muted" style="font-size:11px">Duyệt: ${Number(b.approved_count || 0)} · Nháp: ${Number(b.draft_count || 0)}</div>
            </td>
            <td style="text-align:center">${compStr}</td>
            <td>
              <span class="arch-code-pill">${escapeHtml(modelStr)}</span>
              ${b.git_commit ? `<div class="muted" style="font-size:11px">commit: ${escapeHtml(b.git_commit)}</div>` : ""}
            </td>
            <td style="text-align:right">${formatBytes(b.size_bytes)}</td>
            <td style="text-align:center;white-space:nowrap">
              <button type="button" class="btn btn-sm" data-arch-view="${escapeHtml(b.batch_id)}" ${busyOp ? "disabled" : ""}>👁 Chi tiết</button>
              <button type="button" class="btn btn-sm" data-arch-rename-open="${escapeHtml(b.batch_id)}" ${busyOp ? "disabled" : ""}
                title="Đổi tên thư mục batch hoặc sửa ngày lưu (vd sửa 11/12 thành 10/12)">✏️ Đổi tên</button>
              <button type="button" class="btn btn-sm btn-danger-outline" data-arch-del="${escapeHtml(b.batch_id)}" ${busyOp ? "disabled" : ""}
                title="Xóa vĩnh viễn batch này khỏi thư mục archive/">🗑 Xóa</button>
            </td>
          </tr>`;
          if (!isEditing) return mainRow;
          const hasDatePrefix = /^\d{4}-\d{2}-\d{2}/.test(renameValue);
          return `${mainRow}<tr class="arch-rename-row">
            <td colspan="6">
              <div class="arch-rename-box">
                <div class="arch-rename-fields">
                  <div style="flex:2;min-width:220px">
                    <label class="mem-label" for="inp-arch-rename-id">Tên thư mục batch mới</label>
                    <div style="display:flex;gap:6px;align-items:center">
                      <input type="text" id="inp-arch-rename-id" class="arch-input" value="${escapeHtml(renameValue)}" placeholder="vd: 2026-12-10-120file_dot18">
                      <button type="button" class="btn btn-sm" id="btn-arch-rename-prev-day" ${busyOp || !hasDatePrefix ? "disabled" : ""}
                        title="Lùi ngày trong tên batch đi 1 ngày (vd 11/12 → 10/12)">−1 ngày</button>
                      <button type="button" class="btn btn-sm" id="btn-arch-rename-next-day" ${busyOp || !hasDatePrefix ? "disabled" : ""}
                        title="Tăng ngày trong tên batch thêm 1 ngày">+1 ngày</button>
                    </div>
                  </div>
                  <div style="flex:2;min-width:200px">
                    <label class="mem-label" for="inp-arch-rename-note">Ghi chú batch (tùy chọn)</label>
                    <input type="text" id="inp-arch-rename-note" class="arch-input" value="${escapeHtml(renameNote)}" placeholder="Ghi chú mới...">
                  </div>
                  <div style="display:flex;gap:6px;align-items:flex-end">
                    <button type="button" class="btn btn-primary btn-sm" id="btn-arch-rename-save" ${busyOp ? "disabled" : ""}>💾 Lưu tên</button>
                    <button type="button" class="btn btn-sm" id="btn-arch-rename-cancel" ${busyOp ? "disabled" : ""}>Hủy</button>
                  </div>
                </div>
              </div>
            </td>
          </tr>`;
        })
        .join("")
      : `<tr><td colspan="6" class="muted" style="text-align:center;padding:14px">Chưa có batch nào trong kho <code>archive/</code>. Bấm <strong>Chốt &amp; Lưu kho batch</strong> ở trên để lưu đợt đầu tiên.</td></tr>`;

    let detailHtml = "";
    if (selectedBatchDetail) {
      const dFiles = Array.isArray(selectedBatchDetail.files) ? selectedBatchDetail.files : [];
      const cfgSnap = selectedBatchDetail.config_snapshot || {};
      const detailRows = dFiles
        .map((f) => {
          const checked = selectedDetailStems.has(f.stem) ? "checked" : "";
          return `<tr>
            <td style="text-align:center"><input type="checkbox" class="arch-detail-chk" data-stem="${escapeHtml(f.stem)}" ${checked}></td>
            <td><strong>${escapeHtml(f.stem)}.docx</strong></td>
            <td>${escapeHtml(f.style || "—")}</td>
            <td style="text-align:right">${f.total_words ?? "—"}</td>
            <td style="text-align:right">${f.extract_words ?? "—"} (${formatPct(f.compress)})</td>
            <td style="text-align:right">${f.abstract_words ?? "—"} (${formatPct(f.ratio_bt)})</td>
            <td>${escapeHtml(f.model_used || "—")}</td>
            <td style="text-align:center">
              <button type="button" class="btn btn-sm" data-arch-restore-one="${escapeHtml(f.stem)}" data-arch-batch="${escapeHtml(selectedBatchDetail.batch_id)}" ${busyOp ? "disabled" : ""}>♻️ Khôi phục</button>
            </td>
          </tr>`;
        })
        .join("");

      detailHtml = `
        <section class="mem-section arch-detail-panel">
          <div class="arch-section-head">
            <div>
              <strong>📂 Chi tiết batch <code>${escapeHtml(selectedBatchDetail.batch_id)}</code></strong>
              <span class="muted" style="margin-left:8px;font-size:12px">
                ${dFiles.length} bài · ${formatBytes(selectedBatchDetail.size_bytes)}
                ${selectedBatchDetail.git_commit ? ` · commit ${escapeHtml(selectedBatchDetail.git_commit)}` : ""}
                ${cfgSnap.model_primary ? ` · model chính: ${escapeHtml(cfgSnap.model_primary)}` : ""}
              </span>
            </div>
            <button type="button" class="btn btn-sm" id="btn-arch-close-detail">✕ Đóng chi tiết</button>
          </div>

          <div class="arch-restore-bar">
            <label class="chk-inline">
              <input type="radio" name="arch-detail-mode" value="clean" ${restoreMode === "clean" ? "checked" : ""}>
              <span>Khôi phục file gốc sạch (<code>clean</code> — chạy AI lại từ đầu)</span>
            </label>
            <label class="chk-inline">
              <input type="radio" name="arch-detail-mode" value="with_draft" ${restoreMode === "with_draft" ? "checked" : ""}>
              <span>Kèm nháp cũ (<code>with_draft</code> — mở sửa ngay)</span>
            </label>
            <label class="chk-inline">
              <input type="checkbox" id="chk-arch-detail-overwrite" ${restoreOverwrite ? "checked" : ""}>
              <span>Ghi đè nếu đang có trong <code>input/</code></span>
            </label>
            <button type="button" class="btn btn-primary btn-sm" id="btn-arch-restore-selected" ${busyOp || !selectedDetailStems.size ? "disabled" : ""}>
              ♻️ Khôi phục đã chọn (${selectedDetailStems.size})
            </button>
          </div>

          <div class="rpd-table-wrap" style="max-height:320px;overflow-y:auto">
            <table class="mem-table">
              <thead>
                <tr>
                  <th style="width:32px;text-align:center"><input type="checkbox" id="chk-arch-detail-all" ${dFiles.length && selectedDetailStems.size === dFiles.length ? "checked" : ""}></th>
                  <th>File</th>
                  <th>Phong cách</th>
                  <th style="text-align:right">Gốc</th>
                  <th style="text-align:right">Trích (Compress)</th>
                  <th style="text-align:right">Biên soạn (B/T)</th>
                  <th>Model</th>
                  <th style="text-align:center">Thao tác</th>
                </tr>
              </thead>
              <tbody>${detailRows}</tbody>
            </table>
          </div>
        </section>
      `;
    }

    const expectedCount = saveIncludeDrafts ? (approvedCnt + draftCnt) : approvedCnt;
    const autoPreviewName = computeAutoBatchName(saveDate, saveTag, expectedCount);
    const displayedName = saveCustomDirty ? saveCustomName : autoPreviewName;

    return `
      <section class="mem-section">
        <div class="arch-section-head">
          <strong>📦 Chốt &amp; Lưu kho batch hiện tại</strong>
          <span class="muted" style="font-size:12px">
            Workspace hiện tại: <strong>${approvedCnt}</strong> đã duyệt/xuất · <strong>${draftCnt}</strong> đã có nháp · ${pendingCnt} chưa xong
          </span>
        </div>
        <div class="arch-form-grid-3">
          <div>
            <div class="arch-label-row">
              <label class="mem-label" for="inp-arch-date" style="margin:0">Ngày batch</label>
              <span class="arch-quick-date-btns">
                <button type="button" class="btn-link-archive" id="btn-arch-date-yesterday" title="Đặt nhanh về ngày hôm qua (tiện khi chốt bài qua 0h sáng)">Hôm qua</button>
                <span class="muted">·</span>
                <button type="button" class="btn-link-archive" id="btn-arch-date-today" title="Đặt lại về ngày hôm nay">Hôm nay</button>
              </span>
            </div>
            <input type="date" id="inp-arch-date" class="arch-input" value="${escapeHtml(saveDate)}">
          </div>
          <div>
            <label class="mem-label" for="inp-arch-tag">Nhãn đợt (tùy chọn)</label>
            <input type="text" id="inp-arch-tag" class="arch-input" value="${escapeHtml(saveTag)}" placeholder="vd: dot18">
          </div>
          <div>
            <label class="mem-label" for="inp-arch-note">Ghi chú batch (tùy chọn)</label>
            <input type="text" id="inp-arch-note" class="arch-input" value="${escapeHtml(saveNote)}" placeholder="vd: Đợt 18 — 120 bài">
          </div>
        </div>
        <div style="margin-top:8px">
          <div class="arch-label-row">
            <label class="mem-label" for="inp-arch-custom-name" style="margin:0">
              Tên thư mục lưu kho (có thể sửa tự do trước khi lưu)
            </label>
            <button type="button" class="btn-link-archive ${saveCustomDirty ? "" : "hidden"}" id="btn-arch-reset-name"
              title="Quay lại tên tự động theo Ngày batch + số file + Nhãn">↺ Đặt lại tên tự động</button>
          </div>
          <input type="text" id="inp-arch-custom-name" class="arch-input arch-mono-input" value="${escapeHtml(displayedName)}"
            placeholder="vd: 2026-12-10-120file_dot18">
        </div>
        <div class="arch-check-row">
          <label class="chk-inline">
            <input type="checkbox" id="chk-arch-include-drafts" ${saveIncludeDrafts ? "checked" : ""}>
            <span>Lưu kèm các bài <strong>Đã có nháp</strong> (${draftCnt} bài) — mặc định chỉ lưu bài Đã duyệt/xuất</span>
          </label>
          <label class="chk-inline">
            <input type="checkbox" id="chk-arch-clear-after" ${saveClearAfter ? "checked" : ""}>
            <span>Dọn sạch <strong>CHỈ các file đã lưu thành công</strong> khỏi <code>input/</code>, <code>output/</code>, <code>work/</code> sau khi lưu</span>
          </label>
        </div>
        <div style="display:flex;align-items:center;gap:10px;margin-top:8px;flex-wrap:wrap">
          <button type="button" id="btn-arch-save-now" class="btn btn-primary" ${busyOp ? "disabled" : ""}>
            ${busyOp ? "⏳ Đang lưu kho..." : "📦 Chốt & Lưu kho batch"}
          </button>
          <span class="muted" style="font-size:12px">
            Lưu <code>input/</code> + <code>output/</code> + <code>units.json</code> + <code>state.json</code> + snapshot cấu hình (bỏ <code>logs/</code> &amp; <code>drafts/</code> để nhẹ đĩa; bài chưa xử lý &amp; hủy bài tự động bỏ qua).
          </span>
        </div>
      </section>

      <section class="mem-section">
        <div class="mem-kpi-grid" style="margin-bottom:10px">
          <div class="mem-kpi"><span>Số batch đã lưu</span><strong>${Number(batchesData?.total_batches || 0)}</strong></div>
          <div class="mem-kpi"><span>Tổng bài duy nhất</span><strong>${Number(batchesData?.total_unique_stems || 0)}</strong></div>
          <div class="mem-kpi"><span>Tổng dung lượng kho</span><strong>${formatBytes(batchesData?.total_size_bytes || 0)}</strong></div>
          <div class="mem-kpi"><span>Thư mục lưu kho</span><strong style="font-size:12px;word-break:break-all">${escapeHtml(batchesData?.archive_dir || "archive")}</strong></div>
        </div>
        <div class="rpd-table-wrap">
          <table class="mem-table">
            <thead>
              <tr>
                <th>Mã batch / Ghi chú</th>
                <th style="text-align:center">Số bài</th>
                <th style="text-align:center">Compress TB</th>
                <th>Model / Commit</th>
                <th style="text-align:right">Dung lượng</th>
                <th style="text-align:center">Thao tác</th>
              </tr>
            </thead>
            <tbody>${batchRowsHtml}</tbody>
          </table>
        </div>
      </section>
      ${detailHtml}
    `;
  };

  const renderAnalyzeTab = () => {
    const batches = (batchesData && Array.isArray(batchesData.batches)) ? batchesData.batches : [];
    const batchOptionsHtml = batches.length
      ? `<div class="arch-batch-pills">
           <span class="muted" style="font-size:12px">Lọc theo batch (bỏ trống = đối chiếu toàn bộ kho):</span>
           ${batches
        .map(
          (b) => `<label class="arch-batch-pill">
                 <input type="checkbox" class="chk-analyze-batch" value="${escapeHtml(b.batch_id)}">
                 <span>${escapeHtml(b.batch_id)} (${Number(b.file_count || 0)})</span>
               </label>`
        )
        .join("")}
         </div>`
      : `<div class="muted" style="font-size:12px">Kho <code>archive/</code> chưa có batch nào — bạn vẫn có thể đối chiếu nếu dán danh sách <code>failed_files</code>.</div>`;

    let reportHtml = "";
    if (analyzeReport) {
      const ov = analyzeReport.overview || {};
      const byMetricEntries = Object.entries(analyzeReport.by_metric || {});
      const metricPillsHtml = byMetricEntries.length
        ? byMetricEntries
          .map(
            ([k, v]) =>
              `<span class="arch-metric-pill"><code>${escapeHtml(k)}</code>: <strong>${Number(v)}</strong></span>`
          )
          .join("")
        : `<span class="muted">Không có tiêu chí trượt nào.</span>`;

      const failedList = Array.isArray(analyzeReport.failed_details) ? analyzeReport.failed_details : [];
      const restorableFailed = failedList.filter((f) => f.can_restore);
      const failedRowsHtml = failedList.length
        ? failedList
          .map((f) => {
            const checked = selectedFailedStems.has(f.stem) ? "checked" : "";
            const metricsStr = (f.failed_metrics || []).join(", ");
            return `<tr>
              <td style="text-align:center">
                <input type="checkbox" class="arch-failed-chk" data-stem="${escapeHtml(f.stem)}" ${f.can_restore ? checked : "disabled"}>
              </td>
              <td>
                <strong>${escapeHtml(f.stem)}</strong>
                <div class="muted" style="font-size:11px">${escapeHtml(f.batch_id || "chưa có trong kho")}</div>
              </td>
              <td>${escapeHtml(f.style || "—")}</td>
              <td style="text-align:right">${formatPct(f.compress)}</td>
              <td style="text-align:right">${formatNum(f.rouge, 3)}</td>
              <td style="text-align:right">${formatNum(f.geval, 2)}</td>
              <td style="text-align:right">${formatNum(f.bartscore, 2)}</td>
              <td><span class="arch-fail-tag">${escapeHtml(metricsStr || "—")}</span></td>
              <td class="mem-snip-cell">${escapeHtml(f.summary_note || "")}</td>
              <td style="text-align:center">
                ${f.can_restore
                ? `<button type="button" class="btn btn-sm" data-arch-restore-failed-one="${escapeHtml(f.stem)}" ${busyOp ? "disabled" : ""}>♻️</button>`
                : `<span class="muted" style="font-size:11px">Chưa lưu kho</span>`}
              </td>
            </tr>`;
          })
          .join("")
        : `<tr><td colspan="10" class="muted" style="text-align:center;padding:12px">🎉 Không có bài nào không đạt trong tập khớp!</td></tr>`;

      const savedNote = analyzeReport.saved_report_md
        ? `<div class="mem-model-note" style="margin-bottom:10px">
             📝 Đã lưu báo cáo phân tích tự động tại: <code>${escapeHtml(analyzeReport.saved_report_md)}</code>
           </div>`
        : "";

      reportHtml = `
        <section class="mem-section">
          <div class="arch-section-head">
            <strong>📊 Kết quả đối chiếu — ${escapeHtml(analyzeReport.excel_file || "")}</strong>
            <div style="display:flex;gap:8px;flex-wrap:wrap">
              <button type="button" class="btn btn-sm" id="btn-arch-sync-mem" ${busyOp ? "disabled" : ""}
                title="Đánh dấu eval_failed=True cho bài không đạt và gỡ cờ cho bài đạt trong work/learned_memory.json">
                🧠 Đồng bộ eval_failed vào Bộ nhớ học
              </button>
            </div>
          </div>
          ${savedNote}
          <div class="mem-kpi-grid" style="margin-bottom:10px">
            <div class="mem-kpi"><span>Tổng bài khớp</span><strong>${Number(ov.matched_total || 0)}</strong></div>
            <div class="mem-kpi"><span>Đạt chuẩn</span><strong style="color:#15803d">${Number(ov.passed_count || 0)} (${formatPct(ov.pass_rate)})</strong></div>
            <div class="mem-kpi"><span>Không đạt</span><strong style="color:#b91c1c">${Number(ov.failed_count || 0)}</strong></div>
            <div class="mem-kpi"><span>Có sẵn trong kho</span><strong>${Number(ov.archived_failed_count || 0)} / ${Number(ov.failed_count || 0)}</strong></div>
          </div>

          <div class="arch-metric-row">
            <strong style="font-size:12.5px">Tiêu chí gây trượt:</strong>
            ${metricPillsHtml}
          </div>

          <div class="arch-breakdown-grid">
            ${renderBreakdownTable("Theo batch ngày", analyzeReport.by_batch, "Batch")}
            ${renderBreakdownTable("Theo phong cách chức năng", analyzeReport.by_style, "Phong cách")}
            ${renderBreakdownTable("Theo tỷ lệ nén (Compress)", analyzeReport.by_compress, "Mức nén")}
            ${renderBreakdownTable("Theo độ dài trích chọn", analyzeReport.by_extract_words, "Số từ trích")}
            ${renderBreakdownTable("Theo Model AI", analyzeReport.by_model, "Model")}
            ${renderBreakdownTable("Theo mật độ cụm phê phán ngoài bản gốc", analyzeReport.by_critical_framing, "Mật độ phê phán")}
          </div>

          <div class="arch-restore-bar" style="margin-top:12px">
            <label class="chk-inline">
              <input type="radio" name="arch-fail-mode" value="clean" ${restoreMode === "clean" ? "checked" : ""}>
              <span>Khôi phục file gốc sạch (<code>clean</code> — chạy AI lại từ đầu, khuyên dùng)</span>
            </label>
            <label class="chk-inline">
              <input type="radio" name="arch-fail-mode" value="with_draft" ${restoreMode === "with_draft" ? "checked" : ""}>
              <span>Kèm nháp cũ (<code>with_draft</code> — mở chỉnh sửa ngay)</span>
            </label>
            <label class="chk-inline">
              <input type="checkbox" id="chk-arch-fail-overwrite" ${restoreOverwrite ? "checked" : ""}>
              <span>Ghi đè nếu đang có trong <code>input/</code></span>
            </label>
            <button type="button" class="btn btn-primary btn-sm" id="btn-arch-restore-failed" ${busyOp || !selectedFailedStems.size ? "disabled" : ""}>
              ♻️ Khôi phục bài không đạt đã chọn (${selectedFailedStems.size}/${restorableFailed.length})
            </button>
          </div>

          <div class="rpd-table-wrap" style="max-height:360px;overflow-y:auto;margin-top:8px">
            <table class="mem-table">
              <thead>
                <tr>
                  <th style="width:30px;text-align:center"><input type="checkbox" id="chk-arch-failed-all" ${restorableFailed.length && selectedFailedStems.size === restorableFailed.length ? "checked" : ""}></th>
                  <th>File / Batch</th>
                  <th>Phong cách</th>
                  <th style="text-align:right">Comp</th>
                  <th style="text-align:right">ROUGE</th>
                  <th style="text-align:right">G-Eval</th>
                  <th style="text-align:right">BART</th>
                  <th>Trượt</th>
                  <th>Chẩn đoán</th>
                  <th style="text-align:center">Khôi phục</th>
                </tr>
              </thead>
              <tbody>${failedRowsHtml}</tbody>
            </table>
          </div>
        </section>
      `;
    }

    return `
      <section class="mem-section">
        <div class="arch-section-head">
          <strong>📊 Tải báo cáo chấm điểm Excel để đối chiếu với kho Batch</strong>
        </div>
        <div class="arch-form-grid">
          <div>
            <label class="mem-label" for="inp-eval-excel">1. File Excel báo cáo chấm điểm (.xlsx — có sheet ĐƠN / LỖI) *</label>
            <input type="file" id="inp-eval-excel" accept=".xlsx,.xlsm" class="arch-input">
          </div>
          <div>
            <label class="mem-label" for="inp-eval-failed-file">2. File danh sách bài không đạt của bạn (.txt — tùy chọn)</label>
            <input type="file" id="inp-eval-failed-file" accept=".txt,.csv" class="arch-input">
          </div>
        </div>
        <div style="margin-top:8px">
          <label class="mem-label" for="txt-eval-failed-paste">Hoặc dán nhanh danh sách stem không đạt (mỗi dòng 1 mã, tùy chọn — nếu bỏ trống sẽ tự khớp tất cả bài của bạn có trong kho <code>archive/</code>)</label>
          <textarea id="txt-eval-failed-paste" rows="2" class="arch-textarea" placeholder="vd: S104910&#10;S104915"></textarea>
        </div>
        <div style="margin-top:8px">${batchOptionsHtml}</div>
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:10px;flex-wrap:wrap">
          <label class="chk-inline">
            <input type="checkbox" id="chk-eval-sync-mem" checked>
            <span>Tự động gắn cờ <code>eval_failed</code> vào Bộ nhớ tự học ngay khi đối chiếu</span>
          </label>
          <button type="button" id="btn-eval-run-analyze" class="btn btn-primary" ${busyOp ? "disabled" : ""}>
            ${busyOp ? "⏳ Đang đối chiếu..." : "🔍 Đối chiếu & Phân tích"}
          </button>
        </div>
      </section>
      ${reportHtml}
    `;
  };

  const renderLookupTab = () => {
    const matches = (lookupResult && Array.isArray(lookupResult.matches)) ? lookupResult.matches : [];
    const rowsHtml = matches.length
      ? matches
        .map((m) => {
          const histHtml = (m.history || [])
            .map((h) => {
              const compStr = h.compress != null ? ` · comp ${formatPct(h.compress)}` : "";
              return `<div class="arch-hist-row">
                <span><strong>${escapeHtml(h.batch_id)}</strong> · ${escapeHtml(h.style || "—")}${compStr} · ${escapeHtml(h.model_used || "—")}</span>
                <span style="display:inline-flex;gap:4px">
                  <button type="button" class="btn btn-sm" data-arch-lookup-restore="${escapeHtml(m.stem)}" data-arch-batch="${escapeHtml(h.batch_id)}" data-arch-mode="clean" ${busyOp ? "disabled" : ""}>♻️ Sạch</button>
                  <button type="button" class="btn btn-sm" data-arch-lookup-restore="${escapeHtml(m.stem)}" data-arch-batch="${escapeHtml(h.batch_id)}" data-arch-mode="with_draft" ${busyOp ? "disabled" : ""}>📝 Kèm nháp</button>
                </span>
              </div>`;
            })
            .join("");
          return `<tr>
            <td><strong>${escapeHtml(m.stem)}.docx</strong><div class="muted" style="font-size:11px">${Number(m.versions_count || 0)} bản lưu</div></td>
            <td>${histHtml}</td>
          </tr>`;
        })
        .join("")
      : `<tr><td colspan="2" class="muted" style="text-align:center;padding:14px">${lookupQuery ? `Không tìm thấy bài nào khớp "${escapeHtml(lookupQuery)}".` : "Nhập mã bài (vd: S104910) rồi bấm Tìm kiếm để xem mọi phiên bản đã lưu qua các ngày."}</td></tr>`;

    return `
      <section class="mem-section">
        <div class="arch-section-head">
          <strong>🔎 Tra cứu nhanh lịch sử bài đã lưu theo tên file (<code>stem</code>)</strong>
        </div>
        <div style="display:flex;gap:8px;margin-bottom:10px">
          <input type="text" id="inp-arch-lookup" class="arch-input" value="${escapeHtml(lookupQuery)}" placeholder="Nhập tên file hoặc 1 phần mã bài (vd: S104910)..." style="flex:1">
          <button type="button" id="btn-arch-lookup" class="btn btn-primary" ${busyOp ? "disabled" : ""}>🔎 Tìm kiếm</button>
        </div>
        <div class="rpd-table-wrap" style="max-height:420px;overflow-y:auto">
          <table class="mem-table">
            <thead>
              <tr>
                <th style="width:180px">Tên file</th>
                <th>Các phiên bản theo ngày (mới nhất ở trên)</th>
              </tr>
            </thead>
            <tbody>${rowsHtml}</tbody>
          </table>
        </div>
      </section>
    `;
  };

  const doRestore = async (stems, { batchId = null, mode = restoreMode, overwrite = restoreOverwrite, evalNotes = null } = {}) => {
    if (!stems.length || busyOp) return;
    busyOp = true;
    statusBanner = { tone: "info", title: `Đang khôi phục ${stems.length} bài (${mode === "clean" ? "file gốc sạch" : "kèm nháp cũ"})...` };
    render();
    try {
      const res = await api("/api/archive/restore", {
        method: "POST",
        body: JSON.stringify({
          stems,
          batch_id: batchId,
          mode,
          overwrite,
          eval_notes: evalNotes || undefined,
        }),
      });
      const skipPart = res.skipped_existing_count
        ? ` · bỏ qua ${res.skipped_existing_count} bài đang có sẵn trong input/ (bật "Ghi đè" nếu muốn thay)`
        : "";
      const missPart = res.missing_in_archive_count
        ? ` · ${res.missing_in_archive_count} bài chưa có trong kho`
        : "";
      statusBanner = {
        tone: res.restored_count > 0 ? "ok" : "info",
        title: `Đã khôi phục ${res.restored_count} bài về input/ (${mode === "clean" ? "sạch" : "kèm nháp cũ"})`,
        message: `${skipPart}${missPart}`.replace(/^ · /, ""),
      };
      showToast(`Đã khôi phục ${res.restored_count} bài về input/.`);
      await loadFileList(true);
    } catch (err) {
      statusBanner = { tone: "err", title: "Khôi phục thất bại", message: err.message };
      showToast(err.message, true);
    } finally {
      busyOp = false;
      render();
    }
  };

  const render = () => {
    const bannerHtml = statusBanner
      ? `<div class="mem-banner mem-banner-${escapeHtml(statusBanner.tone || "info")}">
           <strong>${escapeHtml(statusBanner.title || "")}</strong>
           ${statusBanner.message ? ` — ${escapeHtml(statusBanner.message)}` : ""}
         </div>`
      : "";

    const tabContent =
      activeTab === "analyze"
        ? renderAnalyzeTab()
        : activeTab === "lookup"
          ? renderLookupTab()
          : renderBatchesTab();

    body.innerHTML = `
      <div class="mem-modal-wrap">
        <div class="arch-tabs">
          <button type="button" class="arch-tab-btn ${activeTab === "batches" ? "active" : ""}" data-arch-tab="batches">📦 Lưu &amp; Quản lý Kho Batch (${Number(batchesData?.total_batches || 0)})</button>
          <button type="button" class="arch-tab-btn ${activeTab === "analyze" ? "active" : ""}" data-arch-tab="analyze">📊 Đối chiếu báo cáo chấm điểm (Excel)</button>
          <button type="button" class="arch-tab-btn ${activeTab === "lookup" ? "active" : ""}" data-arch-tab="lookup">🔎 Tra cứu theo tên file</button>
        </div>
        ${bannerHtml}
        ${tabContent}
      </div>
    `;

    // Bind tabs
    body.querySelectorAll("[data-arch-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        activeTab = btn.dataset.archTab;
        if (activeTab === "lookup" && lookupResult === null) {
          api(`/api/archive/lookup?q=${encodeURIComponent(lookupQuery)}`)
            .then((r) => {
              lookupResult = r;
              render();
            })
            .catch(() => render());
        } else {
          render();
        }
      });
    });

    // Bind Tab 1: Save & Batches
    const inpDate = $("inp-arch-date");
    const inpTag = $("inp-arch-tag");
    const inpNote = $("inp-arch-note");
    const inpCustomName = $("inp-arch-custom-name");
    const btnResetName = $("btn-arch-reset-name");
    const chkDrafts = $("chk-arch-include-drafts");
    const chkClear = $("chk-arch-clear-after");

    const syncAutoNameField = () => {
      if (saveCustomDirty || !inpCustomName) return;
      const curFiles = Array.isArray(store.FILES) ? store.FILES : [];
      const curApp = approvedFiles().length;
      const curDraft = curFiles.filter((r) => r && r.status === "da_co_nhap" && r.suspicious_decision !== "invalid").length;
      const cnt = saveIncludeDrafts ? (curApp + curDraft) : curApp;
      inpCustomName.value = computeAutoBatchName(saveDate, saveTag, cnt);
    };

    if (inpDate) {
      inpDate.addEventListener("change", (e) => {
        saveDate = e.target.value || localDateIso(0);
        syncAutoNameField();
      });
    }
    const btnDateYesterday = $("btn-arch-date-yesterday");
    if (btnDateYesterday) {
      btnDateYesterday.addEventListener("click", () => {
        saveDate = localDateIso(-1);
        if (inpDate) inpDate.value = saveDate;
        if (saveCustomDirty && /^\d{4}-\d{2}-\d{2}/.test(saveCustomName)) {
          saveCustomName = `${saveDate}${saveCustomName.slice(10)}`;
          if (inpCustomName) inpCustomName.value = saveCustomName;
        } else {
          syncAutoNameField();
        }
      });
    }
    const btnDateToday = $("btn-arch-date-today");
    if (btnDateToday) {
      btnDateToday.addEventListener("click", () => {
        saveDate = localDateIso(0);
        if (inpDate) inpDate.value = saveDate;
        if (saveCustomDirty && /^\d{4}-\d{2}-\d{2}/.test(saveCustomName)) {
          saveCustomName = `${saveDate}${saveCustomName.slice(10)}`;
          if (inpCustomName) inpCustomName.value = saveCustomName;
        } else {
          syncAutoNameField();
        }
      });
    }
    if (inpTag) {
      inpTag.addEventListener("input", (e) => {
        saveTag = e.target.value;
        syncAutoNameField();
      });
    }
    if (inpNote) inpNote.addEventListener("input", (e) => { saveNote = e.target.value; });
    if (inpCustomName) {
      inpCustomName.addEventListener("input", (e) => {
        saveCustomName = e.target.value;
        saveCustomDirty = true;
        if (btnResetName) btnResetName.classList.remove("hidden");
      });
    }
    if (btnResetName) {
      btnResetName.addEventListener("click", () => {
        saveCustomDirty = false;
        saveCustomName = "";
        btnResetName.classList.add("hidden");
        syncAutoNameField();
      });
    }
    if (chkDrafts) {
      chkDrafts.addEventListener("change", (e) => {
        saveIncludeDrafts = e.target.checked;
        syncAutoNameField();
      });
    }
    if (chkClear) chkClear.addEventListener("change", (e) => { saveClearAfter = e.target.checked; });

    const btnSaveNow = $("btn-arch-save-now");
    if (btnSaveNow) {
      btnSaveNow.addEventListener("click", async () => {
        if (busyOp) return;
        if (saveClearAfter) {
          const okConfirm = window.confirm(
            "Bạn đang bật tùy chọn DỌN WORKSPACE sau khi lưu kho.\n" +
            "Chỉ những file được lưu thành công vào archive/ mới bị xóa khỏi input/, output/, work/; các file chưa xử lý hoặc không nằm trong diện lưu vẫn giữ nguyên.\n\nTiếp tục?"
          );
          if (!okConfirm) return;
        }
        busyOp = true;
        statusBanner = { tone: "info", title: "Đang chốt & lưu kho batch..." };
        render();
        try {
          const res = await api("/api/archive/save", {
            method: "POST",
            body: JSON.stringify({
              mode: saveIncludeDrafts ? "all" : "approved",
              include_drafts: saveIncludeDrafts,
              date: saveDate || undefined,
              tag: saveTag.trim(),
              custom_name: saveCustomDirty ? saveCustomName.trim() : "",
              note: saveNote.trim(),
              clear_after: saveClearAfter,
            }),
          });
          await loadBatches();
          if (res.cleared_count > 0) {
            await loadFileList(true);
          }
          if (res.archived_count > 0) {
            const clearNote = res.cleared_count > 0 ? ` · đã dọn ${res.cleared_count} file khỏi workspace` : "";
            statusBanner = {
              tone: "ok",
              title: `Đã lưu ${res.archived_count} file vào archive/${res.batch_id}`,
              message: `Tổng trong batch: ${res.total_in_batch || res.archived_count} bài (${formatBytes(res.size_bytes)})${clearNote}.`,
            };
            showToast(`Đã lưu ${res.archived_count} bài vào kho archive/${res.batch_id}.`);
            saveClearAfter = false;
            saveCustomDirty = false;
            saveCustomName = "";
          } else {
            statusBanner = {
              tone: "info",
              title: "Không có file nào đủ điều kiện lưu kho",
              message: `Đã bỏ qua ${res.skipped_count || 0} bài (hãy duyệt bài hoặc tick "Lưu kèm các bài Đã có nháp").`,
            };
          }
        } catch (err) {
          statusBanner = { tone: "err", title: "Lưu kho batch thất bại", message: err.message };
          showToast(err.message, true);
        } finally {
          busyOp = false;
          render();
        }
      });
    }

    // Bind inline rename batch
    body.querySelectorAll("[data-arch-rename-open]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const bid = btn.dataset.archRenameOpen;
        if (!bid || busyOp) return;
        if (editingBatchId === bid) {
          editingBatchId = null;
          render();
          return;
        }
        const bObj = (batchesData?.batches || []).find((x) => x.batch_id === bid);
        editingBatchId = bid;
        renameValue = bid;
        renameNote = bObj ? String(bObj.note || "") : "";
        render();
        const inp = $("inp-arch-rename-id");
        if (inp) {
          inp.focus();
          inp.select();
        }
      });
    });

    const submitRename = async () => {
      if (!editingBatchId || busyOp) return;
      const newName = String(renameValue || "").trim();
      if (!newName) {
        showToast("Vui lòng nhập tên batch mới.", true);
        return;
      }
      const oldBid = editingBatchId;
      busyOp = true;
      statusBanner = { tone: "info", title: `Đang đổi tên batch ${oldBid} → ${newName}...` };
      render();
      try {
        const res = await api(`/api/archive/batches/${encodeURIComponent(oldBid)}/rename`, {
          method: "POST",
          body: JSON.stringify({
            new_batch_id: newName,
            note: renameNote,
          }),
        });
        editingBatchId = null;
        await loadBatches();
        if (selectedBatchDetail && selectedBatchDetail.batch_id === oldBid) {
          selectedBatchDetail = await api(`/api/archive/batches/${encodeURIComponent(res.batch_id)}`);
        }
        statusBanner = {
          tone: "ok",
          title: `Đã đổi tên batch: ${res.old_batch_id} → ${res.batch_id}`,
          message: `Ngày batch: ${res.date || "—"}. Đã đồng bộ lại batch_meta.json và archive/index.json.`,
        };
        showToast(`Đã đổi tên batch thành ${res.batch_id}.`);
      } catch (err) {
        statusBanner = { tone: "err", title: "Đổi tên batch thất bại", message: err.message };
        showToast(err.message, true);
      } finally {
        busyOp = false;
        render();
      }
    };

    const inpRenId = $("inp-arch-rename-id");
    const inpRenNote = $("inp-arch-rename-note");
    if (inpRenId) {
      inpRenId.addEventListener("input", (e) => { renameValue = e.target.value; });
      inpRenId.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          submitRename();
        } else if (e.key === "Escape") {
          editingBatchId = null;
          render();
        }
      });
    }
    if (inpRenNote) {
      inpRenNote.addEventListener("input", (e) => { renameNote = e.target.value; });
      inpRenNote.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          submitRename();
        } else if (e.key === "Escape") {
          editingBatchId = null;
          render();
        }
      });
    }
    const btnRenPrev = $("btn-arch-rename-prev-day");
    if (btnRenPrev) {
      btnRenPrev.addEventListener("click", () => {
        renameValue = shiftDateInBatchId(renameValue, -1);
        if (inpRenId) inpRenId.value = renameValue;
      });
    }
    const btnRenNext = $("btn-arch-rename-next-day");
    if (btnRenNext) {
      btnRenNext.addEventListener("click", () => {
        renameValue = shiftDateInBatchId(renameValue, 1);
        if (inpRenId) inpRenId.value = renameValue;
      });
    }
    const btnRenSave = $("btn-arch-rename-save");
    if (btnRenSave) btnRenSave.addEventListener("click", submitRename);
    const btnRenCancel = $("btn-arch-rename-cancel");
    if (btnRenCancel) {
      btnRenCancel.addEventListener("click", () => {
        editingBatchId = null;
        render();
      });
    }

    body.querySelectorAll("[data-arch-view]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const bid = btn.dataset.archView;
        if (!bid || busyOp) return;
        busyOp = true;
        render();
        try {
          selectedBatchDetail = await api(`/api/archive/batches/${encodeURIComponent(bid)}`);
          selectedDetailStems = new Set();
        } catch (err) {
          statusBanner = { tone: "err", title: "Không đọc được chi tiết batch", message: err.message };
        } finally {
          busyOp = false;
          render();
        }
      });
    });

    body.querySelectorAll("[data-arch-del]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const bid = btn.dataset.archDel;
        if (!bid || busyOp) return;
        if (!window.confirm(`Xóa vĩnh viễn batch '${bid}' khỏi thư mục archive/? Thao tác này không thể hoàn tác.`)) return;
        busyOp = true;
        render();
        try {
          await api(`/api/archive/batches/${encodeURIComponent(bid)}`, { method: "DELETE" });
          if (selectedBatchDetail && selectedBatchDetail.batch_id === bid) {
            selectedBatchDetail = null;
            selectedDetailStems = new Set();
          }
          await loadBatches();
          statusBanner = { tone: "ok", title: `Đã xóa batch ${bid} khỏi kho lưu trữ.` };
          showToast(`Đã xóa batch ${bid}.`);
        } catch (err) {
          statusBanner = { tone: "err", title: "Xóa batch thất bại", message: err.message };
        } finally {
          busyOp = false;
          render();
        }
      });
    });

    const btnCloseDetail = $("btn-arch-close-detail");
    if (btnCloseDetail) {
      btnCloseDetail.addEventListener("click", () => {
        selectedBatchDetail = null;
        selectedDetailStems = new Set();
        render();
      });
    }

    body.querySelectorAll('input[name="arch-detail-mode"]').forEach((r) => {
      r.addEventListener("change", (e) => { restoreMode = e.target.value; });
    });
    const chkDetailOv = $("chk-arch-detail-overwrite");
    if (chkDetailOv) chkDetailOv.addEventListener("change", (e) => { restoreOverwrite = e.target.checked; });

    const chkDetailAll = $("chk-arch-detail-all");
    if (chkDetailAll && selectedBatchDetail) {
      chkDetailAll.addEventListener("change", (e) => {
        selectedDetailStems = e.target.checked
          ? new Set((selectedBatchDetail.files || []).map((f) => f.stem))
          : new Set();
        render();
      });
    }
    body.querySelectorAll(".arch-detail-chk").forEach((chk) => {
      chk.addEventListener("change", (e) => {
        const st = e.target.dataset.stem;
        if (e.target.checked) selectedDetailStems.add(st);
        else selectedDetailStems.delete(st);
        const btn = $("btn-arch-restore-selected");
        if (btn) {
          btn.disabled = busyOp || !selectedDetailStems.size;
          btn.textContent = `♻️ Khôi phục đã chọn (${selectedDetailStems.size})`;
        }
      });
    });

    const btnRestoreSel = $("btn-arch-restore-selected");
    if (btnRestoreSel && selectedBatchDetail) {
      btnRestoreSel.addEventListener("click", () =>
        doRestore(Array.from(selectedDetailStems), { batchId: selectedBatchDetail.batch_id })
      );
    }

    body.querySelectorAll("[data-arch-restore-one]").forEach((btn) => {
      btn.addEventListener("click", () =>
        doRestore([btn.dataset.archRestoreOne], { batchId: btn.dataset.archBatch })
      );
    });

    // Bind Tab 2: Analyze
    const btnRunAnalyze = $("btn-eval-run-analyze");
    if (btnRunAnalyze) {
      btnRunAnalyze.addEventListener("click", async () => {
        if (busyOp) return;
        const excelInput = $("inp-eval-excel");
        if (!excelInput || !excelInput.files || !excelInput.files.length) {
          showToast("Vui lòng chọn file Excel báo cáo chấm điểm (.xlsx).", true);
          return;
        }
        const fd = new FormData();
        fd.append("excel", excelInput.files[0]);
        const failedFileInput = $("inp-eval-failed-file");
        if (failedFileInput && failedFileInput.files && failedFileInput.files.length) {
          fd.append("failed_file", failedFileInput.files[0]);
        }
        const pasteTxt = $("txt-eval-failed-paste") ? $("txt-eval-failed-paste").value.trim() : "";
        if (pasteTxt) fd.append("failed_text", pasteTxt);
        const pickedBatches = Array.from(body.querySelectorAll(".chk-analyze-batch:checked")).map((c) => c.value);
        if (pickedBatches.length) fd.append("batch_ids", pickedBatches.join(","));
        const syncMem = $("chk-eval-sync-mem") ? $("chk-eval-sync-mem").checked : false;
        fd.append("sync_memory", syncMem ? "true" : "false");
        fd.append("save_report", "true");

        busyOp = true;
        statusBanner = { tone: "info", title: "Đang đọc Excel và đối chiếu với kho archive/..." };
        render();
        try {
          const resp = await fetch("/api/archive/analyze", { method: "POST", body: fd });
          const data = await resp.json().catch(() => ({}));
          if (!resp.ok) throw new Error(data.error || `Lỗi HTTP ${resp.status}`);
          analyzeReport = data;
          selectedFailedStems = new Set(
            (data.failed_details || []).filter((f) => f.can_restore).map((f) => f.stem)
          );
          const ov = data.overview || {};
          const memPart = data.memory_sync
            ? ` · đã đồng bộ ${data.memory_sync.marked_failed || 0} cờ eval_failed vào Bộ nhớ học`
            : "";
          statusBanner = {
            tone: "ok",
            title: `Đối chiếu xong: khớp ${ov.matched_total || 0} bài (Đạt ${formatPct(ov.pass_rate)} · Không đạt ${ov.failed_count || 0})`,
            message: `${ov.archived_failed_count || 0}/${ov.failed_count || 0} bài không đạt có sẵn trong kho${memPart}.`,
          };
          showToast("Đã hoàn tất đối chiếu báo cáo chấm điểm.");
        } catch (err) {
          statusBanner = { tone: "err", title: "Đối chiếu thất bại", message: err.message };
          showToast(err.message, true);
        } finally {
          busyOp = false;
          render();
        }
      });
    }

    const btnSyncMem = $("btn-arch-sync-mem");
    if (btnSyncMem && analyzeReport) {
      btnSyncMem.addEventListener("click", async () => {
        if (busyOp) return;
        busyOp = true;
        render();
        try {
          const res = await api("/api/archive/sync-memory", {
            method: "POST",
            body: JSON.stringify({
              failed_stems: analyzeReport.failed_stems || [],
              passed_stems: analyzeReport.passed_stems || [],
            }),
          });
          statusBanner = {
            tone: "ok",
            title: "Đã đồng bộ cờ eval_failed vào Bộ nhớ tự học",
            message: `Gắn cờ không đạt: ${res.marked_failed || 0} bài · gỡ cờ (bài đã đạt): ${res.cleared_passed || 0} bài.`,
          };
          showToast("Đã đồng bộ Bộ nhớ tự học.");
        } catch (err) {
          statusBanner = { tone: "err", title: "Đồng bộ thất bại", message: err.message };
        } finally {
          busyOp = false;
          render();
        }
      });
    }

    body.querySelectorAll('input[name="arch-fail-mode"]').forEach((r) => {
      r.addEventListener("change", (e) => { restoreMode = e.target.value; });
    });
    const chkFailOv = $("chk-arch-fail-overwrite");
    if (chkFailOv) chkFailOv.addEventListener("change", (e) => { restoreOverwrite = e.target.checked; });

    const chkFailAll = $("chk-arch-failed-all");
    if (chkFailAll && analyzeReport) {
      chkFailAll.addEventListener("change", (e) => {
        const restorable = (analyzeReport.failed_details || []).filter((f) => f.can_restore).map((f) => f.stem);
        selectedFailedStems = e.target.checked ? new Set(restorable) : new Set();
        render();
      });
    }
    body.querySelectorAll(".arch-failed-chk").forEach((chk) => {
      chk.addEventListener("change", (e) => {
        const st = e.target.dataset.stem;
        if (e.target.checked) selectedFailedStems.add(st);
        else selectedFailedStems.delete(st);
        const btn = $("btn-arch-restore-failed");
        if (btn && analyzeReport) {
          const totRest = (analyzeReport.failed_details || []).filter((f) => f.can_restore).length;
          btn.disabled = busyOp || !selectedFailedStems.size;
          btn.textContent = `♻️ Khôi phục bài không đạt đã chọn (${selectedFailedStems.size}/${totRest})`;
        }
      });
    });

    const buildEvalNotesMap = (stemsList) => {
      const map = {};
      const wanted = new Set(stemsList);
      for (const item of (analyzeReport?.failed_details || [])) {
        if (wanted.has(item.stem) && item.summary_note) {
          map[item.stem] = item.summary_note;
        }
      }
      return map;
    };

    const btnRestoreFailed = $("btn-arch-restore-failed");
    if (btnRestoreFailed && analyzeReport) {
      btnRestoreFailed.addEventListener("click", () => {
        const list = Array.from(selectedFailedStems);
        doRestore(list, { evalNotes: buildEvalNotesMap(list) });
      });
    }

    body.querySelectorAll("[data-arch-restore-failed-one]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const st = btn.dataset.archRestoreFailedOne;
        doRestore([st], { evalNotes: buildEvalNotesMap([st]) });
      });
    });

    // Bind Tab 3: Lookup
    const doLookup = async () => {
      const inp = $("inp-arch-lookup");
      lookupQuery = inp ? inp.value.trim() : "";
      busyOp = true;
      render();
      try {
        lookupResult = await api(`/api/archive/lookup?q=${encodeURIComponent(lookupQuery)}`);
      } catch (err) {
        statusBanner = { tone: "err", title: "Tra cứu thất bại", message: err.message };
      } finally {
        busyOp = false;
        render();
      }
    };
    const btnLookup = $("btn-arch-lookup");
    if (btnLookup) btnLookup.addEventListener("click", doLookup);
    const inpLookup = $("inp-arch-lookup");
    if (inpLookup) {
      inpLookup.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          doLookup();
        }
      });
    }
    body.querySelectorAll("[data-arch-lookup-restore]").forEach((btn) => {
      btn.addEventListener("click", () =>
        doRestore([btn.dataset.archLookupRestore], {
          batchId: btn.dataset.archBatch,
          mode: btn.dataset.archMode || "clean",
        })
      );
    });
  };

  try {
    await loadBatches();
    render();
  } catch (err) {
    body.innerHTML = `<div class="mem-banner mem-banner-err">Không tải được kho lưu trữ batch: ${escapeHtml(err.message)}</div>`;
  }
}
