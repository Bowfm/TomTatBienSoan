// Điều khiển chuyển nhanh nguồn AI (Google AI Studio <-> Proxy OpenAI-Compatible),
// khóa tạm/hẹn giờ mở khóa tài khoản Proxy & Hộp thoại Cấu hình Proxy
import { formatPauseVi, store } from "./state.js";
import { $, api, escapeHtml, showToast } from "./utils.js";

let _onProxyLockChanged = null;
let _countdownTimer = null;
let _expiryRefreshInFlight = false;

export function registerProxyLockChangedHandler(fn) {
  _onProxyLockChanged = fn;
}

function _hostOfUrl(url) {
  try {
    return new URL(String(url || "")).host || String(url || "");
  } catch {
    return String(url || "");
  }
}

function _shortEndpointSummary(info) {
  const urls = Array.isArray(info?.base_urls) && info.base_urls.length > 0
    ? info.base_urls
    : (info?.base_url ? [info.base_url] : ["http://127.0.0.1:4981/openai/v1"]);
  const lockedN = Number(info?.locked_endpoint_count || 0);
  const activeN = Number(info?.active_endpoint_count ?? Math.max(0, urls.length - lockedN));
  if (urls.length <= 1) {
    return lockedN > 0 ? `${_hostOfUrl(urls[0])} (đang khóa)` : _hostOfUrl(urls[0]);
  }
  const ports = urls.map((u) => {
    try {
      const parsed = new URL(String(u));
      return parsed.port ? `:${parsed.port}` : (parsed.host || u);
    } catch {
      return _hostOfUrl(u);
    }
  });
  if (lockedN > 0) {
    return `${activeN}/${urls.length} TK mở (${lockedN} khóa)`;
  }
  return `${urls.length} tài khoản (${ports.join(", ")})`;
}

function _disabledKindVi(kind) {
  const k = String(kind || "").toLowerCase();
  if (k === "manual_locked") return "Đang khóa tạm";
  if (k === "missing_reasoning") return "Thiếu Thinking";
  if (k === "downgrade") return "Hạ cấp model";
  if (k === "session_expired") return "Hết cookie";
  if (k === "auth") return "Lỗi xác thực";
  if (k === "connection") return "Mất kết nối";
  return k || "Tạm cách ly";
}

function _toLocalDatetimeInputValue(dateObj) {
  if (!(dateObj instanceof Date) || Number.isNaN(dateObj.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  return (
    `${dateObj.getFullYear()}-${pad(dateObj.getMonth() + 1)}-${pad(dateObj.getDate())}`
    + `T${pad(dateObj.getHours())}:${pad(dateObj.getMinutes())}`
  );
}

function _formatUnlockAtShort(epochSec) {
  const ep = Number(epochSec || 0);
  if (!Number.isFinite(ep) || ep <= 0) return "";
  const target = new Date(ep * 1000);
  if (Number.isNaN(target.getTime())) return "";
  const now = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  const hhmm = `${pad(target.getHours())}:${pad(target.getMinutes())}`;
  const startToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startTarget = new Date(target.getFullYear(), target.getMonth(), target.getDate()).getTime();
  const diffDays = Math.round((startTarget - startToday) / 86400000);
  if (diffDays === 0) return hhmm;
  if (diffDays === 1) return `${hhmm} mai`;
  return `${hhmm} ${pad(target.getDate())}/${pad(target.getMonth() + 1)}`;
}

function _formatUnlockAtFull(epochSec) {
  const ep = Number(epochSec || 0);
  if (!Number.isFinite(ep) || ep <= 0) return "";
  const target = new Date(ep * 1000);
  if (Number.isNaN(target.getTime())) return "";
  const now = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  const hhmm = `${pad(target.getHours())}:${pad(target.getMinutes())}`;
  const startToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startTarget = new Date(target.getFullYear(), target.getMonth(), target.getDate()).getTime();
  const diffDays = Math.round((startTarget - startToday) / 86400000);
  if (diffDays === 0) return `${hhmm} hôm nay`;
  if (diffDays === 1) return `${hhmm} ngày mai`;
  return `${hhmm} ngày ${pad(target.getDate())}/${pad(target.getMonth() + 1)}`;
}

function _formatLockPillSuffix(ep) {
  const ue = Number(ep?.unlock_at_epoch || 0);
  if (ue > 0) {
    const remS = Math.max(0, ue - Date.now() / 1000);
    const whenShort = _formatUnlockAtShort(ue);
    if (remS <= 0) return "đang mở khóa...";
    return `mở ${whenShort} · còn ${formatPauseVi(remS)}`;
  }
  return "đang khóa";
}

function _stopCountdownTimer() {
  if (_countdownTimer) {
    clearInterval(_countdownTimer);
    _countdownTimer = null;
  }
}

async function _syncAfterLockExpiry() {
  if (_expiryRefreshInFlight) return;
  _expiryRefreshInFlight = true;
  try {
    const prevLocked = new Map(
      (store.PROXY_ENDPOINTS || [])
        .filter((e) => e && e.manual_locked && e.base_url)
        .map((e) => [e.base_url, e.short_label || _hostOfUrl(e.base_url)])
    );
    const data = await api("/api/provider/status");
    if (data.provider_info) store.PROVIDER_INFO = data.provider_info;
    if (Array.isArray(data.live_endpoints)) store.PROXY_ENDPOINTS = data.live_endpoints;
    syncProviderBarUI(store.LLM_PROVIDER, store.PROVIDER_INFO, store.PROXY_PROBE);
    _renderProxyModalAccountsList();
    if (typeof _onProxyLockChanged === "function") {
      _onProxyLockChanged({
        pool_scaling: data.pool_scaling,
        provider_info: data.provider_info,
        live_endpoints: data.live_endpoints,
      });
    }
    const newlyOpened = [];
    for (const ep of (store.PROXY_ENDPOINTS || [])) {
      if (ep && ep.base_url && prevLocked.has(ep.base_url) && !ep.manual_locked) {
        newlyOpened.push(prevLocked.get(ep.base_url));
      }
    }
    if (newlyOpened.length > 0) {
      showToast(`🔓 Đã tự động mở khóa theo giờ hẹn: ${newlyOpened.join(", ")}.`);
    }
  } catch (err) {
    console.warn("Lỗi đồng bộ sau khi hết giờ hẹn khóa Proxy:", err);
  } finally {
    _expiryRefreshInFlight = false;
  }
}

function _syncProxyLockCountdownTimer() {
  const list = Array.isArray(store.PROXY_ENDPOINTS) ? store.PROXY_ENDPOINTS : [];
  const hasTimedLock =
    store.LLM_PROVIDER === "openai_compat" &&
    list.some((ep) => ep && ep.manual_locked && Number(ep.unlock_at_epoch || 0) > 0);
  if (!hasTimedLock) {
    _stopCountdownTimer();
    return;
  }
  if (_countdownTimer) return;
  _countdownTimer = setInterval(() => {
    const curList = Array.isArray(store.PROXY_ENDPOINTS) ? store.PROXY_ENDPOINTS : [];
    const nowSec = Date.now() / 1000;
    let anyTimed = false;
    let anyExpired = false;
    for (const ep of curList) {
      if (!ep || !ep.manual_locked) continue;
      const ue = Number(ep.unlock_at_epoch || 0);
      if (ue > 0) {
        anyTimed = true;
        if (ue <= nowSec) anyExpired = true;
      }
    }
    if (!anyTimed || store.LLM_PROVIDER !== "openai_compat") {
      _stopCountdownTimer();
      return;
    }
    if (anyExpired) {
      _syncAfterLockExpiry();
      return;
    }
    renderProxyLiveAccounts(curList, { skipTimerSync: true });
    _renderProxyModalAccountsList();
  }, 5000);
}

function _applyProxyLockMutationResponse(res) {
  if (!res) return;
  if (res.provider_info) {
    store.PROVIDER_INFO = res.provider_info;
  }
  if (Array.isArray(res.live_endpoints)) {
    store.PROXY_ENDPOINTS = res.live_endpoints;
  }
  if (res.allowed_workers != null) {
    store.ALLOWED_WORKERS = Number(res.allowed_workers);
  }
  // Cập nhật lại probe snapshot cục bộ để thanh sức khỏe phản ánh ngay số TK khóa mà không cần ping lại
  if (store.PROXY_PROBE && Array.isArray(store.PROXY_ENDPOINTS)) {
    const epByUrl = new Map(store.PROXY_ENDPOINTS.map((e) => [e.base_url, e]));
    const nextProbeEps = (store.PROXY_PROBE.endpoints || []).map((pe) => {
      const live = epByUrl.get(pe.base_url);
      if (!live) return pe;
      if (live.manual_locked) {
        return {
          ...pe,
          ok: false,
          skipped: true,
          manual_locked: true,
          unlock_at: live.unlock_at || "",
          unlock_at_epoch: live.unlock_at_epoch ?? null,
          unlock_at_vi: live.unlock_at_vi || "",
          lock_note: live.lock_note || "",
          disabled_reason: live.disabled_reason || "",
        };
      }
      if (pe.manual_locked && !live.manual_locked) {
        return {
          ...pe,
          manual_locked: false,
          skipped: false,
        };
      }
      return pe;
    });
    const activeEps = nextProbeEps.filter((e) => !e.manual_locked);
    const healthyEps = activeEps.filter((e) => e.ok);
    const lockedCount = nextProbeEps.length - activeEps.length;
    const allLocked = nextProbeEps.length > 0 && activeEps.length === 0;
    store.PROXY_PROBE = {
      ...store.PROXY_PROBE,
      endpoints: nextProbeEps,
      active_endpoints: activeEps.length,
      locked_endpoints: lockedCount,
      healthy_endpoints: healthyEps.length,
      total_endpoints: nextProbeEps.length,
      all_locked: allLocked,
      ok: !allLocked && healthyEps.length > 0,
      all_ok: !allLocked && activeEps.length > 0 && healthyEps.length === activeEps.length,
      earliest_unlock: res.provider_info?.earliest_unlock ?? store.PROXY_PROBE.earliest_unlock ?? null,
    };
  }
  syncProviderBarUI(store.LLM_PROVIDER, store.PROVIDER_INFO, store.PROXY_PROBE);
  _renderProxyModalAccountsList();
  if ($("proxy-config-modal") && !$("proxy-config-modal").classList.contains("hidden")) {
    _renderProxyModalProbe(store.PROXY_PROBE);
  }
  if (typeof _onProxyLockChanged === "function") {
    _onProxyLockChanged(res);
  }
}

export function renderProxyLiveAccounts(endpoints = null, opts = {}) {
  const box = $("proxy-live-accounts");
  if (!box) return;
  const list = Array.isArray(endpoints) ? endpoints : (store.PROXY_ENDPOINTS || []);
  if (!list.length || store.LLM_PROVIDER !== "openai_compat") {
    box.innerHTML = "";
    box.classList.add("hidden");
    _stopCountdownTimer();
    return;
  }
  box.classList.remove("hidden");
  if (box.dataset.proxyLockBound !== "1") {
    box.dataset.proxyLockBound = "1";
    box.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-proxy-url]");
      if (btn && btn.dataset.proxyUrl) {
        openProxyLockModal(btn.dataset.proxyUrl);
      }
    });
  }
  box.innerHTML = list
    .map((ep, i) => {
      const urlAttr = escapeHtml(ep.base_url || "");
      const tag = ep.short_label || `TK#${i + 1} :${_hostOfUrl(ep.base_url)}`;
      if (ep.manual_locked) {
        const suffix = _formatLockPillSuffix(ep);
        const noteTip = ep.lock_note ? ` · Ghi chú: ${ep.lock_note}` : "";
        if (ep.active_stem) {
          const tip = `${tag} (${ep.base_url || ""}) — Đang hoàn tất nốt ${ep.active_stem}.docx rồi khóa tạm (${suffix}${noteTip}) · Bấm để sửa giờ hẹn hoặc mở khóa ngay`;
          return `<button type="button" class="rpd-pill rpd-locked-draining proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">⏳🔒 ${escapeHtml(tag)} → ${escapeHtml(ep.active_stem)}.docx (sắp khóa)</button>`;
        }
        const tip = `${tag} (${ep.base_url || ""}) — ${ep.disabled_reason || `Đang khóa tạm (${suffix})`}${noteTip} · Bấm để sửa giờ hẹn hoặc mở khóa ngay`;
        return `<button type="button" class="rpd-pill rpd-locked proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">🔒 ${escapeHtml(tag)} (${escapeHtml(suffix)})</button>`;
      }
      if (ep.active_stem) {
        const stp = ep.active_step ? ` · ${ep.active_step}` : "";
        const mod = ep.active_model ? ` · ${ep.active_model}` : "";
        const tip = `${tag} (${ep.base_url || ""}) — Đang xử lý ${ep.active_stem}.docx${stp}${mod} · Bấm để khóa tạm sau lượt này`;
        return `<button type="button" class="rpd-pill rpd-active proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">⚡ ${escapeHtml(tag)} → ${escapeHtml(ep.active_stem)}.docx</button>`;
      }
      if (ep.disabled && ep.fully_disabled === false) {
        const why = _disabledKindVi(ep.disabled_kind);
        const disMods = Array.isArray(ep.disabled_models) && ep.disabled_models.length
          ? ` (${ep.disabled_models.join(", ")})`
          : "";
        const tip = `${tag} (${ep.base_url || ""}) — Đã chuyển sang model dự phòng vì ${why}${disMods}: ${ep.disabled_reason || ""} · Bấm để khóa tạm tài khoản này`;
        return `<button type="button" class="rpd-pill rpd-warn proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">⚠️ ${escapeHtml(tag)} (dự phòng)</button>`;
      }
      if (ep.disabled) {
        const why = _disabledKindVi(ep.disabled_kind);
        const tip = `${tag} (${ep.base_url || ""}) — Đang bị cách ly: ${ep.disabled_reason || why} · Bấm để khóa tạm / hẹn giờ mở khóa`;
        return `<button type="button" class="rpd-pill rpd-exhausted proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">⛔ ${escapeHtml(tag)}: ${escapeHtml(why)}</button>`;
      }
      const cdRem = Number(ep.cooldown_remaining_s || 0);
      if (cdRem > 0) {
        const sec = Math.ceil(cdRem);
        const tip = `${tag} (${ep.base_url || ""}) — Đang hạ nhiệt giới hạn tốc độ Google Web (còn ${sec}s) · Bấm để khóa tạm`;
        return `<button type="button" class="rpd-pill rpd-warn proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">⏳ ${escapeHtml(tag)} (hạ nhiệt ${sec}s)</button>`;
      }
      const tip = `${tag} (${ep.base_url || ""}) — Sẵn sàng (đang rảnh) · Bấm để khóa tạm / hẹn giờ mở khóa`;
      return `<button type="button" class="rpd-pill rpd-ok proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">✓ ${escapeHtml(tag)} (rảnh)</button>`;
    })
    .join("");
  if (!opts.skipTimerSync) {
    _syncProxyLockCountdownTimer();
  }
}

export function syncProviderBarUI(provider, provInfo = null, probe = null) {
  const effProv = provider === "openai_compat" ? "openai_compat" : "gemini";
  const isProxy = effProv === "openai_compat";

  const btnGem = $("btn-provider-gemini");
  const btnProxy = $("btn-provider-proxy");
  if (btnGem) btnGem.classList.toggle("is-active", !isProxy);
  if (btnProxy) btnProxy.classList.toggle("is-active", isProxy);

  const secGem = $("rpd-gemini-section");
  const secProxy = $("rpd-proxy-section");
  if (secGem) secGem.classList.toggle("hidden", isProxy);
  if (secProxy) secProxy.classList.toggle("hidden", !isProxy);

  const memBtn = $("btn-memory-modal");
  if (memBtn) {
    memBtn.title = isProxy
      ? "Xem kho bài tự học, đúc kết sổ tay quy tắc (Proxy Web) và thống kê tự học file nghi hủy"
      : "Xem kho bài tự học, đúc kết sổ tay quy tắc (Flash-Lite, 0 RPD model chính) và thống kê tự học file nghi hủy";
  }

  if (isProxy) {
    const info = provInfo || store.PROVIDER_INFO || {};
    const urls = Array.isArray(info.base_urls) && info.base_urls.length > 0
      ? info.base_urls
      : (info.base_url ? [info.base_url] : []);
    const pill = $("proxy-status-pill");
    if (pill) {
      const m = info.primary_model || "gemini-pro";
      const epSummary = _shortEndpointSummary(info);
      const paceUnit = urls.length > 1 ? "/tk" : "";
      const pace = info.min_interval_s != null ? ` · giãn ${info.min_interval_s}s${paceUnit}` : "";
      pill.textContent = `🔌 ${m} @ ${epSummary}${pace}`;
      pill.title = `Endpoint (${urls.length || 1}): ${urls.join(" | ")} · Model: ${m} · Luồng tối đa: ${info.max_workers || 1}`;
    }
    const strictBadge = $("proxy-strict-badge");
    if (strictBadge) {
      strictBadge.classList.toggle("hidden", !info.strict_model);
    }
    const thinkingBadge = $("proxy-thinking-badge");
    if (thinkingBadge) {
      thinkingBadge.classList.toggle("hidden", !info.require_reasoning);
    }
    const retryBadge = $("proxy-retry-badge");
    if (retryBadge) {
      retryBadge.classList.toggle("hidden", !info.retry_until_draft);
    }
    _renderProxyHealthPill(probe || store.PROXY_PROBE);
    renderProxyLiveAccounts(store.PROXY_ENDPOINTS);
  } else {
    _stopCountdownTimer();
  }
}

function _renderProxyHealthPill(probe) {
  const el = $("proxy-health-pill");
  if (!el) return;
  el.classList.remove("rpd-ok", "rpd-active", "rpd-warn", "rpd-exhausted", "rpd-locked");
  if (!probe) {
    const liveList = Array.isArray(store.PROXY_ENDPOINTS) ? store.PROXY_ENDPOINTS : [];
    const lockedCount = liveList.filter((e) => e && e.manual_locked).length;
    if (liveList.length > 0 && lockedCount === liveList.length) {
      el.classList.add("rpd-locked");
      el.textContent = `🔒 Đang khóa ${lockedCount}/${liveList.length} tk`;
      el.title = "Tất cả tài khoản Proxy đang bị khóa tạm. Bấm vào thẻ TK# để mở khóa hoặc sửa hẹn giờ.";
      return;
    }
    el.classList.add("rpd-ok");
    el.textContent = "Chưa kiểm tra";
    el.title = "Bấm 'Kiểm tra Proxy' để kiểm tra kết nối tới gemini-web-to-api";
    return;
  }
  const eps = Array.isArray(probe.endpoints) ? probe.endpoints : [];
  const totalEp = Number(probe.total_endpoints || eps.length || 1);
  const lockedEp = Number(probe.locked_endpoints ?? eps.filter((e) => e && e.manual_locked).length);
  const activeEp = Number(probe.active_endpoints ?? Math.max(0, totalEp - lockedEp));
  const healthyEp = Number(probe.healthy_endpoints ?? (probe.ok ? activeEp : 0));
  const epDetailLines = eps.map((e) => {
    const lbl = e.label || _hostOfUrl(e.base_url);
    if (e.manual_locked) {
      const whenTxt = e.unlock_at_vi ? ` (mở lúc ${e.unlock_at_vi})` : " (tới khi tự mở)";
      return `🔒 ${lbl}: Đang khóa tạm${whenTxt}`;
    }
    if (e.ok) {
      const ms = e.latency_ms != null ? `${e.latency_ms}ms` : "";
      return `✓ ${lbl}: ${(e.remote_models || []).length} model${ms ? ` (${ms})` : ""}`;
    }
    return `✗ ${lbl}: ${e.error || "Lỗi kết nối"}`;
  });

  if (probe.all_locked || (totalEp > 0 && activeEp === 0)) {
    el.classList.add("rpd-locked");
    const ear = probe.earliest_unlock;
    const earNote = ear && ear.unlock_at_vi ? ` · mở ${ear.unlock_at_vi}` : "";
    el.textContent = `🔒 Đang khóa ${totalEp}/${totalEp} tk${earNote}`;
    el.title = epDetailLines.join("\n") || probe.error || "Tất cả tài khoản Proxy đang bị khóa tạm";
    return;
  }

  const lockTag = lockedEp > 0 ? ` · ${lockedEp} khóa` : "";
  if (probe.ok) {
    const nModels = Array.isArray(probe.remote_models) ? probe.remote_models.length : 0;
    const ms = probe.latency_ms != null ? ` · ${probe.latency_ms}ms` : "";
    if (activeEp > 1 && healthyEp < activeEp) {
      el.classList.add("rpd-warn");
      el.textContent = `⚠️ Online ${healthyEp}/${activeEp} tk (${activeEp - healthyEp} lỗi${lockTag})`;
      el.title = epDetailLines.join("\n") || probe.partial_warning || "";
    } else if (probe.model_matched === false) {
      el.classList.add("rpd-warn");
      el.textContent = totalEp > 1
        ? `⚠️ Online ${healthyEp}/${activeEp} tk (lệch model${lockTag})`
        : `⚠️ Online (${nModels} model${ms} · lệch tên model)`;
      el.title = (epDetailLines.length ? epDetailLines.join("\n") + "\n" : "")
        + `Proxy trả về: ${(probe.remote_models || []).join(", ")}. Hãy mở 'Cấu hình Proxy' để chọn đúng tên model.`;
    } else {
      el.classList.add("rpd-active");
      el.textContent = totalEp > 1
        ? `✓ Online ${healthyEp}/${activeEp} tk${lockTag} (${nModels} model${ms})`
        : `✓ Online (${nModels} model${ms})`;
      el.title = epDetailLines.length
        ? epDetailLines.join("\n")
        : `Model khả dụng trên Proxy: ${(probe.remote_models || []).join(", ")}`;
    }
  } else {
    el.classList.add("rpd-exhausted");
    if (totalEp > 1) {
      el.textContent = `✗ Offline 0/${activeEp} tk${lockTag}`;
    } else {
      el.textContent = probe.reachable ? "✗ Lỗi phiên / Cookie" : "✗ Chưa kết nối";
    }
    el.title = epDetailLines.length ? epDetailLines.join("\n") : (probe.error || "Không kết nối được tới máy chủ Proxy");
  }
}

export async function probeProxyStatus(silent = false) {
  const btn = $("btn-proxy-probe");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ Đang kiểm tra...";
  }
  try {
    const data = await api("/api/provider/status?check_proxy=1");
    store.PROXY_PROBE = data.probe || null;
    if (data.provider_info) {
      store.PROVIDER_INFO = data.provider_info;
    }
    if (Array.isArray(data.live_endpoints)) {
      store.PROXY_ENDPOINTS = data.live_endpoints;
    }
    syncProviderBarUI(store.LLM_PROVIDER, store.PROVIDER_INFO, store.PROXY_PROBE);
    _renderProxyModalAccountsList();
    if (!silent && data.probe) {
      if (data.probe.all_locked) {
        showToast(data.probe.error || "Tất cả tài khoản Proxy đang bị khóa tạm.", "warn");
      } else if (data.probe.ok) {
        const listStr = (data.probe.remote_models || []).join(", ");
        const lockedN = Number(data.probe.locked_endpoints || 0);
        const lockNote = lockedN > 0 ? ` (bỏ qua ${lockedN} TK đang khóa)` : "";
        if (data.probe.model_matched === false) {
          showToast(
            `Proxy đã kết nối${lockNote} nhưng model '${data.probe.configured_model}' chưa khớp danh sách (${listStr}). Hãy mở Cấu hình Proxy để chọn đúng tên.`,
            "warn"
          );
        } else {
          showToast(`Kết nối Proxy thành công${lockNote} (${data.probe.latency_ms}ms): ${listStr}`);
        }
      } else {
        showToast(data.probe.error || "Không kết nối được tới Proxy.", "error");
      }
    }
    return data;
  } catch (err) {
    if (!silent) showToast(`Lỗi kiểm tra Proxy: ${err.message}`, "error");
    return null;
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "🔄 Kiểm tra Proxy";
    }
  }
}

export async function switchLLMProvider(targetProvider, onAfterSwitch = null) {
  const norm = targetProvider === "openai_compat" ? "openai_compat" : "gemini";
  if (norm === store.LLM_PROVIDER) {
    if (norm === "openai_compat") {
      await probeProxyStatus(false);
    }
    return;
  }
  const btnGem = $("btn-provider-gemini");
  const btnProxy = $("btn-provider-proxy");
  if (btnGem) btnGem.disabled = true;
  if (btnProxy) btnProxy.disabled = true;
  try {
    const res = await api("/api/provider/config", {
      method: "POST",
      body: JSON.stringify({
        provider: norm,
        probe: norm === "openai_compat",
      }),
    });
    store.LLM_PROVIDER = res.llm_provider || norm;
    store.PROVIDER_INFO = res.provider_info || null;
    store.PROXY_PROBE = res.probe || null;
    if (Array.isArray(res.live_endpoints)) {
      store.PROXY_ENDPOINTS = res.live_endpoints;
    }
    syncProviderBarUI(store.LLM_PROVIDER, store.PROVIDER_INFO, store.PROXY_PROBE);

    if (typeof onAfterSwitch === "function") {
      await onAfterSwitch();
    }

    if (norm === "openai_compat") {
      if (res.probe && res.probe.all_locked) {
        showToast(`Đã chuyển sang Proxy. ${res.probe.error || "Tất cả tài khoản Proxy đang bị khóa tạm."}`, "warn");
      } else if (res.probe && res.probe.ok) {
        const ms = res.probe.latency_ms != null ? ` (${res.probe.latency_ms}ms)` : "";
        if (res.probe.model_matched === false) {
          showToast(
            `Đã chuyển sang Proxy${ms}. Lưu ý: model '${res.probe.configured_model}' chưa có trong ${(res.probe.remote_models || []).join(", ")} — hãy mở ⚙️ Cấu hình Proxy.`,
            "warn"
          );
        } else {
          showToast(`Đã chuyển sang Proxy (${res.provider_info?.primary_model || ""})${ms}.`);
        }
      } else {
        showToast(
          `Đã chuyển sang chế độ Proxy. ${res.probe?.error || "Hãy chắc chắn gemini-web-to-api đang chạy."}`,
          "warn"
        );
      }
    } else {
      const kCount = Number(res.gemini_key_count || 0);
      showToast(
        kCount > 0
          ? `Đã chuyển về Google AI Studio (${kCount} API keys).`
          : "Đã chuyển về Google AI Studio (chưa phát hiện API key trong api_keys.txt).",
        kCount > 0 ? false : "warn"
      );
    }
  } catch (err) {
    showToast(`Không thể đổi nguồn AI: ${err.message}`, "error");
    syncProviderBarUI(store.LLM_PROVIDER, store.PROVIDER_INFO, store.PROXY_PROBE);
  } finally {
    if (btnGem) btnGem.disabled = false;
    if (btnProxy) btnProxy.disabled = false;
  }
}

function _ensureProxyLockModalDom() {
  let modal = $("proxy-lock-modal");
  if (modal) return modal;

  modal = document.createElement("div");
  modal.id = "proxy-lock-modal";
  modal.className = "modal hidden";
  modal.style.zIndex = "65";
  modal.innerHTML = `
    <div class="modal-backdrop" id="proxy-lock-close-bg"></div>
    <div class="modal-box" style="width:min(480px,94vw)">
      <div class="modal-header">
        <h3 id="proxy-lock-modal-title">🔒 Khóa tạm tài khoản Proxy</h3>
        <button id="btn-close-proxy-lock-modal" type="button" class="btn btn-sm">Đóng</button>
      </div>
      <div class="modal-body">
        <div id="proxy-lock-account-info" class="proxy-lock-account-info"></div>
        <div id="proxy-lock-in-flight-note" class="proxy-lock-notice hidden"></div>
        <div class="proxy-lock-mode-group" role="radiogroup" aria-label="Chế độ khóa tạm tài khoản">
          <label class="proxy-lock-mode-opt">
            <input type="radio" name="proxy-lock-mode" id="rad-proxy-lock-manual" value="manual" checked>
            <span>
              <strong>🔒 Khóa tới khi tự mở</strong>
              <small>Không gửi request tới tài khoản này cho tới khi bạn bấm mở khóa lại.</small>
            </span>
          </label>
          <label class="proxy-lock-mode-opt">
            <input type="radio" name="proxy-lock-mode" id="rad-proxy-lock-schedule" value="schedule">
            <span>
              <strong>⏰ Hẹn giờ tự động mở khóa</strong>
              <small>Nhập đúng mốc giờ Google Web báo reset usage limit — tới giờ hệ thống tự mở lại.</small>
            </span>
          </label>
        </div>
        <div id="proxy-lock-schedule-box" class="proxy-lock-schedule-box hidden">
          <div class="proxy-lock-presets">
            <span class="proxy-lock-presets-lbl">Chọn nhanh:</span>
            <button type="button" class="btn btn-sm proxy-preset-btn" data-preset-hours="1">+1 giờ</button>
            <button type="button" class="btn btn-sm proxy-preset-btn" data-preset-hours="3">+3 giờ</button>
            <button type="button" class="btn btn-sm proxy-preset-btn" data-preset-hours="5">+5 giờ</button>
            <button type="button" class="btn btn-sm proxy-preset-btn" data-preset-hours="12">+12 giờ</button>
            <button type="button" class="btn btn-sm proxy-preset-btn" data-preset-hours="24">+24 giờ</button>
          </div>
          <label class="proxy-field" style="margin-top:8px">
            <span>Mốc ngày &amp; giờ tự động mở khóa (giờ máy cục bộ)</span>
            <input id="inp-proxy-lock-unlock-at" type="datetime-local">
          </label>
          <div id="proxy-lock-schedule-preview" class="proxy-lock-preview"></div>
        </div>
        <label class="proxy-field" style="margin-top:10px">
          <span>Ghi chú (tùy chọn)</span>
          <input id="inp-proxy-lock-note" type="text" maxlength="200" placeholder="vd: Hết limit Pro Google Web đến 22:30">
        </label>
        <div class="proxy-modal-footer">
          <button id="btn-proxy-lock-unlock-now" type="button" class="btn btn-proxy-unlock hidden">🔓 Mở khóa ngay</button>
          <div style="display:flex;gap:8px;margin-left:auto">
            <button id="btn-proxy-lock-cancel" type="button" class="btn">Hủy</button>
            <button id="btn-proxy-lock-submit" type="button" class="btn btn-primary">🔒 Khóa tài khoản</button>
          </div>
        </div>
      </div>
    </div>
  `;
  document.body.appendChild(modal);

  const close = () => modal.classList.add("hidden");
  $("btn-close-proxy-lock-modal").addEventListener("click", close);
  $("proxy-lock-close-bg").addEventListener("click", close);
  $("btn-proxy-lock-cancel").addEventListener("click", close);
  return modal;
}

export function openProxyLockModal(baseUrl) {
  const normUrl = String(baseUrl || "").trim().replace(/\/+$/, "");
  if (!normUrl) return;
  const list = Array.isArray(store.PROXY_ENDPOINTS) ? store.PROXY_ENDPOINTS : [];
  const ep = list.find((e) => e && e.base_url === normUrl) || {
    base_url: normUrl,
    short_label: _hostOfUrl(normUrl),
    label: `Proxy (${_hostOfUrl(normUrl)})`,
    manual_locked: false,
  };

  const modal = _ensureProxyLockModalDom();
  const isLocked = Boolean(ep.manual_locked);
  const tag = ep.short_label || ep.label || normUrl;

  if ($("proxy-lock-modal-title")) {
    $("proxy-lock-modal-title").textContent = isLocked
      ? `🔒 Quản lý khóa tạm — ${tag}`
      : `🔒 Khóa tạm tài khoản — ${tag}`;
  }

  const infoBox = $("proxy-lock-account-info");
  if (infoBox) {
    let statusLine = "✓ Đang mở (sẵn sàng)";
    if (isLocked) {
      const since = ep.locked_at ? ` từ ${ep.locked_at.replace("T", " ").slice(0, 16)}` : "";
      const when = ep.unlock_at_epoch
        ? ` · tự mở lúc ${_formatUnlockAtFull(ep.unlock_at_epoch)}`
        : " · tới khi tự mở";
      statusLine = `🔒 Đang khóa tạm${since}${when}`;
    } else if (ep.active_stem) {
      statusLine = `⚡ Đang xử lý ${ep.active_stem}.docx${ep.active_step ? ` (${ep.active_step})` : ""}`;
    } else if (ep.disabled) {
      statusLine = `⛔ ${_disabledKindVi(ep.disabled_kind)}${ep.disabled_reason ? ` — ${ep.disabled_reason}` : ""}`;
    }
    infoBox.innerHTML = `
      <div><strong>${escapeHtml(tag)}</strong> <code style="font-size:11.5px;color:#475569">${escapeHtml(normUrl)}</code></div>
      <div class="proxy-lock-status-line">${escapeHtml(statusLine)}</div>
    `;
  }

  const inFlightBox = $("proxy-lock-in-flight-note");
  if (inFlightBox) {
    if (ep.active_stem) {
      inFlightBox.textContent =
        `ℹ️ Tài khoản đang chạy dở ${ep.active_stem}.docx. Khi khóa tạm, hệ thống sẽ cho hoàn tất nốt lượt gọi hiện tại rồi ngừng giao thêm việc mới (số luồng song song tự động co lại).`;
      inFlightBox.classList.remove("hidden");
    } else {
      inFlightBox.classList.add("hidden");
      inFlightBox.textContent = "";
    }
  }

  const radManual = $("rad-proxy-lock-manual");
  const radSchedule = $("rad-proxy-lock-schedule");
  const schedBox = $("proxy-lock-schedule-box");
  const inpUnlockAt = $("inp-proxy-lock-unlock-at");
  const previewEl = $("proxy-lock-schedule-preview");
  const inpNote = $("inp-proxy-lock-note");
  const btnUnlockNow = $("btn-proxy-lock-unlock-now");
  const btnSubmit = $("btn-proxy-lock-submit");

  const hasExistingSched = isLocked && Number(ep.unlock_at_epoch || 0) > Date.now() / 1000;
  if (radManual) radManual.checked = !hasExistingSched;
  if (radSchedule) radSchedule.checked = hasExistingSched;
  if (inpUnlockAt) {
    if (hasExistingSched) {
      inpUnlockAt.value = _toLocalDatetimeInputValue(new Date(Number(ep.unlock_at_epoch) * 1000));
    } else {
      inpUnlockAt.value = _toLocalDatetimeInputValue(new Date(Date.now() + 5 * 3600 * 1000));
    }
  }
  if (inpNote) {
    inpNote.value = isLocked ? (ep.lock_note || "") : "";
  }
  if (btnUnlockNow) {
    btnUnlockNow.classList.toggle("hidden", !isLocked);
  }
  if (btnSubmit) {
    btnSubmit.textContent = isLocked ? "💾 Lưu cài đặt khóa" : "🔒 Khóa tài khoản";
  }

  const updatePreview = () => {
    const isSched = Boolean(radSchedule && radSchedule.checked);
    if (schedBox) schedBox.classList.toggle("hidden", !isSched);
    if (!previewEl) return;
    if (!isSched) {
      previewEl.textContent = "";
      previewEl.classList.remove("is-err");
      return;
    }
    const raw = (inpUnlockAt?.value || "").trim();
    if (!raw) {
      previewEl.textContent = "Hãy chọn ngày và giờ tự động mở khóa.";
      previewEl.classList.add("is-err");
      return;
    }
    const dt = new Date(raw);
    const epochSec = dt.getTime() / 1000;
    const remSec = epochSec - Date.now() / 1000;
    if (!Number.isFinite(epochSec) || remSec <= 0) {
      previewEl.textContent = "⚠️ Thời điểm hẹn giờ phải lớn hơn thời gian hiện tại.";
      previewEl.classList.add("is-err");
      return;
    }
    previewEl.classList.remove("is-err");
    previewEl.textContent = `⏰ Sẽ tự động mở khóa lúc ${_formatUnlockAtFull(epochSec)} (còn ${formatPauseVi(remSec)}).`;
  };

  if (radManual) radManual.onchange = updatePreview;
  if (radSchedule) radSchedule.onchange = updatePreview;
  if (inpUnlockAt) inpUnlockAt.oninput = updatePreview;

  modal.querySelectorAll(".proxy-preset-btn").forEach((btn) => {
    btn.onclick = () => {
      const hrs = Number(btn.dataset.presetHours || 0);
      if (hrs > 0 && inpUnlockAt) {
        const target = new Date(Date.now() + hrs * 3600 * 1000);
        // Làm tròn lên phút gần nhất cho gọn
        target.setSeconds(0, 0);
        inpUnlockAt.value = _toLocalDatetimeInputValue(target);
        if (radSchedule) radSchedule.checked = true;
        if (radManual) radManual.checked = false;
        updatePreview();
      }
    };
  });

  if (btnUnlockNow) {
    btnUnlockNow.onclick = async () => {
      btnUnlockNow.disabled = true;
      if (btnSubmit) btnSubmit.disabled = true;
      try {
        const res = await api("/api/provider/proxy-accounts/unlock", {
          method: "POST",
          body: JSON.stringify({ base_url: normUrl }),
        });
        _applyProxyLockMutationResponse(res);
        modal.classList.add("hidden");
        showToast(`🔓 Đã mở khóa ${tag} — sẵn sàng nhận việc trở lại.`);
      } catch (err) {
        showToast(`Lỗi mở khóa tài khoản: ${err.message}`, "error");
      } finally {
        btnUnlockNow.disabled = false;
        if (btnSubmit) btnSubmit.disabled = false;
      }
    };
  }

  if (btnSubmit) {
    btnSubmit.onclick = async () => {
      const isSched = Boolean(radSchedule && radSchedule.checked);
      const body = {
        base_url: normUrl,
        note: (inpNote?.value || "").trim(),
      };
      if (isSched) {
        const raw = (inpUnlockAt?.value || "").trim();
        if (!raw) {
          showToast("Hãy chọn thời điểm hẹn giờ mở khóa hoặc chuyển sang chế độ 'Khóa tới khi tự mở'.", "warn");
          return;
        }
        const dt = new Date(raw);
        const epochSec = dt.getTime() / 1000;
        if (!Number.isFinite(epochSec) || epochSec <= Date.now() / 1000) {
          showToast("Thời điểm hẹn giờ mở khóa phải lớn hơn thời gian hiện tại.", "warn");
          return;
        }
        body.unlock_at = raw;
        body.unlock_at_epoch = epochSec;
      }
      btnSubmit.disabled = true;
      if (btnUnlockNow) btnUnlockNow.disabled = true;
      try {
        const res = await api("/api/provider/proxy-accounts/lock", {
          method: "POST",
          body: JSON.stringify(body),
        });
        _applyProxyLockMutationResponse(res);
        modal.classList.add("hidden");
        if (isSched && body.unlock_at_epoch) {
          showToast(
            `🔒 Đã khóa tạm ${tag} đến ${_formatUnlockAtFull(body.unlock_at_epoch)} (còn ${formatPauseVi(body.unlock_at_epoch - Date.now() / 1000)}).`
          );
        } else {
          showToast(`🔒 Đã khóa tạm ${tag} cho tới khi bạn tự mở lại.`);
        }
      } catch (err) {
        showToast(`Lỗi khóa tài khoản Proxy: ${err.message}`, "error");
      } finally {
        btnSubmit.disabled = false;
        if (btnUnlockNow) btnUnlockNow.disabled = false;
      }
    };
  }

  updatePreview();
  modal.classList.remove("hidden");
}

function _renderProxyModalAccountsList() {
  const wrap = $("proxy-modal-accounts-wrap");
  const listEl = $("proxy-modal-accounts-list");
  const titleEl = $("proxy-modal-accounts-title");
  const unlockAllBtn = $("btn-proxy-modal-unlock-all");
  if (!wrap || !listEl) return;

  const eps = Array.isArray(store.PROXY_ENDPOINTS) ? store.PROXY_ENDPOINTS : [];
  if (!eps.length) {
    wrap.classList.add("hidden");
    listEl.innerHTML = "";
    return;
  }
  wrap.classList.remove("hidden");
  const lockedCount = eps.filter((e) => e && e.manual_locked).length;
  const openCount = eps.length - lockedCount;
  if (titleEl) {
    titleEl.textContent = `🔒 Trạng thái tài khoản Proxy (${openCount}/${eps.length} đang mở${lockedCount > 0 ? ` · ${lockedCount} đang khóa tạm` : ""})`;
  }
  if (unlockAllBtn) {
    unlockAllBtn.classList.toggle("hidden", lockedCount === 0);
    unlockAllBtn.onclick = async () => {
      unlockAllBtn.disabled = true;
      try {
        const res = await api("/api/provider/proxy-accounts/unlock", {
          method: "POST",
          body: JSON.stringify({ all: true }),
        });
        _applyProxyLockMutationResponse(res);
        showToast(`🔓 Đã mở khóa tất cả ${res.unlocked_count || lockedCount} tài khoản Proxy.`);
      } catch (err) {
        showToast(`Lỗi mở khóa tất cả: ${err.message}`, "error");
      } finally {
        unlockAllBtn.disabled = false;
      }
    };
  }

  listEl.innerHTML = eps
    .map((ep, idx) => {
      const tag = ep.short_label || `TK#${idx + 1}`;
      const uAttr = escapeHtml(ep.base_url || "");
      let statusHtml = `<span class="proxy-acc-row-st is-open">✓ Sẵn sàng</span>`;
      if (ep.manual_locked) {
        const suffix = _formatLockPillSuffix(ep);
        const noteHtml = ep.lock_note ? `<small class="proxy-acc-row-note">${escapeHtml(ep.lock_note)}</small>` : "";
        const drainTxt = ep.active_stem ? ` · đang chốt ${ep.active_stem}.docx` : "";
        statusHtml = `<span class="proxy-acc-row-st is-locked">🔒 Đang khóa (${escapeHtml(suffix)}${escapeHtml(drainTxt)})</span>${noteHtml}`;
      } else if (ep.active_stem) {
        statusHtml = `<span class="proxy-acc-row-st is-busy">⚡ Đang chạy ${escapeHtml(ep.active_stem)}.docx</span>`;
      } else if (ep.disabled) {
        statusHtml = `<span class="proxy-acc-row-st is-err">⛔ ${escapeHtml(_disabledKindVi(ep.disabled_kind))}</span>`;
      }
      const actionsHtml = ep.manual_locked
        ? `<button type="button" class="btn btn-sm" data-modal-edit-lock="${uAttr}">⏰ Sửa hẹn giờ</button>
           <button type="button" class="btn btn-sm btn-proxy-unlock" data-modal-quick-unlock="${uAttr}">🔓 Mở khóa</button>`
        : `<button type="button" class="btn btn-sm" data-modal-edit-lock="${uAttr}">🔒 Khóa tạm</button>`;
      return `<div class="proxy-account-row${ep.manual_locked ? " is-locked-row" : ""}">
        <div class="proxy-account-row-main">
          <strong>${escapeHtml(tag)}</strong>
          <code class="proxy-account-row-url">${escapeHtml(ep.base_url || "")}</code>
          <div class="proxy-account-row-meta">${statusHtml}</div>
        </div>
        <div class="proxy-account-row-actions">${actionsHtml}</div>
      </div>`;
    })
    .join("");

  listEl.querySelectorAll("[data-modal-edit-lock]").forEach((btn) => {
    btn.addEventListener("click", () => openProxyLockModal(btn.dataset.modalEditLock));
  });
  listEl.querySelectorAll("[data-modal-quick-unlock]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const targetUrl = btn.dataset.modalQuickUnlock;
      btn.disabled = true;
      try {
        const res = await api("/api/provider/proxy-accounts/unlock", {
          method: "POST",
          body: JSON.stringify({ base_url: targetUrl }),
        });
        _applyProxyLockMutationResponse(res);
        showToast(`🔓 Đã mở khóa ${_hostOfUrl(targetUrl)}.`);
      } catch (err) {
        showToast(`Lỗi mở khóa tài khoản: ${err.message}`, "error");
        btn.disabled = false;
      }
    });
  });
}

function _ensureProxyModalDom() {
  let modal = $("proxy-config-modal");
  if (modal) return modal;

  modal = document.createElement("div");
  modal.id = "proxy-config-modal";
  modal.className = "modal hidden";
  modal.innerHTML = `
    <div class="modal-backdrop" id="proxy-modal-close-bg"></div>
    <div class="modal-box" style="width:min(700px,94vw)">
      <div class="modal-header">
        <h3>⚙️ Cấu hình Proxy OpenAI-Compatible (gemini-web-to-api)</h3>
        <button id="btn-close-proxy-modal" type="button" class="btn btn-sm">Đóng</button>
      </div>
      <div class="modal-body" id="proxy-modal-body">
        <div id="proxy-modal-banner" class="rpd-probe-banner">Đang kiểm tra kết nối tới Proxy...</div>
        <div id="proxy-modal-accounts-wrap" class="proxy-accounts-panel hidden">
          <div class="proxy-accounts-panel-head">
            <span id="proxy-modal-accounts-title" class="proxy-models-label" style="margin:0">🔒 Trạng thái tài khoản Proxy</span>
            <button id="btn-proxy-modal-unlock-all" type="button" class="btn btn-sm btn-proxy-unlock hidden">🔓 Mở khóa tất cả</button>
          </div>
          <div id="proxy-modal-accounts-list" class="proxy-accounts-list"></div>
        </div>
        <div id="proxy-modal-models-wrap" class="proxy-models-wrap hidden">
          <div class="proxy-models-label">Model khả dụng trên Proxy (bấm để chọn làm model chính):</div>
          <div id="proxy-modal-model-chips" class="proxy-model-chips"></div>
        </div>
        <div class="proxy-form-grid">
          <label class="proxy-field proxy-field-full">
            <span>Danh sách URL Proxy — mỗi dòng 1 tài khoản (<code>base_urls</code>)</span>
            <textarea id="inp-proxy-base-url" rows="4" placeholder="http://127.0.0.1:4981/openai/v1&#10;http://127.0.0.1:4982/openai/v1&#10;http://127.0.0.1:4983/openai/v1&#10;http://127.0.0.1:4984/openai/v1" spellcheck="false"></textarea>
          </label>
          <label class="proxy-field">
            <span>Model chính (<code>model</code>)</span>
            <input id="inp-proxy-model" type="text" placeholder="gemini-pro hoặc gemini-4-neon" spellcheck="false">
          </label>
          <label class="proxy-field">
            <span>Model dự phòng (cách nhau bằng dấu phẩy)</span>
            <input id="inp-proxy-fallbacks" type="text" placeholder="vd: gemini-3.6-flash (tùy chọn)" spellcheck="false">
          </label>
          <label class="proxy-field">
            <span>Giãn nhịp tối thiểu (giây / request)</span>
            <input id="inp-proxy-interval" type="number" min="0" max="300" step="0.5" value="12">
          </label>
          <label class="proxy-field">
            <span>Số luồng tối đa (<code>max_workers</code>)</span>
            <input id="inp-proxy-workers" type="number" min="1" max="8" step="1" value="1">
          </label>
          <label class="proxy-field">
            <span>Timeout HTTP (giây; <code>0</code> = chờ tới xong)</span>
            <input id="inp-proxy-timeout" type="number" min="0" max="1800" step="10" value="630">
          </label>
          <label class="proxy-field">
            <span>API Key (tùy chọn, bỏ trống với gemini-web-to-api)</span>
            <input id="inp-proxy-apikey" type="password" placeholder="Để trống nếu không cần" autocomplete="off">
          </label>
          <label class="proxy-field">
            <span>Độ sâu suy luận — Gán nhãn &amp; Trích chọn</span>
            <select id="sel-proxy-effort-le">
              <option value="low">low (nhanh hơn)</option>
              <option value="medium" selected>medium (cân bằng)</option>
              <option value="high">high (kỹ nhất, chậm hơn)</option>
            </select>
          </label>
          <label class="proxy-field">
            <span>Độ sâu suy luận — Biên soạn</span>
            <select id="sel-proxy-effort-abs">
              <option value="low">low (nhanh hơn)</option>
              <option value="medium" selected>medium (cân bằng)</option>
              <option value="high">high (kỹ nhất, chậm hơn)</option>
            </select>
          </label>
        </div>
        <div class="proxy-checks">
          <label class="chk-inline">
            <input id="chk-proxy-strict-model" type="checkbox" checked>
            <span><strong>Strict model</strong>: từ chối kết quả nếu Google Web hạ cấp model âm thầm (vd Pro → Flash)</span>
          </label>
          <label class="chk-inline">
            <input id="chk-proxy-require-reasoning" type="checkbox">
            <span><strong>Bắt buộc có Thinking</strong> (<code>require_reasoning</code>): từ chối kết quả &amp; dừng chạy hàng loạt nếu Proxy trả về <code>0</code> ký tự suy luận dù đang đặt độ sâu <code>medium</code>/<code>high</code> (chặn Google Web tự tắt Thinking âm thầm)</span>
          </label>
          <label class="chk-inline">
            <input id="chk-proxy-retry-until-draft" type="checkbox">
            <span><strong>🔁 Tự chạy lại file lỗi đến khi tất cả có nháp</strong> (<code>retry_until_draft</code>): tự động chạy bù nhiều vòng cho các file gặp lỗi tạm thời (treo stream, timeout, phản hồi rỗng, lỗi JSON...) tới khi mọi file đều đạt trạng thái <em>Đã có nháp</em> — chỉ dừng khi bạn bấm ⏹ Dừng hoặc toàn bộ tài khoản hết phiên/Thinking</span>
          </label>
          <label class="chk-inline">
            <input id="chk-proxy-response-format" type="checkbox" checked>
            <span>Gửi <code>response_format</code> (JSON Schema chuẩn OpenAI — <em>khuyên tắt với <code>gemini-web-to-api</code> để tránh proxy tự gọi lượt 2 gây lỗi <code>context deadline exceeded</code> 300s; ứng dụng vẫn tự chèn schema &amp; kiểm tra JSON cục bộ</em>)</span>
          </label>
          <label class="chk-inline">
            <input id="chk-proxy-sys-as-user" type="checkbox">
            <span>Gộp System Prompt vào cuối User Prompt (tùy chọn nếu model bỏ qua role system)</span>
          </label>
        </div>
        <p class="hint" style="margin:10px 0 0">
          Cấu hình được lưu vào <code>config.local.yaml</code> (không bị ghi đè khi cập nhật mã nguồn, không ảnh hưởng <code>config.yaml</code> và <code>api_keys.txt</code>). Trạng thái khóa tạm tài khoản lưu riêng tại <code>work/proxy_locked_accounts.json</code> và thay đổi trực tiếp ngay cả khi đang chạy AI.
        </p>
        <div class="proxy-modal-footer">
          <button id="btn-proxy-modal-reprobe" type="button" class="btn">🔄 Kiểm tra lại</button>
          <div style="display:flex;gap:8px;margin-left:auto">
            <button id="btn-proxy-modal-save" type="button" class="btn btn-primary">💾 Lưu cấu hình</button>
          </div>
        </div>
      </div>
    </div>
  `;
  document.body.appendChild(modal);

  const close = () => modal.classList.add("hidden");
  $("btn-close-proxy-modal").addEventListener("click", close);
  $("proxy-modal-close-bg").addEventListener("click", close);
  return modal;
}

function _renderProxyModalProbe(probe) {
  const banner = $("proxy-modal-banner");
  const wrap = $("proxy-modal-models-wrap");
  const chips = $("proxy-modal-model-chips");
  if (!banner) return;

  banner.classList.remove("is-ok", "is-warn", "is-err");
  if (!probe) {
    banner.textContent = "Chưa có dữ liệu kiểm tra Proxy.";
    if (wrap) wrap.classList.add("hidden");
    return;
  }
  const eps = Array.isArray(probe.endpoints) ? probe.endpoints : [];
  const totalEp = Number(probe.total_endpoints || eps.length || 1);
  const lockedEp = Number(probe.locked_endpoints ?? eps.filter((e) => e && e.manual_locked).length);
  const activeEp = Number(probe.active_endpoints ?? Math.max(0, totalEp - lockedEp));
  const healthyEp = Number(probe.healthy_endpoints ?? (probe.ok ? activeEp : 0));

  if (probe.all_locked || (totalEp > 0 && activeEp === 0)) {
    banner.classList.add("is-warn");
    banner.textContent = `🔒 ${probe.error || `Tất cả ${totalEp} tài khoản Proxy đang bị khóa tạm.`}`;
    if (wrap) wrap.classList.add("hidden");
    return;
  }

  if (probe.ok) {
    const models = Array.isArray(probe.remote_models) ? probe.remote_models : [];
    const ms = probe.latency_ms != null ? ` (${probe.latency_ms}ms)` : "";
    const lockNote = lockedEp > 0 ? ` · ${lockedEp} TK đang khóa` : "";
    const epSummary = totalEp > 1
      ? " — " + eps.map((e) => {
          if (e.manual_locked) {
            return `🔒 ${_hostOfUrl(e.base_url)} (đang khóa)`;
          }
          return `${e.ok ? "✓" : "✗"} ${_hostOfUrl(e.base_url)}${e.ok ? ` (${(e.remote_models || []).length} model)` : ` (${e.error || "lỗi"})`}`;
        }).join(" · ")
      : "";
    if (activeEp > 1 && healthyEp < activeEp) {
      banner.classList.add("is-warn");
      banner.textContent = `⚠️ Online ${healthyEp}/${activeEp} tài khoản Proxy đang mở${lockNote}${ms}${epSummary}`;
    } else if (probe.model_matched === false) {
      banner.classList.add("is-warn");
      banner.textContent = `⚠️ Đã kết nối Proxy${lockNote}${ms}, nhưng model '${probe.configured_model}' chưa khớp danh sách khả dụng. Hãy bấm chọn 1 model bên dưới.${epSummary}`;
    } else {
      banner.classList.add("is-ok");
      banner.textContent = totalEp > 1
        ? `✓ Đã kết nối đủ ${healthyEp}/${activeEp} tài khoản Proxy đang mở${lockNote}${ms} — phát hiện ${models.length} model khả dụng${epSummary}`
        : `✓ Đã kết nối Proxy tại ${probe.base_url}${ms} — phát hiện ${models.length} model khả dụng.`;
    }
    if (wrap && chips) {
      chips.innerHTML = "";
      if (models.length > 0) {
        const curModel = ($("inp-proxy-model")?.value || "").trim();
        for (const m of models) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "proxy-model-chip" + (m === curModel ? " is-selected" : "");
          btn.textContent = m;
          btn.addEventListener("click", () => {
            const inp = $("inp-proxy-model");
            if (inp) inp.value = m;
            chips.querySelectorAll(".proxy-model-chip").forEach((el) => el.classList.toggle("is-selected", el === btn));
          });
          chips.appendChild(btn);
        }
        wrap.classList.remove("hidden");
      } else {
        wrap.classList.add("hidden");
      }
    }
  } else {
    banner.classList.add("is-err");
    banner.textContent = `✗ ${probe.error || "Không kết nối được tới Proxy."}`;
    if (wrap) wrap.classList.add("hidden");
  }
}

export async function openProxyConfigModal(onAfterSave = null) {
  const modal = _ensureProxyModalDom();
  modal.classList.remove("hidden");

  const banner = $("proxy-modal-banner");
  if (banner) {
    banner.className = "rpd-probe-banner";
    banner.textContent = "⏳ Đang đọc cấu hình và kiểm tra kết nối tới Proxy...";
  }

  const refreshModalData = async () => {
    try {
      const data = await api("/api/provider/status?check_proxy=1");
      const oc = data.openai_compat || {};
      const urls = Array.isArray(oc.base_urls) && oc.base_urls.length > 0
        ? oc.base_urls
        : [oc.base_url || "http://127.0.0.1:4981/openai/v1"];
      if ($("inp-proxy-base-url")) $("inp-proxy-base-url").value = urls.join("\n");
      if ($("inp-proxy-model")) $("inp-proxy-model").value = oc.model || "gemini-pro";
      if ($("inp-proxy-fallbacks")) $("inp-proxy-fallbacks").value = (oc.fallback_models || []).join(", ");
      if ($("inp-proxy-interval")) $("inp-proxy-interval").value = oc.min_interval_s ?? 12;
      if ($("inp-proxy-workers")) $("inp-proxy-workers").value = oc.max_workers ?? 1;
      if ($("inp-proxy-timeout")) $("inp-proxy-timeout").value = oc.timeout_s ?? 630;
      if ($("inp-proxy-apikey")) {
        $("inp-proxy-apikey").value = "";
        $("inp-proxy-apikey").placeholder = oc.has_api_key
          ? "Đã có API key (để trống nếu giữ nguyên)"
          : "Để trống với gemini-web-to-api";
      }
      if ($("chk-proxy-strict-model")) $("chk-proxy-strict-model").checked = oc.strict_model !== false;
      if ($("chk-proxy-require-reasoning")) $("chk-proxy-require-reasoning").checked = Boolean(oc.require_reasoning);
      if ($("chk-proxy-retry-until-draft")) $("chk-proxy-retry-until-draft").checked = Boolean(oc.retry_until_draft);
      if ($("chk-proxy-response-format")) $("chk-proxy-response-format").checked = oc.use_response_format !== false;
      if ($("chk-proxy-sys-as-user")) $("chk-proxy-sys-as-user").checked = Boolean(oc.send_system_as_user);
      const reMap = oc.reasoning_effort || {};
      if ($("sel-proxy-effort-le")) $("sel-proxy-effort-le").value = reMap.label_extract || "medium";
      if ($("sel-proxy-effort-abs")) $("sel-proxy-effort-abs").value = reMap.abstract || "medium";

      if (data.provider_info) store.PROVIDER_INFO = data.provider_info;
      if (Array.isArray(data.live_endpoints)) store.PROXY_ENDPOINTS = data.live_endpoints;
      store.PROXY_PROBE = data.probe || null;
      _renderProxyModalProbe(data.probe || null);
      _renderProxyModalAccountsList();
      syncProviderBarUI(store.LLM_PROVIDER, store.PROVIDER_INFO, store.PROXY_PROBE);
    } catch (err) {
      if (banner) {
        banner.className = "rpd-probe-banner is-err";
        banner.textContent = `✗ Không đọc được cấu hình Proxy: ${err.message}`;
      }
    }
  };

  await refreshModalData();

  const btnReprobe = $("btn-proxy-modal-reprobe");
  if (btnReprobe) {
    btnReprobe.onclick = async () => {
      btnReprobe.disabled = true;
      btnReprobe.textContent = "⏳ Đang kiểm tra...";
      try {
        await refreshModalData();
      } finally {
        btnReprobe.disabled = false;
        btnReprobe.textContent = "🔄 Kiểm tra lại";
      }
    };
  }

  const btnSave = $("btn-proxy-modal-save");
  if (btnSave) {
    btnSave.onclick = async () => {
      const rawUrlsText = ($("inp-proxy-base-url")?.value || "").trim();
      const parsedUrls = rawUrlsText
        .split(/[\r\n,]+/)
        .map((s) => s.trim().replace(/\/+$/, ""))
        .filter(Boolean);
      const uniqueUrls = Array.from(new Set(parsedUrls));
      const payload = {
        provider: "openai_compat",
        probe: true,
        openai_compat: {
          base_url: uniqueUrls[0] || "",
          base_urls: uniqueUrls,
          model: ($("inp-proxy-model")?.value || "").trim(),
          fallback_models: ($("inp-proxy-fallbacks")?.value || "").trim(),
          min_interval_s: Number($("inp-proxy-interval")?.value ?? 12),
          max_workers: Number($("inp-proxy-workers")?.value ?? 1),
          timeout_s: Number($("inp-proxy-timeout")?.value ?? 630),
          strict_model: Boolean($("chk-proxy-strict-model")?.checked),
          require_reasoning: Boolean($("chk-proxy-require-reasoning")?.checked),
          retry_until_draft: Boolean($("chk-proxy-retry-until-draft")?.checked),
          use_response_format: Boolean($("chk-proxy-response-format")?.checked),
          send_system_as_user: Boolean($("chk-proxy-sys-as-user")?.checked),
          reasoning_effort: {
            label_extract: $("sel-proxy-effort-le")?.value || "medium",
            extract: $("sel-proxy-effort-le")?.value || "medium",
            abstract: $("sel-proxy-effort-abs")?.value || "medium",
          },
        },
      };
      const rawKey = ($("inp-proxy-apikey")?.value || "").trim();
      if (rawKey) {
        payload.openai_compat.api_key = rawKey;
      }

      btnSave.disabled = true;
      btnSave.textContent = "⏳ Đang lưu...";
      try {
        const res = await api("/api/provider/config", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        store.LLM_PROVIDER = res.llm_provider || "openai_compat";
        store.PROVIDER_INFO = res.provider_info || null;
        store.PROXY_PROBE = res.probe || null;
        if (Array.isArray(res.live_endpoints)) {
          store.PROXY_ENDPOINTS = res.live_endpoints;
        }
        _renderProxyModalProbe(res.probe || null);
        _renderProxyModalAccountsList();
        syncProviderBarUI(store.LLM_PROVIDER, store.PROVIDER_INFO, store.PROXY_PROBE);
        if (typeof onAfterSave === "function") {
          await onAfterSave();
        }
        showToast("Đã lưu cấu hình Proxy vào config.local.yaml.");
        if (res.probe && res.probe.ok) {
          modal.classList.add("hidden");
        }
      } catch (err) {
        showToast(`Lỗi lưu cấu hình Proxy: ${err.message}`, "error");
      } finally {
        btnSave.disabled = false;
        btnSave.textContent = "💾 Lưu cấu hình";
      }
    };
  }
}

export function formatProxyBadgeText(data) {
  const info = data.provider_info || {};
  const model = data.primary_model || info.primary_model || "gemini-pro";
  const epSummary = _shortEndpointSummary(info);
  const strictTxt = info.strict_model ? " · 🔒 Strict" : "";
  const thinkTxt = info.require_reasoning ? " · 🧠 Thinking" : "";
  const learned = data.learned_count ? ` · 🧠 Đã học: ${data.learned_count} bài duyệt` : "";
  return `🔌 Proxy: ${model} @ ${epSummary}${strictTxt}${thinkTxt}${learned}`;
}
