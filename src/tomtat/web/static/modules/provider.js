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

function _stripModelPrefix(name) {
  let s = String(name || "").trim().toLowerCase();
  if (s.startsWith("models/")) s = s.slice("models/".length).trim();
  return s;
}

function _resolveEffectiveProxyEffort(oc, step, modelName) {
  const valid = new Set(["low", "medium", "high"]);
  const rem = oc?.reasoning_effort_by_model;
  const mKey = _stripModelPrefix(modelName || oc?.model || "");
  if (rem && typeof rem === "object" && mKey) {
    let override = null;
    for (const [mk, mv] of Object.entries(rem)) {
      if (_stripModelPrefix(mk) === mKey) {
        override = mv;
        break;
      }
    }
    if (typeof override === "string") {
      const norm = override.trim().toLowerCase();
      if (valid.has(norm)) return norm;
    } else if (override && typeof override === "object") {
      let rawM = override[step];
      if (rawM == null && step === "label_extract") {
        rawM = override.extract ?? override.label;
      }
      if (rawM == null) {
        rawM = override.default ?? override["*"];
      }
      if (typeof rawM === "string") {
        const norm = rawM.trim().toLowerCase();
        if (valid.has(norm)) return norm;
      }
    }
  }
  const reMap = oc?.reasoning_effort || {};
  let raw = reMap[step];
  if (raw == null && step === "label_extract") {
    raw = reMap.extract ?? reMap.label;
  }
  if (typeof raw === "string") {
    const norm = raw.trim().toLowerCase();
    if (valid.has(norm)) return norm;
  }
  return "medium";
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
    if (Array.isArray(data.model_outages)) store.PROXY_MODEL_OUTAGES = data.model_outages;
    syncProviderBarUI(store.LLM_PROVIDER, store.PROVIDER_INFO, store.PROXY_PROBE);
    _renderProxyModalAccountsList();
    _renderProxyModalOutages();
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

function _formatRefusalCooldownRemSec(ep) {
  const ue = Number(ep?.refusal_cooldown_until_epoch || 0);
  if (ue > 0) {
    return Math.max(0, ue - Date.now() / 1000);
  }
  return Math.max(0, Number(ep?.refusal_cooldown_remaining_s || 0));
}

function _formatDowngradeCooldownRemSec(ep) {
  const ue = Number(ep?.downgrade_cooldown_until_epoch || 0);
  if (ue > 0) {
    return Math.max(0, ue - Date.now() / 1000);
  }
  return Math.max(0, Number(ep?.downgrade_cooldown_remaining_s || 0));
}

function _hasEndpointDowngradeCooldown(ep) {
  if (!ep || ep.manual_locked) return false;
  return Boolean(
    ep.disabled_kind === "downgrade" ||
    ep.downgrade_cooldown_state === "cooldown" ||
    ep.downgrade_cooldown_state === "probing" ||
    ep.downgrade_cooldown_state === "ready_to_probe" ||
    ep.downgrade_cooldown_state === "static" ||
    _formatDowngradeCooldownRemSec(ep) > 0
  );
}

function _formatMissingReasoningCooldownRemSec(ep) {
  const ue = Number(ep?.missing_reasoning_cooldown_until_epoch || 0);
  if (ue > 0) {
    return Math.max(0, ue - Date.now() / 1000);
  }
  return Math.max(0, Number(ep?.missing_reasoning_cooldown_remaining_s || 0));
}

function _hasEndpointMissingReasoningCooldown(ep) {
  if (!ep || ep.manual_locked) return false;
  return Boolean(
    ep.disabled_kind === "missing_reasoning" ||
    ep.missing_reasoning_cooldown_state === "cooldown" ||
    ep.missing_reasoning_cooldown_state === "probing" ||
    ep.missing_reasoning_cooldown_state === "ready_to_probe" ||
    ep.missing_reasoning_cooldown_state === "static" ||
    _formatMissingReasoningCooldownRemSec(ep) > 0
  );
}

function _syncProxyLockCountdownTimer() {
  const list = Array.isArray(store.PROXY_ENDPOINTS) ? store.PROXY_ENDPOINTS : [];
  const outages = Array.isArray(store.PROXY_MODEL_OUTAGES) ? store.PROXY_MODEL_OUTAGES : [];
  const hasTimedLock =
    store.LLM_PROVIDER === "openai_compat" &&
    list.some((ep) => ep && ep.manual_locked && Number(ep.unlock_at_epoch || 0) > 0);
  const hasTimedRefusal =
    store.LLM_PROVIDER === "openai_compat" &&
    list.some(
      (ep) =>
        ep &&
        !ep.manual_locked &&
        ep.refusal_cooldown_state === "cooldown" &&
        Number(ep.refusal_cooldown_until_epoch || 0) > 0
    );
  const hasTimedDowngrade =
    store.LLM_PROVIDER === "openai_compat" &&
    list.some(
      (ep) =>
        ep &&
        !ep.manual_locked &&
        ep.downgrade_cooldown_state === "cooldown" &&
        Number(ep.downgrade_cooldown_until_epoch || 0) > 0
    );
  const hasTimedMissingReasoning =
    store.LLM_PROVIDER === "openai_compat" &&
    list.some(
      (ep) =>
        ep &&
        !ep.manual_locked &&
        ep.missing_reasoning_cooldown_state === "cooldown" &&
        Number(ep.missing_reasoning_cooldown_until_epoch || 0) > 0
    );
  const hasTimedOutage =
    store.LLM_PROVIDER === "openai_compat" &&
    outages.some((mo) => mo && mo.state === "cooldown" && Number(mo.until_epoch || 0) > 0);
  if (!hasTimedLock && !hasTimedRefusal && !hasTimedDowngrade && !hasTimedMissingReasoning && !hasTimedOutage) {
    _stopCountdownTimer();
    return;
  }
  if (_countdownTimer) return;
  _countdownTimer = setInterval(() => {
    const curList = Array.isArray(store.PROXY_ENDPOINTS) ? store.PROXY_ENDPOINTS : [];
    const curOutages = Array.isArray(store.PROXY_MODEL_OUTAGES) ? store.PROXY_MODEL_OUTAGES : [];
    const nowSec = Date.now() / 1000;
    let anyTimed = false;
    let anyExpired = false;
    for (const ep of curList) {
      if (!ep) continue;
      if (ep.manual_locked) {
        const ue = Number(ep.unlock_at_epoch || 0);
        if (ue > 0) {
          anyTimed = true;
          if (ue <= nowSec) anyExpired = true;
        }
      } else {
        if (ep.refusal_cooldown_state === "cooldown" && Number(ep.refusal_cooldown_until_epoch || 0) > 0) {
          anyTimed = true;
        }
        if (ep.downgrade_cooldown_state === "cooldown" && Number(ep.downgrade_cooldown_until_epoch || 0) > 0) {
          anyTimed = true;
        }
        if (
          ep.missing_reasoning_cooldown_state === "cooldown" &&
          Number(ep.missing_reasoning_cooldown_until_epoch || 0) > 0
        ) {
          anyTimed = true;
        }
      }
    }
    let anyOutageTimed = false;
    for (const mo of curOutages) {
      if (!mo || mo.state !== "cooldown") continue;
      const ue = Number(mo.until_epoch || 0);
      if (ue > 0) {
        anyOutageTimed = true;
      }
    }
    if ((!anyTimed && !anyOutageTimed) || store.LLM_PROVIDER !== "openai_compat") {
      _stopCountdownTimer();
      return;
    }
    if (anyExpired) {
      _syncAfterLockExpiry();
      return;
    }
    if (anyTimed) {
      renderProxyLiveAccounts(curList, { skipTimerSync: true });
      _renderProxyModalAccountsList();
    }
    if (anyOutageTimed) {
      renderProxyModelOutages(curOutages, { skipTimerSync: true });
    }
  }, 5000);
}

async function _handleResetEndpointRefusalCooldown(baseUrl, tag = "", triggerBtn = null) {
  if (!baseUrl) return;
  if (triggerBtn) {
    triggerBtn.disabled = true;
  }
  try {
    const res = await api("/api/provider/proxy-models/reset-outage", {
      method: "POST",
      body: JSON.stringify({ base_url: baseUrl }),
    });
    if (Array.isArray(res.model_outages)) store.PROXY_MODEL_OUTAGES = res.model_outages;
    if (res.provider_info) store.PROVIDER_INFO = res.provider_info;
    if (Array.isArray(res.live_endpoints)) store.PROXY_ENDPOINTS = res.live_endpoints;
    renderProxyLiveAccounts(store.PROXY_ENDPOINTS);
    renderProxyModelOutages(store.PROXY_MODEL_OUTAGES);
    _renderProxyModalAccountsList();
    const lbl = tag || _hostOfUrl(baseUrl);
    showToast(`🔄 Đã gỡ tạm nghỉ cho ${lbl} — sẵn sàng thử lại model chính ngay.`);
  } catch (err) {
    showToast(`Lỗi gỡ tạm nghỉ tài khoản: ${err.message}`, "error");
    if (triggerBtn) {
      triggerBtn.disabled = false;
    }
  }
}

async function _handleResetProxyModelOutage(modelName = "", triggerBtn = null) {
  if (triggerBtn) {
    triggerBtn.disabled = true;
  }
  try {
    const body = modelName ? { model: modelName } : { all: true };
    const res = await api("/api/provider/proxy-models/reset-outage", {
      method: "POST",
      body: JSON.stringify(body),
    });
    if (Array.isArray(res.model_outages)) {
      store.PROXY_MODEL_OUTAGES = res.model_outages;
    } else {
      store.PROXY_MODEL_OUTAGES = [];
    }
    if (res.provider_info) store.PROVIDER_INFO = res.provider_info;
    if (Array.isArray(res.live_endpoints)) store.PROXY_ENDPOINTS = res.live_endpoints;
    renderProxyModelOutages(store.PROXY_MODEL_OUTAGES);
    renderProxyLiveAccounts(store.PROXY_ENDPOINTS);
    const lbl = modelName || "model chính";
    showToast(`🔄 Đã gỡ tạm hạ nhiệt nghẽn cho ${lbl} — lượt gọi tiếp theo sẽ thử lại ngay.`);
  } catch (err) {
    showToast(`Lỗi mở lại model chính: ${err.message}`, "error");
    if (triggerBtn) {
      triggerBtn.disabled = false;
    }
  }
}

function _formatOutageRemainingSec(mo) {
  const ue = Number(mo?.until_epoch || 0);
  if (ue > 0) {
    return Math.max(0, ue - Date.now() / 1000);
  }
  return Math.max(0, Number(mo?.remaining_s || 0));
}

function _renderProxyModalOutages() {
  const box = $("proxy-modal-outage-banner");
  if (!box) return;
  const list = Array.isArray(store.PROXY_MODEL_OUTAGES) ? store.PROXY_MODEL_OUTAGES : [];
  if (!list.length || store.LLM_PROVIDER !== "openai_compat") {
    box.innerHTML = "";
    box.classList.add("hidden");
    box.classList.remove("is-probing");
    return;
  }
  const mo = list[0];
  const isProbing = mo.state === "probing";
  const remS = _formatOutageRemainingSec(mo);
  const fbTxt = mo.fallback_model || "model dự phòng";
  box.classList.remove("hidden");
  box.classList.toggle("is-probing", isProbing);
  const titleHtml = isProbing
    ? `<strong>🔎 Đang thăm dò hồi phục <code>${escapeHtml(mo.model)}</code></strong> — các tài khoản còn lại vẫn chạy <code>${escapeHtml(fbTxt)}</code>.`
    : remS > 0
      ? `<strong>⚡ <code>${escapeHtml(mo.model)}</code> đang tạm hạ nhiệt nghẽn (còn ${escapeHtml(formatPauseVi(remS))})</strong> — cả pool đang chạy dự phòng <code>${escapeHtml(fbTxt)}</code>.`
      : `<strong>🔎 <code>${escapeHtml(mo.model)}</code> sắp thả 1 lượt thăm dò lại</strong> (đang chạy dự phòng <code>${escapeHtml(fbTxt)}</code>).`;
  const reasonHtml = mo.reason
    ? `<div class="proxy-modal-outage-reason">Lỗi kích hoạt (${mo.streak || mo.threshold || 2} lượt liên tiếp): ${escapeHtml(String(mo.reason).slice(0, 180))}</div>`
    : "";
  box.innerHTML = `
    <div class="proxy-modal-outage-info">
      <div>${titleHtml}</div>
      ${reasonHtml}
    </div>
    <button id="btn-proxy-modal-reset-outage" type="button" class="btn btn-sm" data-reset-outage-model="${escapeHtml(mo.model || "")}">🔄 Thử lại model chính ngay</button>
  `;
  const resetBtn = $("btn-proxy-modal-reset-outage");
  if (resetBtn) {
    resetBtn.addEventListener("click", () => _handleResetProxyModelOutage(mo.model || "", resetBtn));
  }
}

export function renderProxyModelOutages(outages = null, opts = {}) {
  const box = $("proxy-model-outages");
  const list = Array.isArray(outages) ? outages : (store.PROXY_MODEL_OUTAGES || []);
  if (box) {
    if (!list.length || store.LLM_PROVIDER !== "openai_compat") {
      box.innerHTML = "";
      box.classList.add("hidden");
    } else {
      box.classList.remove("hidden");
      if (box.dataset.proxyOutageBound !== "1") {
        box.dataset.proxyOutageBound = "1";
        box.addEventListener("click", (e) => {
          const btn = e.target.closest("[data-reset-outage-model]");
          if (btn) {
            _handleResetProxyModelOutage(btn.dataset.resetOutageModel || "", btn);
          }
        });
      }
      box.innerHTML = list
        .map((mo) => {
          const m = mo.model || "";
          const fb = mo.fallback_model || "dự phòng";
          const isProbing = mo.state === "probing";
          const remS = _formatOutageRemainingSec(mo);
          const pillCls = isProbing ? "rpd-pill rpd-active proxy-outage-pill" : "rpd-pill rpd-warn proxy-outage-pill";
          const text = isProbing
            ? `🔎 Đang thăm dò ${m} (các TK khác chạy ${fb})`
            : remS > 0
              ? `⚡ ${m} hạ nhiệt nghẽn (${formatPauseVi(remS)}) → ${fb}`
              : `🔎 ${m} sắp thăm dò lại → ${fb}`;
          const tip = `${m}: ${mo.reason || "Đang tạm hạ nhiệt do lỗi nghẽn liên tiếp"} · Bấm 'Thử lại ngay' để mở lại mạch ngắt ngay lập tức`;
          return `<span class="${pillCls}" title="${escapeHtml(tip)}"><span>${escapeHtml(text)}</span><button type="button" class="proxy-outage-reset-btn" data-reset-outage-model="${escapeHtml(m)}" title="Bỏ qua thời gian hạ nhiệt và thử lại ${escapeHtml(m)} ngay">🔄 Thử lại ngay</button></span>`;
        })
        .join("");
    }
  }
  _renderProxyModalOutages();
  if (!opts.skipTimerSync) {
    _syncProxyLockCountdownTimer();
  }
}

function _applyProxyLockMutationResponse(res) {
  if (!res) return;
  if (res.provider_info) {
    store.PROVIDER_INFO = res.provider_info;
  }
  if (Array.isArray(res.live_endpoints)) {
    store.PROXY_ENDPOINTS = res.live_endpoints;
  }
  if (Array.isArray(res.model_outages)) {
    store.PROXY_MODEL_OUTAGES = res.model_outages;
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

function _policyBadgeOf(ep) {
  const badge = String(ep?.policy_short_badge || "").trim();
  if (badge) return badge;
  const role = String(ep?.policy_role || "full").trim().toLowerCase();
  if (role === "judge_only") return "🎯 Chấm G-Eval";
  if (role === "custom") return "⚙️ Tùy chỉnh";
  return "";
}

function _policyTipSuffix(ep) {
  const role = String(ep?.policy_role || "full").trim().toLowerCase();
  const parts = [];
  if (role && role !== "full") {
    parts.push(`Vai trò: ${ep?.policy_summary_vi || _policyBadgeOf(ep)}`);
  } else if (ep?.policy_label) {
    parts.push(`Nhãn: ${ep.policy_label}`);
  }
  if (ep?.tool40_rejected && role === "full") {
    parts.push("Phát hiện lỗi 1061 (TK .edu/Workspace) — khuyên đổi vai trò sang Chuyên Chấm G-Eval");
  }
  return parts.length ? ` · ${parts.join(" · ")}` : "";
}

function _hasJudgeOnlyEndpoint(info = null, endpoints = null) {
  if (info && typeof info.has_judge_only_endpoint === "boolean") {
    return info.has_judge_only_endpoint;
  }
  const eps = Array.isArray(endpoints) ? endpoints : (store.PROXY_ENDPOINTS || []);
  return eps.some((ep) => {
    if (!ep) return false;
    const role = String(ep.policy_role || "").trim().toLowerCase();
    if (role === "judge_only") return true;
    const steps = Array.isArray(ep.policy_allowed_steps) ? ep.policy_allowed_steps : [];
    return Boolean(ep.policy_exclusive_for_allowed_steps) && steps.length === 1 && steps[0] === "judge";
  });
}

export function syncProJudgeBackfillUI(provInfo = null, endpoints = null) {
  const isProxy = store.LLM_PROVIDER === "openai_compat";
  const info = provInfo || store.PROVIDER_INFO || {};
  const hasJudgeOnly = isProxy && _hasJudgeOnlyEndpoint(info, endpoints);
  const enabled = Boolean(info.allow_pro_judge_backfill);

  const badge = $("proxy-pro-judge-badge");
  if (badge) {
    badge.classList.toggle("hidden", !(hasJudgeOnly && enabled));
  }
  const wrap = $("wrap-pro-judge-backfill");
  if (wrap) {
    wrap.classList.toggle("hidden", !hasJudgeOnly);
  }
  const chkSidebar = $("chk-pro-judge-backfill");
  if (chkSidebar && !chkSidebar.disabled) {
    chkSidebar.checked = enabled;
  }
  const chkModal = $("chk-proxy-pro-judge-backfill");
  if (chkModal && !chkModal.disabled) {
    chkModal.checked = enabled;
  }
}

export async function toggleProJudgeBackfill(enabled) {
  const target = Boolean(enabled);
  const chkSidebar = $("chk-pro-judge-backfill");
  if (chkSidebar) chkSidebar.disabled = true;
  try {
    const res = await api("/api/provider/proxy-judge-pro-backfill", {
      method: "POST",
      body: JSON.stringify({ enabled: target }),
    });
    if (res.provider_info) {
      store.PROVIDER_INFO = res.provider_info;
    }
    if (Array.isArray(res.live_endpoints)) {
      store.PROXY_ENDPOINTS = res.live_endpoints;
    }
    if (Array.isArray(res.model_outages)) {
      store.PROXY_MODEL_OUTAGES = res.model_outages;
    }
    if (chkSidebar) chkSidebar.disabled = false;
    syncProJudgeBackfillUI(store.PROVIDER_INFO, store.PROXY_ENDPOINTS);
    showToast(
      target
        ? "✓ Đã bật: cho phép TK Pro dư rảnh ở khúc cuối và sau khi xong hết bài tham gia chấm bù G-Eval."
        : "✓ Đã tắt: chỉ dùng tài khoản Chuyên Chấm G-Eval để chấm G-Eval (không dùng TK Pro)."
    );
    return res;
  } catch (err) {
    if (chkSidebar) {
      chkSidebar.disabled = false;
      chkSidebar.checked = !target;
    }
    showToast(`Không thể lưu tùy chọn chấm bù G-Eval bằng TK Pro: ${err.message}`, "error");
    return null;
  }
}

async function _handleSaveProxyAccountPolicy(baseUrl, role, label = "", tag = "") {
  if (!baseUrl) return null;
  const res = await api("/api/provider/proxy-accounts/policy", {
    method: "POST",
    body: JSON.stringify({
      base_url: baseUrl,
      role: String(role || "full").trim().toLowerCase(),
      label: String(label || "").trim(),
    }),
  });
  _applyProxyLockMutationResponse(res);
  const lbl = tag || _hostOfUrl(baseUrl);
  const roleNameVi =
    role === "judge_only"
      ? "🎯 Chuyên Chấm G-Eval (độc quyền bước judge, bảo vệ quota TK Pro)"
      : "Đầy đủ (mọi bước & model chính)";
  showToast(`✓ Đã cập nhật vai trò ${lbl}: ${roleNameVi}.`);
  if (res.warning) {
    showToast(res.warning, "warn");
  }
  return res;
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
      const roleBadge = _policyBadgeOf(ep);
      const roleInline = roleBadge ? ` · ${roleBadge}` : "";
      const roleTip = _policyTipSuffix(ep);
      if (ep.manual_locked) {
        const suffix = _formatLockPillSuffix(ep);
        const noteTip = ep.lock_note ? ` · Ghi chú: ${ep.lock_note}` : "";
        if (ep.active_stem) {
          const tip = `${tag} (${ep.base_url || ""})${roleTip} — Đang hoàn tất nốt ${ep.active_stem}.docx rồi khóa tạm (${suffix}${noteTip}) · Bấm để quản lý vai trò / khóa tạm`;
          return `<button type="button" class="rpd-pill rpd-locked-draining proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">⏳🔒 ${escapeHtml(tag)}${escapeHtml(roleInline)} → ${escapeHtml(ep.active_stem)}.docx (sắp khóa)</button>`;
        }
        const tip = `${tag} (${ep.base_url || ""})${roleTip} — ${ep.disabled_reason || `Đang khóa tạm (${suffix})`}${noteTip} · Bấm để quản lý vai trò / mở khóa`;
        return `<button type="button" class="rpd-pill rpd-locked proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">🔒 ${escapeHtml(tag)}${escapeHtml(roleInline)} (${escapeHtml(suffix)})</button>`;
      }
      if (ep.active_stem) {
        const stp = ep.active_step ? ` · ${ep.active_step}` : "";
        const mod = ep.active_model ? ` · ${ep.active_model}` : "";
        const tip = `${tag} (${ep.base_url || ""})${roleTip} — Đang xử lý ${ep.active_stem}.docx${stp}${mod} · Bấm để quản lý vai trò / khóa tạm`;
        return `<button type="button" class="rpd-pill rpd-active proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">⚡ ${escapeHtml(tag)}${escapeHtml(roleInline)} → ${escapeHtml(ep.active_stem)}.docx</button>`;
      }
      if (ep.downgrade_cooldown_state === "probing") {
        const dgMods = Array.isArray(ep.downgrade_cooldown_models) && ep.downgrade_cooldown_models.length
          ? ` (${ep.downgrade_cooldown_models.join(", ")})`
          : "";
        const tip = `${tag} (${ep.base_url || ""})${roleTip} — Đang thăm dò hồi phục model chính sau hạ cấp${dgMods} · Bấm để quản lý tài khoản`;
        return `<button type="button" class="rpd-pill rpd-active proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">🔎 ${escapeHtml(tag)}${escapeHtml(roleInline)} (thăm dò model chính)</button>`;
      }
      if (ep.missing_reasoning_cooldown_state === "probing") {
        const mrMods = Array.isArray(ep.missing_reasoning_cooldown_models) && ep.missing_reasoning_cooldown_models.length
          ? ` (${ep.missing_reasoning_cooldown_models.join(", ")})`
          : "";
        const tip = `${tag} (${ep.base_url || ""})${roleTip} — Đang thăm dò hồi phục Thinking (1 lượt đơn)${mrMods} · Bấm để quản lý tài khoản`;
        return `<button type="button" class="rpd-pill rpd-active proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">🔎 ${escapeHtml(tag)}${escapeHtml(roleInline)} (thăm dò Thinking)</button>`;
      }
      if (ep.disabled && ep.fully_disabled === false) {
        const why = _disabledKindVi(ep.disabled_kind);
        const disMods = Array.isArray(ep.disabled_models) && ep.disabled_models.length
          ? ` (${ep.disabled_models.join(", ")})`
          : "";
        const dgRemS = ep.disabled_kind === "downgrade" ? _formatDowngradeCooldownRemSec(ep) : 0;
        const mrRemS = ep.disabled_kind === "missing_reasoning" ? _formatMissingReasoningCooldownRemSec(ep) : 0;
        let cdSuffix = "";
        if (ep.disabled_kind === "downgrade") {
          cdSuffix = dgRemS > 0
            ? ` · thử lại ${formatPauseVi(dgRemS)}`
            : ep.downgrade_cooldown_state === "ready_to_probe"
              ? " · sắp thử lại"
              : "";
        } else if (ep.disabled_kind === "missing_reasoning") {
          cdSuffix = mrRemS > 0
            ? ` · thử lại ${formatPauseVi(mrRemS)}`
            : ep.missing_reasoning_cooldown_state === "ready_to_probe"
              ? " · sắp thử lại"
              : "";
        }
        const tip = `${tag} (${ep.base_url || ""})${roleTip} — Đã chuyển sang model dự phòng vì ${why}${disMods}${cdSuffix}: ${ep.disabled_reason || ""} · Bấm để thử lại ngay hoặc khóa tạm`;
        return `<button type="button" class="rpd-pill rpd-warn proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">⚠️ ${escapeHtml(tag)}${escapeHtml(roleInline)} (dự phòng${escapeHtml(cdSuffix)})</button>`;
      }
      if (ep.disabled) {
        const why = _disabledKindVi(ep.disabled_kind);
        if (ep.disabled_kind === "missing_reasoning") {
          const mrRemS = _formatMissingReasoningCooldownRemSec(ep);
          const mrTimed =
            mrRemS > 0 ||
            ep.missing_reasoning_cooldown_state === "cooldown" ||
            ep.missing_reasoning_cooldown_state === "ready_to_probe";
          if (mrTimed) {
            const durTxt = mrRemS > 0 ? `thử lại ${formatPauseVi(mrRemS)}` : "sắp thử lại";
            const mrMods = Array.isArray(ep.missing_reasoning_cooldown_models) && ep.missing_reasoning_cooldown_models.length
              ? ` (${ep.missing_reasoning_cooldown_models.join(", ")})`
              : "";
            const tip = `${tag} (${ep.base_url || ""})${roleTip} — Tạm nghỉ do thiếu Thinking${mrMods} (${durTxt}, chu kỳ 10 phút): ${ep.missing_reasoning_cooldown_reason || ep.disabled_reason || why} · Bấm để thử lại ngay hoặc khóa tạm`;
            return `<button type="button" class="rpd-pill rpd-warn proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">⏳ ${escapeHtml(tag)}${escapeHtml(roleInline)}: ${escapeHtml(why)} · ${escapeHtml(durTxt)}</button>`;
          }
        }
        const tip = `${tag} (${ep.base_url || ""})${roleTip} — Đang bị cách ly: ${ep.disabled_reason || why} · Bấm để quản lý vai trò / khóa tạm`;
        return `<button type="button" class="rpd-pill rpd-exhausted proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">⛔ ${escapeHtml(tag)}${escapeHtml(roleInline)}: ${escapeHtml(why)}</button>`;
      }
      const mrSingleRemS = _formatMissingReasoningCooldownRemSec(ep);
      if (
        ep.missing_reasoning_cooldown_state === "cooldown" ||
        ep.missing_reasoning_cooldown_state === "ready_to_probe" ||
        mrSingleRemS > 0
      ) {
        const mrMods = Array.isArray(ep.missing_reasoning_cooldown_models) && ep.missing_reasoning_cooldown_models.length
          ? ` (${ep.missing_reasoning_cooldown_models.join(", ")})`
          : "";
        const durTxt = mrSingleRemS > 0 ? `thử lại ${formatPauseVi(mrSingleRemS)}` : "sắp thử lại";
        const tip = `${tag} (${ep.base_url || ""})${roleTip} — Tạm nghỉ do thiếu Thinking${mrMods} (${durTxt}, chu kỳ 10 phút): ${ep.missing_reasoning_cooldown_reason || ""} · Bấm để thử lại ngay hoặc khóa tạm`;
        return `<button type="button" class="rpd-pill rpd-warn proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">⏳ ${escapeHtml(tag)}${escapeHtml(roleInline)}: Thiếu Thinking · ${escapeHtml(durTxt)}</button>`;
      }
      if (ep.refusal_cooldown_state === "probing") {
        const refMods = Array.isArray(ep.refusal_cooldown_models) && ep.refusal_cooldown_models.length
          ? ` (${ep.refusal_cooldown_models.join(", ")})`
          : "";
        const tip = `${tag} (${ep.base_url || ""})${roleTip} — Đang thăm dò phục hồi sau lỗi từ chối 0-Thinking${refMods}: ${ep.refusal_cooldown_reason || ""} · Bấm để quản lý tài khoản`;
        return `<button type="button" class="rpd-pill rpd-active proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">🔎 ${escapeHtml(tag)}${escapeHtml(roleInline)} (đang thăm dò)</button>`;
      }
      const refRemS = _formatRefusalCooldownRemSec(ep);
      if (ep.refusal_cooldown_state === "cooldown" || ep.refusal_cooldown_state === "ready_to_probe" || refRemS > 0) {
        const refMods = Array.isArray(ep.refusal_cooldown_models) && ep.refusal_cooldown_models.length
          ? ` (${ep.refusal_cooldown_models.join(", ")})`
          : "";
        const durTxt = refRemS > 0 ? formatPauseVi(refRemS) : "sắp thăm dò";
        const tip = `${tag} (${ep.base_url || ""})${roleTip} — Đang tạm nghỉ do từ chối 0-Thinking liên tiếp${refMods} (${durTxt}): ${ep.refusal_cooldown_reason || ""} · Các tài khoản khỏe khác vẫn chạy bình thường · Mở 'Cấu hình Proxy' để thử lại ngay`;
        return `<button type="button" class="rpd-pill rpd-warn proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">⚠️ ${escapeHtml(tag)}${escapeHtml(roleInline)} (tạm nghỉ từ chối ${escapeHtml(durTxt)})</button>`;
      }
      const cdRem = Number(ep.cooldown_remaining_s || 0);
      if (cdRem > 0) {
        const sec = Math.ceil(cdRem);
        const tip = `${tag} (${ep.base_url || ""})${roleTip} — Đang hạ nhiệt giới hạn tốc độ Google Web (còn ${sec}s) · Bấm để quản lý vai trò / khóa tạm`;
        return `<button type="button" class="rpd-pill rpd-warn proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">⏳ ${escapeHtml(tag)}${escapeHtml(roleInline)} (hạ nhiệt ${sec}s)</button>`;
      }
      const eduWarnPrefix = ep.tool40_rejected && (!ep.policy_role || ep.policy_role === "full") ? "🎓 " : "✓ ";
      const tip = `${tag} (${ep.base_url || ""})${roleTip} — Sẵn sàng (đang rảnh) · Bấm để đổi vai trò hoặc khóa tạm`;
      return `<button type="button" class="rpd-pill rpd-ok proxy-acc-pill proxy-acc-clickable" data-proxy-url="${urlAttr}" title="${escapeHtml(tip)}">${eduWarnPrefix}${escapeHtml(tag)}${escapeHtml(roleInline)} (rảnh)</button>`;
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
    syncProJudgeBackfillUI(info, store.PROXY_ENDPOINTS);
    _renderProxyHealthPill(probe || store.PROXY_PROBE);
    renderProxyModelOutages(store.PROXY_MODEL_OUTAGES);
    renderProxyLiveAccounts(store.PROXY_ENDPOINTS);
  } else {
    syncProJudgeBackfillUI(null, []);
    renderProxyModelOutages([]);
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
    if (Array.isArray(data.model_outages)) {
      store.PROXY_MODEL_OUTAGES = data.model_outages;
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

export async function syncProxyChromeDbsc(btnEl = null, onAfterSync = null) {
  const btn = btnEl || $("btn-proxy-sync-chrome");
  const origText = btn ? btn.textContent : "🌐 Đồng bộ Chrome";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "⏳ Đang đồng bộ DBSC...";
  }
  try {
    const res = await api("/api/provider/proxy-accounts/sync-chrome", {
      method: "POST",
      body: JSON.stringify({ minimize: true }),
    });
    const st = res?.provider_status || null;
    if (st) {
      store.PROXY_PROBE = st.probe || null;
      if (st.provider_info) {
        store.PROVIDER_INFO = st.provider_info;
      }
      if (Array.isArray(st.live_endpoints)) {
        store.PROXY_ENDPOINTS = st.live_endpoints;
      }
      if (Array.isArray(st.model_outages)) {
        store.PROXY_MODEL_OUTAGES = st.model_outages;
      }
      syncProviderBarUI(store.LLM_PROVIDER, store.PROVIDER_INFO, store.PROXY_PROBE);
      _renderProxyModalAccountsList();
    }
    if (typeof onAfterSync === "function") {
      await onAfterSync(res);
    }
    if (res?.ok) {
      showToast(`✓ ${res.message || "Đã đồng bộ Chrome DBSC thành công."}`);
    } else {
      showToast(`⚠️ ${res?.message || "Chưa đồng bộ xong toàn bộ tài khoản Proxy."}`, "warn");
    }
    return res;
  } catch (err) {
    showToast(`Lỗi đồng bộ Chrome DBSC: ${err.message}`, "error");
    return null;
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = origText;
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
    store.PROXY_MODEL_OUTAGES = Array.isArray(res.model_outages) ? res.model_outages : [];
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
        <div id="proxy-lock-edu-hint" class="proxy-policy-edu-hint hidden"></div>
        <div id="proxy-lock-policy-box" class="proxy-policy-section">
          <div class="proxy-policy-head">⚙️ Vai trò phân phối (tối ưu TK Edu / Pro — đổi trực tiếp khi đang chạy)</div>
          <div class="proxy-policy-controls">
            <select id="sel-proxy-lock-role" class="proxy-policy-select">
              <option value="full">Đầy đủ (mặc định — mọi bước &amp; model chính)</option>
              <option value="judge_only">🎯 Chuyên Chấm G-Eval (độc quyền bước judge — bảo vệ quota TK Pro)</option>
            </select>
          </div>
          <div class="proxy-policy-label-row">
            <input id="inp-proxy-lock-policy-label" type="text" maxlength="40" placeholder="Nhãn ngắn tùy chọn (vd: TK Edu)">
            <button id="btn-proxy-policy-save" type="button" class="btn btn-sm">💾 Lưu vai trò</button>
          </div>
          <div id="proxy-lock-policy-desc" class="proxy-policy-desc"></div>
        </div>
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
          <button id="btn-proxy-lock-reset-cooldown" type="button" class="btn hidden">🔄 Thử lại model chính</button>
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
    } else if (ep.downgrade_cooldown_state === "probing") {
      statusLine = `🔎 Đang thăm dò hồi phục model chính sau hạ cấp${ep.downgrade_cooldown_reason ? ` — ${ep.downgrade_cooldown_reason}` : ""}`;
    } else if (ep.disabled_kind === "downgrade") {
      const dgRemS = _formatDowngradeCooldownRemSec(ep);
      const durTxt = dgRemS > 0 ? ` · tự thăm dò sau ${formatPauseVi(dgRemS)}` : (ep.downgrade_cooldown_state === "ready_to_probe" ? " · sắp thăm dò lại" : "");
      statusLine = `⚠️ Hạ cấp model (${ep.fully_disabled === false ? "đang chạy dự phòng" : "tạm cách ly"}${durTxt})${ep.disabled_reason ? ` — ${ep.disabled_reason}` : ""}`;
    } else if (ep.missing_reasoning_cooldown_state === "probing") {
      statusLine = `🔎 Đang thăm dò hồi phục Thinking (1 lượt đơn)${ep.missing_reasoning_cooldown_reason ? ` — ${ep.missing_reasoning_cooldown_reason}` : ""}`;
    } else if (_hasEndpointMissingReasoningCooldown(ep)) {
      const mrRemS = _formatMissingReasoningCooldownRemSec(ep);
      const durTxt = mrRemS > 0
        ? ` · tự thăm dò sau ${formatPauseVi(mrRemS)} (mỗi 10p)`
        : (ep.missing_reasoning_cooldown_state === "ready_to_probe" ? " · sắp thăm dò lại (mỗi 10p)" : "");
      const mrMode = ep.disabled && ep.fully_disabled === false ? "đang chạy dự phòng" : "tạm nghỉ";
      const mrReason = ep.missing_reasoning_cooldown_reason || ep.disabled_reason || "";
      statusLine = `⏳ Thiếu Thinking (${mrMode}${durTxt})${mrReason ? ` — ${mrReason}` : ""}`;
    } else if (ep.disabled) {
      statusLine = `⛔ ${_disabledKindVi(ep.disabled_kind)}${ep.disabled_reason ? ` — ${ep.disabled_reason}` : ""}`;
    } else if (ep.refusal_cooldown_state === "probing") {
      statusLine = `🔎 Đang thăm dò phục hồi sau lỗi từ chối 0-Thinking${ep.refusal_cooldown_reason ? ` — ${ep.refusal_cooldown_reason}` : ""}`;
    } else if (ep.refusal_cooldown_state === "cooldown" || ep.refusal_cooldown_state === "ready_to_probe" || _formatRefusalCooldownRemSec(ep) > 0) {
      const remS = _formatRefusalCooldownRemSec(ep);
      const durTxt = remS > 0 ? `còn ${formatPauseVi(remS)}` : "sắp thăm dò lại";
      statusLine = `⚠️ Đang tạm nghỉ do từ chối 0-Thinking (${durTxt})${ep.refusal_cooldown_reason ? ` — ${ep.refusal_cooldown_reason}` : ""}`;
    }
    infoBox.innerHTML = `
      <div><strong>${escapeHtml(tag)}</strong> <code style="font-size:11.5px;color:#475569">${escapeHtml(normUrl)}</code></div>
      <div class="proxy-lock-status-line">${escapeHtml(statusLine)}</div>
    `;
  }

  const eduHint = $("proxy-lock-edu-hint");
  const curRole = String(ep.policy_role || "full").trim().toLowerCase();
  if (eduHint) {
    if (ep.tool40_rejected && curRole === "full") {
      eduHint.innerHTML =
        "🎓 <strong>Phát hiện lỗi 1061 (thường gặp ở TK .edu / Workspace):</strong> tài khoản này không chạy được <code>gemini-deeper-analysis</code> qua HTTP Proxy. Khuyên chọn vai trò <strong>🎯 Chuyên Chấm G-Eval</strong> bên dưới để tách riêng chấm điểm G-Eval, không ảnh hưởng cụm TK Pro.";
      eduHint.classList.remove("hidden");
    } else {
      eduHint.classList.add("hidden");
      eduHint.innerHTML = "";
    }
  }

  const selRole = $("sel-proxy-lock-role");
  const inpPolLabel = $("inp-proxy-lock-policy-label");
  const btnPolSave = $("btn-proxy-policy-save");
  const polDesc = $("proxy-lock-policy-desc");
  const updateRoleDesc = () => {
    if (!polDesc || !selRole) return;
    const rv = selRole.value;
    const pm = store.PROVIDER_INFO?.primary_model || "model chính";
    const fbs = store.PROVIDER_INFO?.fallback_models || [];
    const fb = fbs[0] || "model dự phòng";
    if (rv === "judge_only") {
      polDesc.textContent = `CHỈ chấm G-Eval (judge) bằng ${fb} — tuyệt đối không chạy Trích chọn hay Biên soạn và giữ độc quyền bước judge để bảo vệ quota TK Pro. Chỉ huy động thêm các TK Pro (${pm}) đang dư rảnh ở khúc cuối hoặc sau khi xong hết bài khi bạn bật tùy chọn 'Cho TK Pro chấm bù G-Eval'.`;
    } else if (rv === "custom") {
      polDesc.textContent = ep.policy_summary_vi || "Đang dùng cấu hình tùy chỉnh trong config.local.yaml.";
    } else {
      polDesc.textContent = `Chạy mọi bước & dùng ${pm} bình thường (mặc định cho TK Pro).`;
    }
  };
  if (selRole) {
    const oldCustom = selRole.querySelector('option[value="custom"]');
    if (oldCustom) oldCustom.remove();
    if (curRole === "custom") {
      const opt = document.createElement("option");
      opt.value = "custom";
      opt.textContent = "⚙️ Tùy chỉnh (config.local.yaml)";
      selRole.appendChild(opt);
    }
    selRole.value = ["full", "judge_only", "custom"].includes(curRole) ? curRole : "full";
    selRole.onchange = updateRoleDesc;
  }
  if (inpPolLabel) {
    inpPolLabel.value = String(ep.policy_label || "");
  }
  updateRoleDesc();
  if (btnPolSave) {
    btnPolSave.onclick = async () => {
      const chosenRole = selRole ? selRole.value : "full";
      if (chosenRole === "custom") {
        showToast("Vai trò Tùy chỉnh được giữ nguyên từ config.local.yaml. Chọn 1 preset để đổi nhanh.", "warn");
        return;
      }
      btnPolSave.disabled = true;
      try {
        await _handleSaveProxyAccountPolicy(normUrl, chosenRole, inpPolLabel?.value || "", tag);
        if (eduHint && chosenRole !== "full") {
          eduHint.classList.add("hidden");
        }
      } catch (err) {
        showToast(`Lỗi lưu vai trò tài khoản: ${err.message}`, "error");
      } finally {
        btnPolSave.disabled = false;
      }
    };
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
  const btnResetCooldown = $("btn-proxy-lock-reset-cooldown");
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
  const hasMrCooldownInModal = _hasEndpointMissingReasoningCooldown(ep);
  const hasDgCooldownInModal = _hasEndpointDowngradeCooldown(ep);
  const canResetEndpointCooldown = Boolean(
    !isLocked &&
    (hasDgCooldownInModal ||
      hasMrCooldownInModal ||
      ep.refusal_cooldown_state === "cooldown" ||
      ep.refusal_cooldown_state === "probing" ||
      ep.refusal_cooldown_state === "ready_to_probe" ||
      _formatRefusalCooldownRemSec(ep) > 0)
  );
  if (btnResetCooldown) {
    btnResetCooldown.classList.toggle("hidden", !canResetEndpointCooldown);
    btnResetCooldown.textContent = hasDgCooldownInModal ? "🔄 Thử lại model chính" : "🔄 Thử lại ngay";
    btnResetCooldown.disabled = false;
    btnResetCooldown.onclick = async () => {
      await _handleResetEndpointRefusalCooldown(normUrl, tag, btnResetCooldown);
      modal.classList.add("hidden");
    };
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
  wrap.classList.remove("hidden");
  if (!eps.length) {
    if (titleEl) {
      titleEl.textContent = "🔒 Tài khoản Proxy (chưa có tài khoản nào trong cấu hình)";
    }
    if (unlockAllBtn) unlockAllBtn.classList.add("hidden");
    listEl.innerHTML = `<div class="hint" style="margin:0;font-size:12px">Bấm <strong>➕ Thêm tài khoản mới</strong> để tạo file <code>proxyN.env</code>, khởi chạy Docker và tự động thêm luồng song song (tối đa 8 tài khoản).</div>`;
    return;
  }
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
      const hasRefusalCooldown = Boolean(
        !ep.manual_locked &&
        (ep.refusal_cooldown_state === "cooldown" ||
          ep.refusal_cooldown_state === "probing" ||
          ep.refusal_cooldown_state === "ready_to_probe" ||
          _formatRefusalCooldownRemSec(ep) > 0)
      );
      const hasDowngradeCooldown = _hasEndpointDowngradeCooldown(ep);
      const hasMissingReasoningCooldown = _hasEndpointMissingReasoningCooldown(ep);
      if (ep.manual_locked) {
        const suffix = _formatLockPillSuffix(ep);
        const noteHtml = ep.lock_note ? `<small class="proxy-acc-row-note">${escapeHtml(ep.lock_note)}</small>` : "";
        const drainTxt = ep.active_stem ? ` · đang chốt ${ep.active_stem}.docx` : "";
        statusHtml = `<span class="proxy-acc-row-st is-locked">🔒 Đang khóa (${escapeHtml(suffix)}${escapeHtml(drainTxt)})</span>${noteHtml}`;
      } else if (ep.active_stem) {
        statusHtml = `<span class="proxy-acc-row-st is-busy">⚡ Đang chạy ${escapeHtml(ep.active_stem)}.docx</span>`;
      } else if (hasDowngradeCooldown) {
        const dgRemS = _formatDowngradeCooldownRemSec(ep);
        const dgLabel =
          ep.downgrade_cooldown_state === "probing"
            ? "🔎 Đang thăm dò hồi phục model chính"
            : dgRemS > 0
              ? `⚠️ Hạ cấp model — dự phòng (tự thử lại sau ${formatPauseVi(dgRemS)})`
              : ep.downgrade_cooldown_state === "ready_to_probe"
                ? "🔎 Sắp thăm dò lại model chính sau hạ cấp"
                : "⚠️ Hạ cấp model (đang chạy dự phòng)";
        statusHtml = `<span class="proxy-acc-row-st is-locked">${escapeHtml(dgLabel)}</span>`;
      } else if (hasMissingReasoningCooldown) {
        const mrRemS = _formatMissingReasoningCooldownRemSec(ep);
        const mrLabel =
          ep.missing_reasoning_cooldown_state === "probing"
            ? "🔎 Đang thăm dò hồi phục Thinking"
            : mrRemS > 0
              ? `⏳ Thiếu Thinking — tạm nghỉ (tự thử lại sau ${formatPauseVi(mrRemS)})`
              : ep.missing_reasoning_cooldown_state === "ready_to_probe"
                ? "🔎 Sắp thăm dò lại sau lỗi thiếu Thinking"
                : "⚠️ Thiếu Thinking (tạm cách ly)";
        const mrReason = ep.missing_reasoning_cooldown_reason || ep.disabled_reason || "";
        const mrReasonHtml = mrReason
          ? `<small class="proxy-acc-row-note">${escapeHtml(String(mrReason).slice(0, 140))}</small>`
          : "";
        statusHtml = `<span class="proxy-acc-row-st is-locked">${escapeHtml(mrLabel)}</span>${mrReasonHtml}`;
      } else if (ep.disabled) {
        statusHtml = `<span class="proxy-acc-row-st is-err">⛔ ${escapeHtml(_disabledKindVi(ep.disabled_kind))}</span>`;
      } else if (hasRefusalCooldown) {
        const remS = _formatRefusalCooldownRemSec(ep);
        const refLabel =
          ep.refusal_cooldown_state === "probing"
            ? "🔎 Đang thăm dò phục hồi từ chối"
            : remS > 0
              ? `⚠️ Tạm nghỉ từ chối (còn ${formatPauseVi(remS)})`
              : "🔎 Sắp thăm dò lại sau lỗi từ chối";
        const reasonHtml = ep.refusal_cooldown_reason
          ? `<small class="proxy-acc-row-note">${escapeHtml(String(ep.refusal_cooldown_reason).slice(0, 140))}</small>`
          : "";
        statusHtml = `<span class="proxy-acc-row-st is-locked">${escapeHtml(refLabel)}</span>${reasonHtml}`;
      }
      const rowRole = String(ep.policy_role || "full").trim().toLowerCase();
      const rowBadge = _policyBadgeOf(ep);
      const roleBadgeHtml = rowBadge
        ? ` <span class="proxy-role-badge is-role-${escapeHtml(rowRole)}" title="${escapeHtml(ep.policy_summary_vi || rowBadge)}">${escapeHtml(rowBadge)}</span>`
        : (ep.tool40_rejected
          ? ` <span class="proxy-role-badge is-role-edu-warn" title="Phát hiện lỗi 1061 (TK .edu/Workspace) — khuyên đổi vai trò sang Chuyên Chấm G-Eval">🎓 Lỗi 1061</span>`
          : "");
      const roleSelectHtml = `<select class="proxy-acc-role-select" data-modal-role-url="${uAttr}" data-modal-role-tag="${escapeHtml(tag)}" data-modal-role-label="${escapeHtml(ep.policy_label || "")}" title="Chọn vai trò phân phối cho ${escapeHtml(tag)} (áp dụng ngay, không cần dừng batch)">
        <option value="full"${rowRole === "full" ? " selected" : ""}>Đầy đủ</option>
        <option value="judge_only"${rowRole === "judge_only" ? " selected" : ""}>🎯 Chấm G-Eval</option>
        ${rowRole === "custom" ? '<option value="custom" selected>⚙️ Tùy chỉnh</option>' : ""}
      </select>`;
      const resetCooldownBtn = hasDowngradeCooldown
        ? `<button type="button" class="btn btn-sm" data-modal-reset-downgrade="${uAttr}" data-modal-reset-tag="${escapeHtml(tag)}">🔄 Thử lại model chính</button>`
        : hasMissingReasoningCooldown
          ? `<button type="button" class="btn btn-sm" data-modal-reset-missing-reasoning="${uAttr}" data-modal-reset-tag="${escapeHtml(tag)}">🔄 Thử lại ngay</button>`
          : (hasRefusalCooldown
            ? `<button type="button" class="btn btn-sm" data-modal-reset-refusal="${uAttr}" data-modal-reset-tag="${escapeHtml(tag)}">🔄 Thử lại ngay</button>`
            : "");
      const actionsHtml = ep.manual_locked
        ? `${roleSelectHtml}
           <button type="button" class="btn btn-sm" data-modal-edit-lock="${uAttr}">⏰ Sửa hẹn giờ</button>
           <button type="button" class="btn btn-sm btn-proxy-unlock" data-modal-quick-unlock="${uAttr}">🔓 Mở khóa</button>`
        : `${roleSelectHtml}${resetCooldownBtn}<button type="button" class="btn btn-sm" data-modal-edit-lock="${uAttr}">🔒 Khóa tạm</button>`;
      return `<div class="proxy-account-row${ep.manual_locked ? " is-locked-row" : ""}">
        <div class="proxy-account-row-main">
          <strong>${escapeHtml(tag)}</strong>${roleBadgeHtml}
          <code class="proxy-account-row-url">${escapeHtml(ep.base_url || "")}</code>
          <div class="proxy-account-row-meta">${statusHtml}</div>
        </div>
        <div class="proxy-account-row-actions">${actionsHtml}</div>
      </div>`;
    })
    .join("");

  listEl.querySelectorAll("[data-modal-role-url]").forEach((sel) => {
    sel.addEventListener("change", async () => {
      const targetUrl = sel.dataset.modalRoleUrl;
      const targetTag = sel.dataset.modalRoleTag || "";
      const keepLabel = sel.dataset.modalRoleLabel || "";
      const newRole = sel.value;
      if (newRole === "custom") return;
      sel.disabled = true;
      try {
        await _handleSaveProxyAccountPolicy(targetUrl, newRole, newRole === "full" ? "" : keepLabel, targetTag);
      } catch (err) {
        showToast(`Lỗi đổi vai trò tài khoản: ${err.message}`, "error");
        _renderProxyModalAccountsList();
      }
    });
  });
  listEl.querySelectorAll("[data-modal-edit-lock]").forEach((btn) => {
    btn.addEventListener("click", () => openProxyLockModal(btn.dataset.modalEditLock));
  });
  listEl.querySelectorAll("[data-modal-reset-refusal]").forEach((btn) => {
    btn.addEventListener("click", () =>
      _handleResetEndpointRefusalCooldown(btn.dataset.modalResetRefusal, btn.dataset.modalResetTag || "", btn)
    );
  });
  listEl.querySelectorAll("[data-modal-reset-downgrade]").forEach((btn) => {
    btn.addEventListener("click", () =>
      _handleResetEndpointRefusalCooldown(btn.dataset.modalResetDowngrade, btn.dataset.modalResetTag || "", btn)
    );
  });
  listEl.querySelectorAll("[data-modal-reset-missing-reasoning]").forEach((btn) => {
    btn.addEventListener("click", () =>
      _handleResetEndpointRefusalCooldown(btn.dataset.modalResetMissingReasoning, btn.dataset.modalResetTag || "", btn)
    );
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
        <div id="proxy-modal-outage-banner" class="proxy-modal-outage-banner hidden"></div>
        <div id="proxy-modal-accounts-wrap" class="proxy-accounts-panel">
          <div class="proxy-accounts-panel-head">
            <span id="proxy-modal-accounts-title" class="proxy-models-label" style="margin:0">🔒 Trạng thái tài khoản Proxy</span>
            <div class="proxy-accounts-panel-actions">
              <button id="btn-proxy-modal-sync-chrome" type="button" class="btn btn-sm" title="Tự động mở/đánh thức các Chrome profile cài tiện ích để làm mới DBSC, đẩy cookie tươi và tự thu nhỏ cửa sổ xuống taskbar">🌐 Đồng bộ Chrome (DBSC)</button>
              <button id="btn-proxy-modal-add-account" type="button" class="btn btn-sm btn-proxy-add" title="Tạo proxyN.env, khởi chạy Docker container mới (:4981–:4988) và tự thêm vào cấu hình">➕ Thêm tài khoản mới</button>
              <button id="btn-proxy-modal-unlock-all" type="button" class="btn btn-sm btn-proxy-unlock hidden">🔓 Mở khóa tất cả</button>
            </div>
          </div>
          <div id="proxy-modal-accounts-list" class="proxy-accounts-list"></div>
        </div>
        <div id="proxy-modal-models-wrap" class="proxy-models-wrap hidden">
          <div class="proxy-models-label">Model khả dụng trên Proxy (bấm để chọn làm model chính):</div>
          <div id="proxy-modal-model-chips" class="proxy-model-chips"></div>
        </div>
        <div class="proxy-form-grid">
          <label class="proxy-field proxy-field-full">
            <span class="proxy-field-head">
              <span>Danh sách URL Proxy — mỗi dòng 1 tài khoản (<code>base_urls</code>)</span>
              <button id="btn-proxy-scan-ports" type="button" class="btn btn-sm" title="Quét nhanh các container Proxy đang online trên cổng :4981–:4988 và điền bổ sung vào danh sách">🔍 Quét cổng đang chạy</button>
            </span>
            <textarea id="inp-proxy-base-url" rows="5" placeholder="http://127.0.0.1:4981/openai/v1&#10;http://127.0.0.1:4982/openai/v1&#10;http://127.0.0.1:4983/openai/v1&#10;http://127.0.0.1:4984/openai/v1&#10;http://127.0.0.1:4985/openai/v1" spellcheck="false"></textarea>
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
          <label class="proxy-field">
            <span>Ngưỡng nghẽn mở mạch ngắt (<code>0</code> = tắt; khuyên <code>2</code>)</span>
            <input id="inp-proxy-outage-threshold" type="number" min="0" max="20" step="1" value="0" title="Số lỗi nghẽn liên tiếp (HTTP 504 treo stream / 502 rỗng / timeout) trên toàn pool để tạm chuyển cả pool sang model dự phòng">
          </label>
          <label class="proxy-field">
            <span>Hạ nhiệt nghẽn model chính (phút; thăm dò 1 lượt mỗi chu kỳ)</span>
            <input id="inp-proxy-outage-cooldown-min" type="number" min="1" max="120" step="1" value="10" title="Thời gian tạm đóng băng model chính đang nghẽn trước khi thả đúng 1 lượt thăm dò hồi phục (mặc định 10 phút)">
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
            <input id="chk-proxy-pro-judge-backfill" type="checkbox">
            <span><strong>🎯 Cho TK Pro chấm bù G-Eval (khi rảnh/xong bài)</strong> (<code>allow_pro_judge_backfill</code>): khi có tài khoản <em>Chuyên Chấm G-Eval</em>, cho phép huy động thêm đúng số tài khoản Pro đang dư rảnh ở khúc cuối đợt <em>▶ Chạy AI</em> hoặc sau khi chạy xong hết bài chính cùng chấm bù G-Eval bằng model chính (khi thêm bài mới/chạy lại chỉ thu hồi đúng số TK Pro cần dùng). Nếu tắt, chỉ dùng tài khoản Chuyên Chấm G-Eval để chấm.</span>
          </label>
          <label class="chk-inline">
            <input id="chk-proxy-sys-as-user" type="checkbox" checked>
            <span><strong>Gộp System Prompt vào cuối User Prompt</strong> (<em>khuyên luôn bật với <code>gemini-web-to-api</code> để tránh tiền tố giả <code>System: ... User: ...</code> dễ kích hoạt bộ lọc từ chối 0-Thinking của Gemini Web</em>)</span>
          </label>
          <div id="proxy-sys-as-user-warn" class="hint hidden" style="margin:-2px 0 6px 24px;color:#b45309;font-weight:600">
            ⚠️ Đang tắt Gộp System Prompt: khi dùng <code>gemini-web-to-api</code>, Go Proxy sẽ chèn tiền tố giả <code>System: ... User: ...</code> dễ làm Gemini Web từ chối 0-Thinking hàng loạt. Hãy tích bật lại rồi bấm <strong>💾 Lưu cấu hình</strong>.
          </div>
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
  const chkSysAsUser = $("chk-proxy-sys-as-user");
  if (chkSysAsUser) {
    chkSysAsUser.addEventListener("change", () => {
      const warnEl = $("proxy-sys-as-user-warn");
      if (warnEl) warnEl.classList.toggle("hidden", Boolean(chkSysAsUser.checked));
    });
  }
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

function _ensureProxyAddModalDom() {
  let modal = $("proxy-add-modal");
  if (modal) return modal;

  modal = document.createElement("div");
  modal.id = "proxy-add-modal";
  modal.className = "modal hidden";
  modal.style.zIndex = "66";
  modal.innerHTML = `
    <div class="modal-backdrop" id="proxy-add-close-bg"></div>
    <div class="modal-box" style="width:min(540px,94vw)">
      <div class="modal-header">
        <h3>➕ Thêm tài khoản Gemini Web Proxy</h3>
        <button id="btn-close-proxy-add-modal" type="button" class="btn btn-sm">Đóng</button>
      </div>
      <div class="modal-body">
        <div class="proxy-add-guide">
          <strong>Cách lấy Cookie nhanh (3 bước, ~30 giây):</strong>
          <ol>
            <li>Mở <strong>1 Chrome Profile riêng</strong> và đăng nhập <code>https://gemini.google.com</code>.</li>
            <li>Bấm nút <strong>📋 Copy Cookie</strong> trên tiện ích <em>Gemini Cookie Sync</em> (hoặc copy dòng <code>Cookie:</code> trong F12 → Network).</li>
            <li>Dán chuỗi Cookie vào ô bên dưới rồi bấm <strong>🚀 Tạo &amp; Khởi động Proxy</strong>.</li>
          </ol>
        </div>
        <div id="proxy-add-status-banner" class="rpd-probe-banner">⏳ Đang kiểm tra Docker và danh sách slot (:4981–:4988)...</div>
        <div class="proxy-form-grid">
          <label class="proxy-field proxy-field-full">
            <span>Chọn vị trí tài khoản (<code>proxyN.env</code> &amp; cổng Docker)</span>
            <select id="sel-proxy-add-slot"></select>
          </label>
          <div id="proxy-add-overwrite-warn" class="proxy-add-warn proxy-field-full hidden"></div>
          <label class="proxy-field proxy-field-full">
            <span class="proxy-field-head">
              <span>Chuỗi Cookie Gemini Web (<code>GEMINI_COOKIES</code>)</span>
              <button id="btn-proxy-add-paste" type="button" class="btn btn-sm" title="Dán nhanh từ Clipboard">📋 Dán từ Clipboard</button>
            </span>
            <textarea id="inp-proxy-add-cookies" rows="4" placeholder="Dán trọn bộ Cookie (chứa __Secure-1PSID, __Secure-1PSIDTS, SID...)..." spellcheck="false"></textarea>
          </label>
          <label class="proxy-field">
            <span>Vai trò phân phối</span>
            <select id="sel-proxy-add-role">
              <option value="full">Đầy đủ (mặc định — TK Pro)</option>
              <option value="judge_only">🎯 Chuyên Chấm G-Eval (TK Edu)</option>
            </select>
          </label>
          <label class="proxy-field">
            <span>Nhãn hiển thị (tùy chọn)</span>
            <input id="inp-proxy-add-label" type="text" maxlength="40" placeholder="vd: TK Edu" spellcheck="false">
          </label>
          <label class="proxy-field">
            <span><code>GEMINI_AUTH_USER</code> (tùy chọn)</span>
            <input id="inp-proxy-add-auth-user" type="text" maxlength="4" placeholder="Để trống (hoặc 1, 2 nếu /u/2/)" spellcheck="false">
          </label>
          <label class="proxy-field" style="justify-content:flex-end">
            <span class="chk-inline" style="margin-top:16px">
              <input id="chk-proxy-add-autoscale" type="checkbox" checked>
              <span>Tự thêm vào cấu hình &amp; tăng số luồng (<code>max_workers</code>)</span>
            </span>
          </label>
        </div>
        <div class="proxy-modal-footer">
          <button id="btn-proxy-add-cancel" type="button" class="btn">Hủy</button>
          <div style="display:flex;gap:8px;margin-left:auto">
            <button id="btn-proxy-add-submit" type="button" class="btn btn-primary">🚀 Tạo &amp; Khởi động Proxy</button>
          </div>
        </div>
      </div>
    </div>
  `;
  document.body.appendChild(modal);

  const close = () => {
    modal.classList.add("hidden");
    if ($("inp-proxy-add-cookies")) $("inp-proxy-add-cookies").value = "";
  };
  $("btn-close-proxy-add-modal").addEventListener("click", close);
  $("proxy-add-close-bg").addEventListener("click", close);
  $("btn-proxy-add-cancel").addEventListener("click", close);
  return modal;
}

export async function openProxyAddAccountModal(onAdded = null) {
  const modal = _ensureProxyAddModalDom();
  modal.classList.remove("hidden");

  const banner = $("proxy-add-status-banner");
  const selSlot = $("sel-proxy-add-slot");
  const warnBox = $("proxy-add-overwrite-warn");
  const inpCookies = $("inp-proxy-add-cookies");
  const inpAuthUser = $("inp-proxy-add-auth-user");
  const selAddRole = $("sel-proxy-add-role");
  const inpAddLabel = $("inp-proxy-add-label");
  const chkAutoScale = $("chk-proxy-add-autoscale");
  const btnPaste = $("btn-proxy-add-paste");
  const btnSubmit = $("btn-proxy-add-submit");

  if (inpCookies) inpCookies.value = "";
  if (inpAuthUser) inpAuthUser.value = "";
  if (selAddRole) selAddRole.value = "full";
  if (inpAddLabel) inpAddLabel.value = "";
  if (chkAutoScale) chkAutoScale.checked = true;
  if (warnBox) {
    warnBox.classList.add("hidden");
    warnBox.textContent = "";
  }
  if (banner) {
    banner.className = "rpd-probe-banner";
    banner.textContent = "⏳ Đang kiểm tra Docker và quét các slot :4981–:4988...";
  }
  if (btnSubmit) {
    btnSubmit.disabled = true;
    btnSubmit.textContent = "🚀 Tạo & Khởi động Proxy";
  }

  let slotsData = [];
  const syncSelectedSlotUI = () => {
    if (!selSlot) return;
    const chosenNum = Number(selSlot.value || 0);
    const slotObj = slotsData.find((s) => Number(s.slot) === chosenNum);
    const isExisting = Boolean(slotObj && slotObj.has_cookie);
    if (selAddRole) {
      const preRole = String(slotObj?.policy_role || "full").trim().toLowerCase();
      selAddRole.value = ["full", "judge_only"].includes(preRole) ? preRole : "full";
    }
    if (inpAddLabel) {
      inpAddLabel.value = String(slotObj?.policy_label || "");
    }
    if (warnBox) {
      if (isExisting) {
        warnBox.textContent =
          `⚠️ ${slotObj.label} (${slotObj.env_name}) đã có cookie trên đĩa. Bấm nút bên dưới sẽ ghi đè cookie mới và khởi động lại container ${slotObj.container_name}.`;
        warnBox.classList.remove("hidden");
      } else {
        warnBox.classList.add("hidden");
        warnBox.textContent = "";
      }
    }
    if (btnSubmit && !btnSubmit.dataset.submitting) {
      btnSubmit.textContent = isExisting
        ? `🔄 Cập nhật & Khởi động lại TK #${chosenNum}`
        : `🚀 Tạo & Khởi động TK #${chosenNum || ""}`;
    }
  };

  try {
    const info = await api("/api/provider/proxy-accounts/slots?probe=1&docker=1");
    slotsData = Array.isArray(info.slots) ? info.slots : [];
    if (selSlot) {
      selSlot.innerHTML = slotsData
        .map((s) => {
          const tags = [];
          if (s.online) tags.push(`Online · ${s.models_count} model`);
          else if (s.configured_on_disk) tags.push(`Đã có ${s.env_name}`);
          if (s.in_config) tags.push("trong cấu hình");
          const suffix = tags.length ? tags.join(" · ") : "Trống — sẵn sàng thêm mới";
          return `<option value="${s.slot}">${escapeHtml(s.label)} (${escapeHtml(s.env_name)}) — ${escapeHtml(suffix)}</option>`;
        })
        .join("");
      const defSlot = info.next_free_slot || (slotsData[0] ? slotsData[0].slot : 1);
      selSlot.value = String(defSlot);
      selSlot.onchange = syncSelectedSlotUI;
    }
    if (banner) {
      if (info.docker_running === false) {
        banner.className = "rpd-probe-banner is-err";
        banner.textContent = `✗ ${info.docker_error || "Docker Desktop chưa chạy."}`;
      } else {
        const onlineN = (info.online_urls || []).length;
        const cfgN = (info.configured_urls || []).length;
        banner.className = "rpd-probe-banner is-ok";
        banner.textContent = info.next_free_slot
          ? `✓ Docker sẵn sàng · Hiện có ${onlineN} cổng đang chạy (${cfgN} trong cấu hình) · Gợi ý tạo mới: TK #${info.next_free_slot} (:${4980 + Number(info.next_free_slot)})`
          : `⚠️ Đã dùng hết ${info.max_slots || 8}/${info.max_slots || 8} slot. Bạn vẫn có thể chọn 1 slot cũ để cập nhật cookie mới.`;
      }
    }
    if (btnSubmit) {
      btnSubmit.disabled = info.docker_running === false;
    }
    syncSelectedSlotUI();
  } catch (err) {
    if (banner) {
      banner.className = "rpd-probe-banner is-err";
      banner.textContent = `✗ Không đọc được danh sách slot Proxy: ${err.message}`;
    }
    if (btnSubmit) btnSubmit.disabled = false;
  }

  if (btnPaste) {
    btnPaste.onclick = async () => {
      if (!navigator.clipboard || typeof navigator.clipboard.readText !== "function") {
        showToast("Trình duyệt không hỗ trợ đọc Clipboard tự động — hãy bấm Ctrl+V vào ô Cookie.", "warn");
        if (inpCookies) inpCookies.focus();
        return;
      }
      try {
        const txt = await navigator.clipboard.readText();
        if (!txt || !txt.trim()) {
          showToast("Clipboard đang trống. Hãy bấm '📋 Copy Cookie' trên tiện ích Chrome trước.", "warn");
          return;
        }
        if (inpCookies) inpCookies.value = txt.trim();
        showToast("Đã dán chuỗi Cookie từ Clipboard.");
      } catch {
        showToast("Trình duyệt chặn đọc Clipboard — hãy bấm Ctrl+V vào ô Cookie.", "warn");
        if (inpCookies) inpCookies.focus();
      }
    };
  }

  if (btnSubmit) {
    btnSubmit.onclick = async () => {
      const cookies = (inpCookies?.value || "").trim();
      if (!cookies) {
        showToast("Hãy dán chuỗi Cookie Gemini Web trước khi khởi động.", "warn");
        if (inpCookies) inpCookies.focus();
        return;
      }
      const chosenNum = Number(selSlot?.value || 0);
      const slotObj = slotsData.find((s) => Number(s.slot) === chosenNum);
      const overwrite = Boolean(slotObj && slotObj.has_cookie);
      const authUser = (inpAuthUser?.value || "").trim();
      const chosenRole = (selAddRole?.value || "full").trim().toLowerCase();
      const chosenLabel = (inpAddLabel?.value || "").trim();
      const autoScale = Boolean(chkAutoScale?.checked);

      btnSubmit.disabled = true;
      btnSubmit.dataset.submitting = "1";
      btnSubmit.textContent = "⏳ Đang khởi chạy container & kiểm tra model (5–20s)...";
      if (banner) {
        banner.className = "rpd-probe-banner";
        banner.textContent = `⏳ Đang tạo ${slotObj ? slotObj.env_name : "proxy.env"}, chạy container Docker và xác thực với Google Web...`;
      }
      try {
        const res = await api("/api/provider/proxy-accounts/add", {
          method: "POST",
          body: JSON.stringify({
            slot: chosenNum || undefined,
            cookies,
            auth_user: authUser,
            role: chosenRole,
            label: chosenLabel,
            overwrite,
            auto_add_to_config: autoScale,
            auto_scale_workers: autoScale,
            probe: true,
          }),
        });
        if (inpCookies) inpCookies.value = "";
        store.LLM_PROVIDER = res.llm_provider || "openai_compat";
        if (res.provider_info) store.PROVIDER_INFO = res.provider_info;
        if (res.probe) store.PROXY_PROBE = res.probe;
        if (Array.isArray(res.live_endpoints)) store.PROXY_ENDPOINTS = res.live_endpoints;
        syncProviderBarUI(store.LLM_PROVIDER, store.PROVIDER_INFO, store.PROXY_PROBE);
        _renderProxyModalAccountsList();
        if (typeof _onProxyLockChanged === "function") {
          _onProxyLockChanged(res);
        }
        modal.classList.add("hidden");
        const mw = res.provider_info?.max_workers || res.pool_scaling?.max_workers || "";
        const mwNote = mw ? ` · trần ${mw} luồng` : "";
        showToast(
          `✓ Đã khởi động ${res.label || `TK #${res.slot}`} (${(res.models || []).length} model${mwNote})! Tiện ích Chrome sẽ tự đồng bộ phiên.`
        );
        if (Array.isArray(res.warnings) && res.warnings.length > 0) {
          showToast(res.warnings[0], "warn");
        }
        if (typeof onAdded === "function") {
          await onAdded(res);
        }
      } catch (err) {
        if (banner) {
          banner.className = "rpd-probe-banner is-err";
          banner.textContent = `✗ ${err.message}`;
        }
        showToast(`Không thể thêm tài khoản Proxy: ${err.message}`, "error");
      } finally {
        delete btnSubmit.dataset.submitting;
        btnSubmit.disabled = false;
        syncSelectedSlotUI();
      }
    };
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
      if ($("chk-proxy-pro-judge-backfill")) $("chk-proxy-pro-judge-backfill").checked = Boolean(oc.allow_pro_judge_backfill);
      const sysAsUserOn = oc.send_system_as_user !== false;
      if ($("chk-proxy-sys-as-user")) $("chk-proxy-sys-as-user").checked = sysAsUserOn;
      if ($("proxy-sys-as-user-warn")) $("proxy-sys-as-user-warn").classList.toggle("hidden", sysAsUserOn);
      const effLe = _resolveEffectiveProxyEffort(oc, "label_extract", oc.model);
      const effAbs = _resolveEffectiveProxyEffort(oc, "abstract", oc.model);
      if ($("sel-proxy-effort-le")) $("sel-proxy-effort-le").value = effLe;
      if ($("sel-proxy-effort-abs")) $("sel-proxy-effort-abs").value = effAbs;
      if ($("inp-proxy-outage-threshold")) {
        $("inp-proxy-outage-threshold").value = String(oc.model_outage_threshold ?? 0);
      }
      if ($("inp-proxy-outage-cooldown-min")) {
        const cdSec = Number(oc.model_outage_cooldown_s ?? 600);
        const cdMin = Math.max(1, Math.round(cdSec / 60));
        $("inp-proxy-outage-cooldown-min").value = String(cdMin);
      }

      if (data.provider_info) store.PROVIDER_INFO = data.provider_info;
      if (Array.isArray(data.live_endpoints)) store.PROXY_ENDPOINTS = data.live_endpoints;
      if (Array.isArray(data.model_outages)) store.PROXY_MODEL_OUTAGES = data.model_outages;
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

  const btnSyncChrome = $("btn-proxy-modal-sync-chrome");
  if (btnSyncChrome) {
    btnSyncChrome.onclick = async () => {
      await syncProxyChromeDbsc(btnSyncChrome, async (res) => {
        if (res?.provider_status?.probe) {
          _renderProxyModalProbe(res.provider_status.probe);
        } else {
          await refreshModalData();
        }
        if (typeof onAfterSave === "function") {
          await onAfterSave();
        }
      });
    };
  }

  const btnAddAccount = $("btn-proxy-modal-add-account");
  if (btnAddAccount) {
    btnAddAccount.onclick = () => {
      openProxyAddAccountModal(async () => {
        await refreshModalData();
        if (typeof onAfterSave === "function") {
          await onAfterSave();
        }
      });
    };
  }

  const btnScanPorts = $("btn-proxy-scan-ports");
  if (btnScanPorts) {
    btnScanPorts.onclick = async () => {
      btnScanPorts.disabled = true;
      btnScanPorts.textContent = "⏳ Đang quét :4981–:4988...";
      try {
        const res = await api("/api/provider/proxy-accounts/slots?probe=1&docker=0");
        const onlineUrls = Array.isArray(res.online_urls) ? res.online_urls : [];
        if (!onlineUrls.length) {
          showToast(
            "Không phát hiện container Proxy nào đang chạy trên :4981–:4988. Hãy bật start_proxy.bat hoặc bấm ➕ Thêm tài khoản mới.",
            "warn"
          );
          return;
        }
        const curRaw = ($("inp-proxy-base-url")?.value || "").trim();
        const curList = curRaw
          .split(/[\r\n,]+/)
          .map((s) => s.trim().replace(/\/+$/, ""))
          .filter(Boolean);
        const merged = Array.from(new Set([...curList, ...onlineUrls]));
        const addedCount = merged.length - curList.length;
        if ($("inp-proxy-base-url")) {
          $("inp-proxy-base-url").value = merged.join("\n");
        }
        const workersInp = $("inp-proxy-workers");
        if (workersInp) {
          const curW = Number(workersInp.value || 1);
          const targetW = Math.min(8, Math.max(curW, merged.length));
          workersInp.value = String(targetW);
        }
        if (addedCount > 0) {
          showToast(
            `🔍 Phát hiện thêm ${addedCount} cổng Proxy đang chạy (tổng ${merged.length} cổng). Bấm 💾 Lưu cấu hình để áp dụng.`
          );
        } else {
          showToast(`✓ Đã có đủ toàn bộ ${onlineUrls.length} cổng Proxy đang chạy trong danh sách.`);
        }
      } catch (err) {
        showToast(`Lỗi quét cổng Proxy: ${err.message}`, "error");
      } finally {
        btnScanPorts.disabled = false;
        btnScanPorts.textContent = "🔍 Quét cổng đang chạy";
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
          model_outage_threshold: Number($("inp-proxy-outage-threshold")?.value ?? 0),
          model_outage_cooldown_s: Math.max(0, Number($("inp-proxy-outage-cooldown-min")?.value ?? 10)) * 60,
          strict_model: Boolean($("chk-proxy-strict-model")?.checked),
          require_reasoning: Boolean($("chk-proxy-require-reasoning")?.checked),
          retry_until_draft: Boolean($("chk-proxy-retry-until-draft")?.checked),
          allow_pro_judge_backfill: Boolean($("chk-proxy-pro-judge-backfill")?.checked),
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
        if (Array.isArray(res.model_outages)) {
          store.PROXY_MODEL_OUTAGES = res.model_outages;
        } else {
          store.PROXY_MODEL_OUTAGES = [];
        }
        _renderProxyModalProbe(res.probe || null);
        _renderProxyModalAccountsList();
        syncProviderBarUI(store.LLM_PROVIDER, store.PROVIDER_INFO, store.PROXY_PROBE);
        if (typeof _onProxyLockChanged === "function") {
          _onProxyLockChanged(res);
        }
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
