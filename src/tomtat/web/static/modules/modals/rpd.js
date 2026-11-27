// Hộp thoại ma trận trạng thái RPD/RPM từng API Key (khóa/mở khóa/test trực tiếp)
import { renderRpdStatus } from "../sidebar.js";
import { $, api, escapeHtml, showToast } from "../utils.js";
import { stopLogsPolling } from "./logs.js";
import { setPreviewModalWide } from "./shell.js";

function rpdStatusIcon(st) {
  if (st === "available") return "🟢";
  if (st === "cooldown" || st === "cooldown_regional_rpm" || st === "cooldown_bg_overload") return "⏳";
  if (st === "warning_429") return "🟡";
  if (st === "invalid_key") return "⛔";
  if (st === "manual_locked") return "🔒";
  return "🔴";
}

function buildRpdProbeBannerHtml(banner) {
  if (!banner) return "";
  const cls = banner.tone === "ok" ? "is-ok" : banner.tone === "err" ? "is-err" : "is-warn";
  const errDetail = banner.error
    ? `<div style="margin-top:4px;font-family:Consolas,monospace;font-size:11.5px;white-space:pre-wrap">${escapeHtml(banner.error)}</div>`
    : "";
  return `<div class="rpd-probe-banner ${cls}">
    <strong>${escapeHtml(banner.title || "Kết quả kiểm tra")}</strong>: ${escapeHtml(banner.message || "")}${errDetail}
  </div>`;
}

export async function openRpdModal(initialModel = "ALL") {
  stopLogsPolling();
  setPreviewModalWide(true);
  if ($("preview-modal-title")) {
    $("preview-modal-title").textContent = "Trạng thái RPD từng Model & từng API Key (Đối chiếu Google AI Studio)";
  }
  const body = $("preview-modal-body");
  if (!body) return;
  body.innerHTML = `<div class="muted" style="padding:18px">Đang tải dữ liệu trạng thái RPD từng key...</div>`;
  $("preview-modal").classList.remove("hidden");

  let selectedModel = initialModel || "ALL";
  let filterMode = "all";
  let searchQuery = "";
  let rpdData = null;
  let probeBanner = null;
  let busyOp = false;

  const matchesFilter = (cell) => {
    if (!cell) return false;
    if (filterMode === "exhausted") return Boolean(cell.exhausted);
    if (filterMode === "manual_locked") return cell.status === "manual_locked" || Boolean(cell.manual_locked);
    if (filterMode === "warn") {
      return (
        cell.status === "warning_429" ||
        cell.status === "cooldown" ||
        cell.status === "cooldown_regional_rpm" ||
        cell.status === "cooldown_bg_overload"
      );
    }
    if (filterMode === "available") return !cell.exhausted;
    if (filterMode === "used") return Number(cell.used || 0) > 0;
    return true;
  };

  const renderContent = () => {
    if (!rpdData) return;
    const prevBodyScroll = body.scrollTop || 0;
    const prevTableWrap = body.querySelector(".rpd-table-wrap");
    const prevTableScroll = prevTableWrap ? (prevTableWrap.scrollTop || 0) : 0;
    const models = rpdData.models || [];
    const keys = rpdData.keys || [];
    if (selectedModel !== "ALL" && !models.some((m) => m.model === selectedModel)) {
      selectedModel = "ALL";
    }

    const qLow = searchQuery.trim().toLowerCase();
    const filteredKeys = keys.filter((kRow) => {
      if (qLow) {
        const hay = `${kRow.index} ${kRow.key_tail} ${kRow.key_label}`.toLowerCase();
        if (!hay.includes(qLow)) return false;
      }
      if (selectedModel === "ALL") {
        if (filterMode === "all") return true;
        return models.some((m) => matchesFilter(kRow.models[m.model]));
      }
      return matchesFilter(kRow.models[selectedModel]);
    });

    const totalExhAll = keys.reduce(
      (acc, kRow) => acc + models.filter((m) => (kRow.models[m.model] || {}).exhausted).length,
      0
    );
    const disabledKeys = Array.isArray(rpdData.disabled_keys) ? rpdData.disabled_keys : [];
    const manualLockedKeys = Array.isArray(rpdData.manual_locked_keys) ? rpdData.manual_locked_keys : [];
    const manualLockedPairs = Array.isArray(rpdData.manual_locked_pairs) ? rpdData.manual_locked_pairs : [];
    const zeroQuotaKeys = Array.isArray(rpdData.zero_quota_keys) ? rpdData.zero_quota_keys : [];
    const selModelInfo = models.find((m) => m.model === selectedModel) || null;
    const probeTargets =
      selectedModel === "ALL"
        ? []
        : keys.filter((kRow) => {
          const c = kRow.models[selectedModel] || {};
          return c.exhausted && c.status !== "invalid_key" && c.status !== "manual_locked" && !c.manual_locked;
        });
    const unlockableCount =
      selectedModel === "ALL"
        ? keys.reduce(
          (acc, kRow) =>
            acc +
            models.filter((m) => {
              const c = kRow.models[m.model] || {};
              return c.exhausted && c.status !== "invalid_key" && c.status !== "manual_locked" && !c.manual_locked;
            }).length,
          0
        )
        : probeTargets.length;

    const formatOutageRem = (sec) => {
      const s = Math.max(1, Math.round(Number(sec || 0)));
      const m = Math.floor(s / 60);
      const r = s % 60;
      if (m > 0) return r > 0 ? `${m}p${r}s` : `${m}p`;
      return `${r}s`;
    };

    const tabsHtml = [
      `<button type="button" class="rpd-tab-btn${selectedModel === "ALL" ? " active" : ""}" data-rpd-tab="ALL">
        <strong>📋 Tất cả model (Ma trận)</strong>
        <small>${keys.length} key · ${totalExhAll} cặp đang khóa</small>
      </button>`,
      ...models.map((m) => {
        const activeCls = selectedModel === m.model ? " active" : "";
        const qpsTabTxt = m.qps_429_used > 0 ? ` (+${m.qps_429_used} QPS)` : "";
        const regTabTxt = m.regional_rpm_429_used > 0 ? ` (+${m.regional_rpm_429_used} RPM vùng)` : "";
        const bgTabTxt = m.bg_429_used > 0 ? ` (+${m.bg_429_used} 429 nền)` : "";
        const outagePill =
          m.in_outage && Number(m.outage_remaining_s || 0) > 0
            ? ` <span class="rpd-outage-pill">⚡ Nghỉ 503: ${escapeHtml(formatOutageRem(m.outage_remaining_s))}</span>`
            : "";
        return `<button type="button" class="rpd-tab-btn${activeCls}" data-rpd-tab="${escapeHtml(m.model)}">
          <strong>${escapeHtml(m.model)}${outagePill}</strong>
          <small>Còn ${m.available_keys}/${keys.length} key · OK:${m.ok_used} · RPD:${m.used}/${m.limit}${escapeHtml(qpsTabTxt)}${escapeHtml(regTabTxt)}${escapeHtml(bgTabTxt)}</small>
        </button>`;
      }),
    ].join("");

    let tableHtml = "";
    if (!keys.length) {
      tableHtml = `<div class="muted" style="padding:14px">Chưa cấu hình API key nào trong <code>api_keys.txt</code> hoặc biến môi trường.</div>`;
    } else if (!filteredKeys.length) {
      tableHtml = `<div class="muted" style="padding:14px">Không có key nào khớp bộ lọc hiện tại.</div>`;
    } else if (selectedModel === "ALL") {
      const headCols = models
        .map(
          (m) =>
            `<th>${escapeHtml(m.model)}<br><small style="font-weight:500;color:#64748b">${m.rpd_per_key}/key · còn ${m.available_keys}/${keys.length}</small></th>`
        )
        .join("");
      const rowsHtml = filteredKeys
        .map((kRow) => {
          const cells = models
            .map((m) => {
              const c = kRow.models[m.model] || {};
              const icon = rpdStatusIcon(c.status);
              const trTxt = c.transient_used > 0 ? ` (+${c.transient_used} lỗi)` : "";
              const qpsTxt = c.qps_429_count > 0 ? ` · +${c.qps_429_count} QPS` : "";
              const regTxt = c.regional_rpm_429_count > 0 ? ` · +${c.regional_rpm_429_count} RPM vùng` : "";
              const bgTxt = c.bg_429_count > 0 ? ` · +${c.bg_429_count} 429 nền` : "";
              const strikeTxt = c.strikes_429 > 0 && !c.exhausted ? ` · 429:${c.strikes_429}/3` : "";
              const zeroNote = c.zero_quota_suspected
                ? `<div style="font-size:10.5px;color:#b45309">⚠️ Nghi quota vùng = 0 (OK=0)</div>`
                : "";
              const reasonLine = c.exhausted && c.reason_vi ? `<div style="font-size:10.5px;color:#991b1b">${escapeHtml(c.reason_vi)}</div>` : "";
              const totalGoogleLine =
                c.qps_429_count > 0
                  ? `<div style="font-size:10.5px;color:#64748b">Gửi Google (gồm QPS): <strong>${c.total_sent_with_qps || c.used || 0}</strong></div>`
                  : "";
              return `<td>
                <div class="rpd-matrix-cell" data-drill-model="${escapeHtml(m.model)}" title="Bấm để xem chi tiết ${escapeHtml(m.model)}">
                  <div><span class="rpd-st-pill rpd-st-${escapeHtml(c.status || "available")}">${icon} ${escapeHtml(c.status_vi || "Còn RPD")}</span></div>
                  <div style="margin-top:3px;font-family:Consolas,monospace;font-size:11.5px">
                    OK:<strong>${c.ok_used || 0}</strong> · RPD:<strong>${c.used || 0}/${c.rpd_limit || m.rpd_per_key}</strong>${escapeHtml(trTxt)}${escapeHtml(qpsTxt)}${escapeHtml(regTxt)}${escapeHtml(bgTxt)}${escapeHtml(strikeTxt)}
                  </div>
                  ${totalGoogleLine}
                  ${zeroNote}
                  ${reasonLine}
                </div>
              </td>`;
            })
            .join("");
          const keyQpsNote =
            kRow.total_qps_429 > 0
              ? ` (+${kRow.total_qps_429} QPS = ${kRow.total_sent_with_qps} gửi)`
              : "";
          const keyRegNote =
            kRow.total_regional_rpm_429 > 0
              ? ` (+${kRow.total_regional_rpm_429} RPM vùng)`
              : "";
          const keyBgNote =
            kRow.total_bg_429 > 0
              ? ` (+${kRow.total_bg_429} 429 nền)`
              : "";
          const manualBadge = kRow.manual_locked
            ? `<div class="rpd-key-badge-manual">🔒 Đang khóa cả key${kRow.manual_lock_permanent === false ? " (hôm nay)" : " (qua 15h)"}</div>`
            : "";
          const keyActionBtn = kRow.disabled
            ? ""
            : kRow.manual_locked
              ? `<button type="button" class="btn btn-sm" data-unlock-key-all="${escapeHtml(kRow.key_id)}" title="Mở khóa toàn bộ các model của key này" ${busyOp ? "disabled" : ""}>🔓 Mở key</button>`
              : `<button type="button" class="btn btn-sm btn-rpd-lock" data-lock-key="${escapeHtml(kRow.key_id)}" title="Tự khóa thủ công cả key này (không bao giờ gọi nữa cho tới khi tự mở)" ${busyOp ? "disabled" : ""}>🔒 Khóa cả key</button>`;
          return `<tr>
            <td class="rpd-key-code">
              ${escapeHtml(kRow.key_label)}
              ${manualBadge}
              <div style="font-weight:400;font-size:11px;color:#64748b">Chu kỳ PT: ${kRow.total_ok_used} OK / ${kRow.total_used} RPD${escapeHtml(keyQpsNote)}${escapeHtml(keyRegNote)}${escapeHtml(keyBgNote)}</div>
              ${keyActionBtn ? `<div class="rpd-key-actions">${keyActionBtn}</div>` : ""}
            </td>
            ${cells}
          </tr>`;
        })
        .join("");
      tableHtml = `<div class="rpd-table-wrap"><table class="rpd-table">
        <thead><tr><th>API Key</th>${headCols}</tr></thead>
        <tbody>${rowsHtml}</tbody>
      </table></div>`;
    } else {
      const rowsHtml = filteredKeys
        .map((kRow) => {
          const c = kRow.models[selectedModel] || {};
          const icon = rpdStatusIcon(c.status);
          const lim = Number(c.rpd_limit || 20);
          const pct = lim > 0 ? Math.min(100, Math.round((Number(c.used || 0) / lim) * 100)) : 0;
          const barCls = pct >= 100 ? " is-full" : pct >= 80 ? " is-warn" : "";
          const trParts = [];
          if (c.err_503_used) trParts.push(`503:${c.err_503_used}`);
          if (c.err_timeout_used) trParts.push(`TO:${c.err_timeout_used}`);
          if (c.cancelled_used) trParts.push(`Hủy:${c.cancelled_used}`);
          const trDetail = trParts.length ? ` (${trParts.join(", ")})` : "";
          const errInfo = c.reason_vi
            ? `<div><strong style="color:#991b1b">${escapeHtml(c.reason_vi)}</strong></div>`
            : (c.zero_quota_suspected ? `<div><strong style="color:#b45309">⚠️ Nghi project bị cấp quota vùng = 0 (OK=0)</strong></div>` : "");
          const rawErr = c.last_error
            ? `<div class="rpd-err-snippet">${escapeHtml(c.last_error)}</div>`
            : `<span class="muted">—</span>`;
          const timeLine = c.last_call_at
            ? `<div class="muted" style="font-size:11px">Gần nhất: ${escapeHtml(c.last_call_at)}</div>`
            : "";
          const isCellManual = Boolean(c.manual_locked || c.status === "manual_locked");
          const isWholeManual = Boolean(kRow.manual_locked || c.manual_lock_scope === "key");
          const probeDisabled = busyOp || rpdData.mock || isCellManual;
          const probeTitle = isCellManual
            ? "Key/model này đang khóa thủ công — không gửi request test tới Google"
            : "Gửi 1 request nhỏ kiểm tra thực tế với Google API (tốn 1 RPD nếu key còn hạn mức)";
          const rowActionBtns = [
            `<button type="button" class="btn btn-sm" data-probe-key="${escapeHtml(kRow.key_id)}" data-probe-model="${escapeHtml(selectedModel)}" title="${escapeHtml(probeTitle)}" ${probeDisabled ? "disabled" : ""}>🧪 Test</button>`,
          ];
          if (isWholeManual) {
            rowActionBtns.push(
              `<button type="button" class="btn btn-sm" data-unlock-key-all="${escapeHtml(kRow.key_id)}" title="Key này đang khóa cả key — bấm để mở khóa toàn bộ các model" ${busyOp ? "disabled" : ""}>🔓 Mở key</button>`
            );
          } else if (isCellManual) {
            rowActionBtns.push(
              `<button type="button" class="btn btn-sm" data-unlock-key="${escapeHtml(kRow.key_id)}" data-unlock-model="${escapeHtml(selectedModel)}" title="Mở khóa thủ công cho ${escapeHtml(selectedModel)}" ${busyOp ? "disabled" : ""}>🔓 Mở</button>`
            );
            if (!kRow.disabled) {
              rowActionBtns.push(
                `<button type="button" class="btn btn-sm btn-rpd-lock" data-lock-key="${escapeHtml(kRow.key_id)}" title="Tự khóa thủ công toàn bộ các model của key này" ${busyOp ? "disabled" : ""}>🔒 Cả key</button>`
              );
            }
          } else {
            if (c.exhausted || c.strikes_429 > 0 || c.cooldown_remaining_s > 0) {
              rowActionBtns.push(
                `<button type="button" class="btn btn-sm" data-unlock-key="${escapeHtml(kRow.key_id)}" data-unlock-model="${escapeHtml(selectedModel)}" title="Mở khóa trạng thái hết RPD/cooldown cho key này (không tốn request)" ${busyOp ? "disabled" : ""}>🔓 Mở</button>`
              );
            }
            if (!kRow.disabled) {
              rowActionBtns.push(
                `<button type="button" class="btn btn-sm btn-rpd-lock" data-lock-key="${escapeHtml(kRow.key_id)}" data-lock-model="${escapeHtml(selectedModel)}" title="Tự khóa thủ công key này riêng trên ${escapeHtml(selectedModel)} (tới 15:00 VN hoặc khi tự mở)" ${busyOp ? "disabled" : ""}>🔒 Khóa</button>`,
                `<button type="button" class="btn btn-sm btn-rpd-lock" data-lock-key="${escapeHtml(kRow.key_id)}" title="Tự khóa thủ công toàn bộ các model của key này (giữ qua 15:00 VN tới khi tự mở)" ${busyOp ? "disabled" : ""}>🔒 Cả key</button>`
              );
            }
          }
          const manualRowBadge = kRow.manual_locked
            ? `<div class="rpd-key-badge-manual">🔒 Khóa cả key</div>`
            : "";

          return `<tr>
            <td class="rpd-key-code">${escapeHtml(kRow.key_label)}${manualRowBadge}</td>
            <td><span class="rpd-st-pill rpd-st-${escapeHtml(c.status || "available")}">${icon} ${escapeHtml(c.status_vi || "Còn RPD")}</span></td>
            <td><strong style="color:#047857">${c.ok_used || 0}</strong> <span class="muted">(ước còn ${c.remaining_ok_est ?? lim})</span></td>
            <td>${c.transient_used || 0}${escapeHtml(trDetail)}</td>
            <td>
              <strong>${c.used || 0}</strong> / ${lim}
              <div class="rpd-mini-bar${barCls}"><span style="width:${pct}%"></span></div>
              ${c.qps_429_count > 0 ? `<div class="muted" style="font-size:11px">Gửi Google (gồm QPS): <strong>${c.total_sent_with_qps || 0}</strong></div>` : ""}
            </td>
            <td>Strike: <strong>${c.strikes_429 || 0}/3</strong><br><span class="muted">QPS: ${c.qps_429_count || 0}${c.regional_rpm_429_count > 0 ? ` · RPM vùng: ${c.regional_rpm_429_count}` : ""}${c.bg_429_count > 0 ? ` · Nền: ${c.bg_429_count}` : ""}</span></td>
            <td>${errInfo}${rawErr}${timeLine}</td>
            <td><div class="rpd-row-actions">${rowActionBtns.join("")}</div></td>
          </tr>`;
        })
        .join("");

      tableHtml = `<div class="rpd-table-wrap"><table class="rpd-table">
        <thead>
          <tr>
            <th>API Key</th>
            <th>Trạng thái trong code</th>
            <th title="Số lượt phản hồi thành công (200 OK) — sát nhất với RPD trên Google AI Studio">Thành công (200)</th>
            <th title="Các lỗi 503 high demand / Timeout / Hủy giữa chừng — Google AI Studio vẫn có thể tính 503 vào RPD, nên công cụ tự trượt ngay sau 1 lần 503 và hạ nhiệt leo thang (3p→6p→12p→15p)">503 / Timeout / Hủy</th>
            <th>Tổng gửi / Cấu hình</th>
            <th>429 (Strike / QPS / RPM vùng)</th>
            <th>Lý do khóa / Lỗi gần nhất</th>
            <th>Thao tác</th>
          </tr>
        </thead>
        <tbody>${rowsHtml}</tbody>
      </table></div>`;
    }

    const probeExhaustedBtn =
      selectedModel !== "ALL" && probeTargets.length > 0 && !rpdData.mock
        ? `<button type="button" id="btn-rpd-probe-exh" class="btn btn-sm" ${busyOp ? "disabled" : ""}>🧪 Test ${probeTargets.length} key đang khóa</button>`
        : "";
    const unlockBulkBtn =
      unlockableCount > 0
        ? `<button type="button" id="btn-rpd-unlock-bulk" class="btn btn-sm" ${busyOp ? "disabled" : ""}>🔓 Mở khóa ${selectedModel === "ALL" ? `tất cả (${unlockableCount})` : `${unlockableCount} key`}</button>`
        : "";

    const activeCount = Number(rpdData.active_key_count ?? keys.length);
    const disabledBannerHtml = disabledKeys.length > 0
      ? `<div class="rpd-probe-banner is-err" style="margin-bottom:8px">
          <div style="font-weight:700">⛔ ${disabledKeys.length} API key đã bị Google vô hiệu hóa / suspended (đã cách ly vĩnh viễn qua reset 15:00 VN)</div>
          <div style="margin-top:3px;font-size:12px">
            Các key: <strong>${escapeHtml(disabledKeys.map((d) => d.key_label).join(", "))}</strong>.
            Hệ thống sẽ không tự gửi request lại vào các key này (và bỏ qua khi bấm Test/Mở khóa hàng loạt) để bảo vệ tài khoản. Hãy gỡ khỏi <code>api_keys.txt</code> hoặc kiểm tra/kháng nghị trong Google AI Studio.
          </div>
        </div>`
      : "";
    const manualBannerParts = [];
    if (manualLockedKeys.length > 0) {
      manualBannerParts.push(`Cả key (${manualLockedKeys.length}): <strong>${escapeHtml(manualLockedKeys.map((d) => d.key_label).join(", "))}</strong>`);
    }
    if (manualLockedPairs.length > 0) {
      manualBannerParts.push(`Theo model (${manualLockedPairs.length}): <strong>${escapeHtml(manualLockedPairs.map((p) => `${p.key_label} (${p.model})`).join(", "))}</strong>`);
    }
    const manualLockedBannerHtml = (manualLockedKeys.length > 0 || manualLockedPairs.length > 0)
      ? `<div class="rpd-probe-banner is-warn" style="margin-bottom:8px">
          <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px">
            <div style="font-weight:700">🔒 Đang khóa thủ công theo yêu cầu của bạn (không tự gọi &amp; không Test)</div>
            <button type="button" id="btn-rpd-unlock-manual-all" class="btn btn-sm" ${busyOp ? "disabled" : ""}>🔓 Mở tất cả khóa thủ công</button>
          </div>
          <div style="margin-top:3px;font-size:12px">
            ${manualBannerParts.join(" · ")}.
            Các key tự khóa sẽ bị bỏ qua khi chạy tự động, khi bấm <em>Test hàng loạt</em> và khi bấm <em>Mở khóa RPD hàng loạt</em> (khóa cả key được giữ qua cả mốc reset <code>15:00 VN</code> tới khi bạn bấm Mở).
          </div>
        </div>`
      : "";
    const zeroQuotaBannerHtml = zeroQuotaKeys.length > 0
      ? `<div class="rpd-probe-banner is-warn" style="margin-bottom:8px">
          <div style="font-weight:700">⚠️ ${zeroQuotaKeys.length} API key nghi bị cấp hạn mức = 0 theo vùng (OK=0, lỗi <code>quota_limit_value=0</code>)</div>
          <div style="margin-top:3px;font-size:12px">
            Các key: <strong>${escapeHtml(zeroQuotaKeys.map((z) => z.key_label).join(", "))}</strong>.
            Hệ thống tự động giãn hạ nhiệt lũy thừa (15p → 1h → 2h) để không bắn dò liên tục vào project bị Google siết quota về 0.
          </div>
        </div>`
      : "";
    const antiSweep = rpdData.anti_sweep || {};
    const antiSweepBannerHtml = antiSweep.tripped
      ? `<div class="rpd-probe-banner is-err" style="margin-bottom:8px">
          <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px">
            <div style="font-weight:700">🚨 CẦU DAO ANTI-SWEEP ĐÃ NGẮT KHẨN CẤP (Đã tự dừng batch bảo vệ key)</div>
            <button type="button" id="btn-rpd-reset-anti-sweep" class="btn btn-sm" ${busyOp ? "disabled" : ""}>✅ Đã kiểm tra &amp; Mở lại cầu dao</button>
          </div>
          <div style="margin-top:4px;font-size:12px">${escapeHtml(antiSweep.reason || "Phát hiện nhiều key liên tiếp bị Google khóa/hạ quota về 0.")}</div>
        </div>`
      : "";
    const modelOutages = Array.isArray(rpdData.model_outages)
      ? rpdData.model_outages.filter((mo) => mo && Number(mo.remaining_s || 0) > 0)
      : [];
    const modelOutageBannerHtml = modelOutages.length > 0
      ? `<div class="rpd-probe-banner is-warn" style="margin-bottom:8px">
          <div style="font-weight:700">⚡ Đang tạm nghỉ hạ nhiệt bão 503 để tiết kiệm RPD (${modelOutages.length} model)</div>
          <div style="margin-top:4px;font-size:12px;display:flex;flex-wrap:wrap;gap:6px;align-items:center">
            ${modelOutages
        .map(
          (mo) =>
            `<span class="rpd-outage-item"><strong>${escapeHtml(mo.model)}</strong> (còn ${escapeHtml(formatOutageRem(mo.remaining_s))} · mức ${Number(mo.strikes || 1)}) <button type="button" class="btn btn-sm" data-clear-outage-model="${escapeHtml(mo.model)}" ${busyOp ? "disabled" : ""}>🔄 Thử lại ngay</button></span>`
        )
        .join(" ")}
          </div>
          <div style="margin-top:3px;font-size:11.5px;opacity:0.9">
            Vì Google AI Studio vẫn trừ RPD cho lỗi <code>503</code>, công cụ tự bỏ qua model đang nghẽn (3p → 6p → 12p → 15p) và chỉ gửi đúng 1 lượt thăm dò khi hết hạn.
          </div>
        </div>`
      : "";
    const tooManyKeysBannerHtml = rpdData.too_many_keys_warning
      ? `<div class="rpd-probe-banner is-warn" style="margin-bottom:8px">
          <div style="font-weight:700">🛡️ Cảnh báo rủi ro Free Tier: Đang nạp ${Number(rpdData.active_key_count || 0)} key hoạt động (khuyến nghị tối đa ${Number(rpdData.max_recommended_keys || 3)} key chính chủ / 1 IP)</div>
          <div style="margin-top:3px;font-size:12px">
            Chạy quá nhiều project Free Tier trên cùng một máy/IP rất dễ bị Google Trust &amp; Safety quét theo cụm (Warned/Suspended). Hãy ưu tiên giữ <strong>1–3 key chính chủ</strong> trong <code>api_keys.txt</code>.
          </div>
        </div>`
      : "";
    const safetyModeLabel = rpdData.safety_mode === "sticky" ? "Sticky-Key (An toàn)" : "Round-Robin";
    const errRatePct = Number(rpdData.cycle_error_rate_pct || 0);
    const errRateColor = errRatePct >= 25 ? "#b91c1c" : (errRatePct >= 10 ? "#b45309" : "#15803d");

    body.innerHTML = `
      <div class="rpd-modal-banner">
        <div style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px;align-items:center">
          <div>
            <strong>Chu kỳ ngày (Pacific Time):</strong> <code>${escapeHtml(rpdData.cycle_date || "")}</code>
            · <strong>Reset tiếp theo:</strong> ${escapeHtml(rpdData.next_reset_local || "15:00 giờ VN")}
            · <strong>Tổng key:</strong> ${keys.length}${(disabledKeys.length > 0 || manualLockedKeys.length > 0) ? ` (còn hoạt động: <strong>${activeCount}</strong>)` : ""}
            · <strong>Chế độ:</strong> <span class="badge">${escapeHtml(safetyModeLabel)}</span>
            · <strong>Tỷ lệ lỗi chu kỳ:</strong> <strong style="color:${errRateColor}">${errRatePct}%</strong> (${Number(rpdData.cycle_ok_total || 0)}/${Number(rpdData.cycle_attempts_total || 0)} OK)
            ${rpdData.mock ? ' · <span class="badge">Đang chạy --mock</span>' : ""}
          </div>
          <div class="muted">Hiển thị ${filteredKeys.length}/${keys.length} key</div>
        </div>
        <details class="rpd-modal-guide">
          <summary style="cursor:pointer;font-weight:600;color:#1e40af">ℹ️ Vì sao số RPD/RPM trong code có thể khác Google AI Studio Rate Limit?</summary>
          <ul>
            <li><strong>Cửa sổ thời gian khác nhau:</strong> Google AI Studio hiển thị <em>"Peak usage ... over the last 1 day"</em> (<strong>24 giờ trượt gần nhất</strong>, gồm cả lượt trước mốc <code>15:00 VN</code> hoặc log cũ đã xóa), còn Web đếm theo <strong>chu kỳ ngày <code>00:00 Pacific Time</code></strong>.</li>
            <li><strong>Lỗi <code>429 QPS</code>, <code>429 RPM vùng</code> &amp; <code>503</code>:</strong> Google AI Studio vẫn có thể cộng cả <code>429 QPS</code> (nếu gửi trùng payload) và một phần <code>503</code> vào biểu đồ RPM/RPD, trong khi Web tách riêng <strong>+QPS</strong> và <strong>+RPM vùng</strong> (lỗi <code>Request limit per minute for a region</code> chỉ hạ nhiệt tạm thời, không khóa RPD ngày). Bấm <strong>∑ Đã gửi</strong> để đối chiếu sát với Google AI Studio.</li>
            <li><strong>Kiểm tra trùng Google Cloud Project:</strong> Nếu nhiều API key trong <code>api_keys.txt</code> vô tình tạo chung <strong>1 Project</strong> trên AI Studio (xem cột <em>Project</em> ở trang API Keys), Google sẽ <strong>cộng gộp RPM và RPD của mọi key thuộc Project đó</strong> — dễ làm RPM vượt 5 và RPD tăng gấp bội dù mỗi key chỉ gửi 1–2 lượt.</li>
            <li><strong>Khóa thủ công / Kiểm tra / Mở khóa:</strong> Khi thấy trên AI Studio một key đã tới giới hạn RPD, bấm <strong>🔒 Khóa cả key</strong> (giữ qua reset 15:00 VN) hoặc <strong>🔒 Khóa</strong> theo model để tool <strong>không bao giờ gọi hay Test</strong> key đó nữa (vẫn giữ nguyên số thứ tự <code>Key #</code>).</li>
          </ul>
        </details>
      </div>
      <div class="rpd-model-tabs">${tabsHtml}</div>
      ${antiSweepBannerHtml}
      ${modelOutageBannerHtml}
      ${tooManyKeysBannerHtml}
      ${disabledBannerHtml}
      ${manualLockedBannerHtml}
      ${zeroQuotaBannerHtml}
      ${buildRpdProbeBannerHtml(probeBanner)}
      <div class="rpd-modal-toolbar">
        <div class="rpd-modal-filters">
          <input id="rpd-search-input" type="text" value="${escapeHtml(searchQuery)}" placeholder="Tìm Key # hoặc 4 ký tự cuối...">
          <select id="rpd-filter-select">
            <option value="all"${filterMode === "all" ? " selected" : ""}>Tất cả trạng thái</option>
            <option value="manual_locked"${filterMode === "manual_locked" ? " selected" : ""}>🔒 Tự khóa thủ công</option>
            <option value="exhausted"${filterMode === "exhausted" ? " selected" : ""}>🔴 Đang bị khóa / Hết RPD</option>
            <option value="warn"${filterMode === "warn" ? " selected" : ""}>🟡 Cảnh báo 429 / Cooldown</option>
            <option value="available"${filterMode === "available" ? " selected" : ""}>🟢 Còn RPD</option>
            <option value="used"${filterMode === "used" ? " selected" : ""}>Đã gọi &ge; 1 lượt</option>
          </select>
        </div>
        <div class="rpd-modal-actions">
          <button type="button" id="btn-rpd-refresh" class="btn btn-sm" ${busyOp ? "disabled" : ""}>🔄 Làm mới</button>
          ${probeExhaustedBtn}
          ${unlockBulkBtn}
        </div>
      </div>
      ${tableHtml}
    `;

    body.querySelectorAll("button[data-rpd-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        selectedModel = btn.dataset.rpdTab;
        renderContent();
      });
    });
    body.querySelectorAll("[data-drill-model]").forEach((el) => {
      el.addEventListener("click", () => {
        selectedModel = el.dataset.drillModel;
        renderContent();
      });
    });
    const searchEl = $("rpd-search-input");
    if (searchEl) {
      searchEl.addEventListener("input", () => {
        searchQuery = searchEl.value;
        const pos = searchEl.selectionStart || searchQuery.length;
        renderContent();
        const nextInput = $("rpd-search-input");
        if (nextInput) {
          nextInput.focus();
          nextInput.setSelectionRange(pos, pos);
        }
      });
    }
    const filterEl = $("rpd-filter-select");
    if (filterEl) {
      filterEl.addEventListener("change", () => {
        filterMode = filterEl.value;
        renderContent();
      });
    }
    const refreshBtn = $("btn-rpd-refresh");
    if (refreshBtn) {
      refreshBtn.addEventListener("click", () => refreshData());
    }
    const resetAntiSweepBtn = $("btn-rpd-reset-anti-sweep");
    if (resetAntiSweepBtn) {
      resetAntiSweepBtn.addEventListener("click", async () => {
        busyOp = true;
        renderContent();
        try {
          const resp = await api("/api/rpd/reset-anti-sweep", { method: "POST", body: JSON.stringify({}) });
          if (resp && resp.details) {
            rpdData = resp.details;
          } else {
            await refreshData();
          }
          probeBanner = { ok: true, msg: "Đã mở lại cầu dao Anti-Sweep. Hãy đảm bảo api_keys.txt chỉ giữ các key khỏe chính chủ." };
        } catch (err) {
          probeBanner = { ok: false, msg: `Không thể mở lại cầu dao: ${err.message || err}` };
        } finally {
          busyOp = false;
          renderContent();
        }
      });
    }
    const unlockBulk = $("btn-rpd-unlock-bulk");
    if (unlockBulk) {
      unlockBulk.addEventListener("click", async () => {
        const targetScope = selectedModel === "ALL" ? "tất cả model" : `model ${selectedModel}`;
        const disNote =
          disabledKeys.length > 0 || manualLockedKeys.length > 0 || manualLockedPairs.length > 0
            ? "\n(Các key bị Google vô hiệu hóa và các mục bạn tự khóa thủ công vẫn được giữ khóa an toàn.)"
            : "";
        if (!window.confirm(`Mở khóa trạng thái hết RPD/cooldown cho ${targetScope}?${disNote}`)) return;
        await doUnlock(null, selectedModel === "ALL" ? null : selectedModel);
      });
    }
    const unlockManualAllBtn = $("btn-rpd-unlock-manual-all");
    if (unlockManualAllBtn) {
      unlockManualAllBtn.addEventListener("click", async () => {
        if (
          !window.confirm(
            "Mở khóa lại TOÀN BỘ các key và model mà bạn đã tự khóa thủ công?\nSau khi mở, hệ thống sẽ được phép gọi các key này trở lại."
          )
        ) {
          return;
        }
        await doUnlock(null, null, { includeManual: true });
      });
    }
    const probeExhBtn = $("btn-rpd-probe-exh");
    if (probeExhBtn && selModelInfo) {
      probeExhBtn.addEventListener("click", async () => {
        const targets = keys.filter((kRow) => {
          const cell = kRow.models[selectedModel] || {};
          return cell.exhausted && cell.status !== "invalid_key" && cell.status !== "manual_locked" && !cell.manual_locked;
        });
        if (!targets.length) return;
        if (
          !window.confirm(
            `Sẽ gửi lần lượt ${targets.length} request nhỏ để kiểm tra các key đang bị khóa của ${selectedModel}.\n` +
            `- Key nào thật sự hết RPD -> Google trả 429 (không tốn thêm RPD).\n` +
            `- Key nào thực chất vẫn còn -> tốn 1 RPD để xác nhận và tự động mở khóa.\nTiếp tục?`
          )
        ) {
          return;
        }
        busyOp = true;
        let okCount = 0;
        let failCount = 0;
        for (let i = 0; i < targets.length; i += 1) {
          const kRow = targets[i];
          probeBanner = {
            tone: "warn",
            title: `Đang kiểm tra (${i + 1}/${targets.length})`,
            message: `Đang test ${kRow.key_label} trên ${selectedModel}...`,
          };
          renderContent();
          try {
            const res = await api("/api/rpd/probe", {
              method: "POST",
              body: JSON.stringify({ key_id: kRow.key_id, model: selectedModel }),
            });
            if (res.details) rpdData = { ...rpdData, ...res.details };
            if (res.rpd_status) renderRpdStatus(res.rpd_status);
            if (res.unlocked) okCount += 1;
            else failCount += 1;
          } catch (err) {
            failCount += 1;
          }
        }
        busyOp = false;
        probeBanner = {
          tone: okCount > 0 ? "ok" : "warn",
          title: `Hoàn tất kiểm tra ${targets.length} key trên ${selectedModel}`,
          message: `${okCount} key vẫn còn RPD và đã được mở khóa; ${failCount} key vẫn bị từ chối/429.`,
        };
        renderContent();
      });
    }

    body.querySelectorAll("button[data-clear-outage-model]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const mName = btn.dataset.clearOutageModel || "";
        if (!mName) return;
        await doUnlock(null, mName);
      });
    });
    body.querySelectorAll("button[data-lock-key]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await doLock(btn.dataset.lockKey, btn.dataset.lockModel || "");
      });
    });
    body.querySelectorAll("button[data-unlock-key-all]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await doUnlock(btn.dataset.unlockKeyAll, null, { includeManual: true });
      });
    });
    body.querySelectorAll("button[data-unlock-key]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await doUnlock(btn.dataset.unlockKey, btn.dataset.unlockModel);
      });
    });
    body.querySelectorAll("button[data-probe-key]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await doProbeOne(btn.dataset.probeKey, btn.dataset.probeModel);
      });
    });
    body.scrollTop = prevBodyScroll;
    const nextTableWrap = body.querySelector(".rpd-table-wrap");
    if (nextTableWrap && prevTableScroll > 0) {
      nextTableWrap.scrollTop = prevTableScroll;
    }
  };

  const refreshData = async () => {
    busyOp = true;
    try {
      const data = await api("/api/rpd/keys");
      rpdData = data;
      if (data && data.rpd_status) {
        renderRpdStatus(data.rpd_status);
      }
    } catch (err) {
      showToast(err.message, true);
    } finally {
      busyOp = false;
      renderContent();
    }
  };

  const doLock = async (keyId, modelName) => {
    busyOp = true;
    renderContent();
    try {
      const isWholeKey = !modelName;
      const res = await api("/api/rpd/lock", {
        method: "POST",
        body: JSON.stringify({
          key_id: keyId || "",
          model: modelName || "",
          permanent: isWholeKey,
        }),
      });
      if (res.details) rpdData = { ...rpdData, ...res.details };
      if (res.rpd_status) renderRpdStatus(res.rpd_status);
      const matchedRow = (rpdData && Array.isArray(rpdData.keys) ? rpdData.keys : []).find((r) => r.key_id === keyId);
      const keyLbl = matchedRow ? matchedRow.key_label : (keyId || "Key");
      const scopeDesc = isWholeKey
        ? `TOÀN BỘ model (giữ qua reset 15:00 VN tới khi bạn bấm Mở)`
        : `riêng model ${modelName} (tới 15:00 VN)`;
      probeBanner = {
        tone: "warn",
        title: "🔒 Đã tự khóa thủ công",
        message: `Đã khóa ${keyLbl} trên ${scopeDesc}. Hệ thống sẽ không gọi key này nữa.`,
      };
      showToast(`Đã khóa thủ công ${keyLbl}.`);
    } catch (err) {
      showToast(err.message, true);
    } finally {
      busyOp = false;
      renderContent();
    }
  };

  const doUnlock = async (keyId, modelName, opts = {}) => {
    busyOp = true;
    renderContent();
    try {
      const res = await api("/api/rpd/unlock", {
        method: "POST",
        body: JSON.stringify({
          key_id: keyId || "",
          model: modelName || "",
          include_manual: Boolean(opts.includeManual),
        }),
      });
      if (res.details) rpdData = { ...rpdData, ...res.details };
      if (res.rpd_status) renderRpdStatus(res.rpd_status);
      probeBanner = {
        tone: "ok",
        title: "Đã mở khóa",
        message: `Đã xóa đánh dấu khóa/cooldown (${res.unlocked || 0} mục).`,
      };
      showToast("Đã mở khóa trạng thái RPD.");
    } catch (err) {
      showToast(err.message, true);
    } finally {
      busyOp = false;
      renderContent();
    }
  };

  const doProbeOne = async (keyId, modelName) => {
    busyOp = true;
    probeBanner = {
      tone: "warn",
      title: "Đang kiểm tra API thật...",
      message: `Đang gửi request thử tới Google cho ${modelName}...`,
    };
    renderContent();
    try {
      const res = await api("/api/rpd/probe", {
        method: "POST",
        body: JSON.stringify({ key_id: keyId, model: modelName }),
      });
      if (res.details) rpdData = { ...rpdData, ...res.details };
      if (res.rpd_status) renderRpdStatus(res.rpd_status);
      const tone = res.outcome === "available" ? "ok" : res.outcome === "exhausted_rpd" || res.outcome === "invalid_key" ? "err" : "warn";
      probeBanner = {
        tone,
        title: res.status_vi || "Kết quả kiểm tra",
        message: res.message || "",
        error: res.error || "",
      };
    } catch (err) {
      probeBanner = {
        tone: "err",
        title: "Không thể kiểm tra",
        message: err.message,
      };
    } finally {
      busyOp = false;
      renderContent();
    }
  };

  await refreshData();
}

