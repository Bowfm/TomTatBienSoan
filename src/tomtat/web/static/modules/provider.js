// Điều khiển chuyển nhanh nguồn AI (Google AI Studio <-> Proxy OpenAI-Compatible) & Hộp thoại Cấu hình Proxy
import { store } from "./state.js";
import { $, api, escapeHtml, showToast } from "./utils.js";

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
  if (urls.length <= 1) {
    return _hostOfUrl(urls[0]);
  }
  const ports = urls.map((u) => {
    try {
      const parsed = new URL(String(u));
      return parsed.port ? `:${parsed.port}` : (parsed.host || u);
    } catch {
      return _hostOfUrl(u);
    }
  });
  return `${urls.length} tài khoản (${ports.join(", ")})`;
}

function _disabledKindVi(kind) {
  const k = String(kind || "").toLowerCase();
  if (k === "missing_reasoning") return "Thiếu Thinking";
  if (k === "downgrade") return "Hạ cấp model";
  if (k === "session_expired") return "Hết cookie";
  if (k === "auth") return "Lỗi xác thực";
  if (k === "connection") return "Mất kết nối";
  return k || "Tạm cách ly";
}

export function renderProxyLiveAccounts(endpoints = null) {
  const box = $("proxy-live-accounts");
  if (!box) return;
  const list = Array.isArray(endpoints) ? endpoints : (store.PROXY_ENDPOINTS || []);
  if (!list.length || store.LLM_PROVIDER !== "openai_compat") {
    box.innerHTML = "";
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  box.innerHTML = list
    .map((ep, i) => {
      const tag = ep.short_label || `TK#${i + 1} :${_hostOfUrl(ep.base_url)}`;
      if (ep.active_stem) {
        const stp = ep.active_step ? ` · ${ep.active_step}` : "";
        const mod = ep.active_model ? ` · ${ep.active_model}` : "";
        const tip = `${tag} (${ep.base_url || ""}) — Đang xử lý ${ep.active_stem}.docx${stp}${mod}`;
        return `<span class="rpd-pill rpd-active proxy-acc-pill" title="${escapeHtml(tip)}">⚡ ${escapeHtml(tag)} → ${escapeHtml(ep.active_stem)}.docx</span>`;
      }
      if (ep.disabled && ep.fully_disabled === false) {
        const why = _disabledKindVi(ep.disabled_kind);
        const disMods = Array.isArray(ep.disabled_models) && ep.disabled_models.length
          ? ` (${ep.disabled_models.join(", ")})`
          : "";
        const tip = `${tag} (${ep.base_url || ""}) — Đã chuyển sang model dự phòng vì ${why}${disMods}: ${ep.disabled_reason || ""}`;
        return `<span class="rpd-pill rpd-warn proxy-acc-pill" title="${escapeHtml(tip)}">⚠️ ${escapeHtml(tag)} (dự phòng)</span>`;
      }
      if (ep.disabled) {
        const why = _disabledKindVi(ep.disabled_kind);
        const tip = `${tag} (${ep.base_url || ""}) — Đang bị cách ly: ${ep.disabled_reason || why}`;
        return `<span class="rpd-pill rpd-exhausted proxy-acc-pill" title="${escapeHtml(tip)}">⛔ ${escapeHtml(tag)}: ${escapeHtml(why)}</span>`;
      }
      const cdRem = Number(ep.cooldown_remaining_s || 0);
      if (cdRem > 0) {
        const sec = Math.ceil(cdRem);
        const tip = `${tag} (${ep.base_url || ""}) — Đang hạ nhiệt giới hạn tốc độ Google Web (còn ${sec}s)`;
        return `<span class="rpd-pill rpd-warn proxy-acc-pill" title="${escapeHtml(tip)}">⏳ ${escapeHtml(tag)} (hạ nhiệt ${sec}s)</span>`;
      }
      const tip = `${tag} (${ep.base_url || ""}) — Sẵn sàng (đang rảnh)`;
      return `<span class="rpd-pill rpd-ok proxy-acc-pill" title="${escapeHtml(tip)}">✓ ${escapeHtml(tag)} (rảnh)</span>`;
    })
    .join("");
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
  }
}

function _renderProxyHealthPill(probe) {
  const el = $("proxy-health-pill");
  if (!el) return;
  el.classList.remove("rpd-ok", "rpd-active", "rpd-warn", "rpd-exhausted");
  if (!probe) {
    el.classList.add("rpd-ok");
    el.textContent = "Chưa kiểm tra";
    el.title = "Bấm 'Kiểm tra Proxy' để kiểm tra kết nối tới gemini-web-to-api";
    return;
  }
  const eps = Array.isArray(probe.endpoints) ? probe.endpoints : [];
  const totalEp = Number(probe.total_endpoints || eps.length || 1);
  const healthyEp = Number(probe.healthy_endpoints ?? (probe.ok ? totalEp : 0));
  const epDetailLines = eps.map((e) => {
    const lbl = e.label || _hostOfUrl(e.base_url);
    if (e.ok) {
      const ms = e.latency_ms != null ? `${e.latency_ms}ms` : "";
      return `✓ ${lbl}: ${(e.remote_models || []).length} model${ms ? ` (${ms})` : ""}`;
    }
    return `✗ ${lbl}: ${e.error || "Lỗi kết nối"}`;
  });

  if (probe.ok) {
    const nModels = Array.isArray(probe.remote_models) ? probe.remote_models.length : 0;
    const ms = probe.latency_ms != null ? ` · ${probe.latency_ms}ms` : "";
    if (totalEp > 1 && healthyEp < totalEp) {
      el.classList.add("rpd-warn");
      el.textContent = `⚠️ Online ${healthyEp}/${totalEp} tk (${totalEp - healthyEp} lỗi)`;
      el.title = epDetailLines.join("\n") || probe.partial_warning || "";
    } else if (probe.model_matched === false) {
      el.classList.add("rpd-warn");
      el.textContent = totalEp > 1
        ? `⚠️ Online ${healthyEp}/${totalEp} tk (lệch model)`
        : `⚠️ Online (${nModels} model${ms} · lệch tên model)`;
      el.title = (epDetailLines.length ? epDetailLines.join("\n") + "\n" : "")
        + `Proxy trả về: ${(probe.remote_models || []).join(", ")}. Hãy mở 'Cấu hình Proxy' để chọn đúng tên model.`;
    } else {
      el.classList.add("rpd-active");
      el.textContent = totalEp > 1
        ? `✓ Online ${healthyEp}/${totalEp} tk (${nModels} model${ms})`
        : `✓ Online (${nModels} model${ms})`;
      el.title = epDetailLines.length
        ? epDetailLines.join("\n")
        : `Model khả dụng trên Proxy: ${(probe.remote_models || []).join(", ")}`;
    }
  } else {
    el.classList.add("rpd-exhausted");
    if (totalEp > 1) {
      el.textContent = `✗ Offline 0/${totalEp} tk`;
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
    if (!silent && data.probe) {
      if (data.probe.ok) {
        const listStr = (data.probe.remote_models || []).join(", ");
        if (data.probe.model_matched === false) {
          showToast(
            `Proxy đã kết nối nhưng model '${data.probe.configured_model}' chưa khớp danh sách (${listStr}). Hãy mở Cấu hình Proxy để chọn đúng tên.`,
            "warn"
          );
        } else {
          showToast(`Kết nối Proxy thành công (${data.probe.latency_ms}ms): ${listStr}`);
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
    syncProviderBarUI(store.LLM_PROVIDER, store.PROVIDER_INFO, store.PROXY_PROBE);

    if (typeof onAfterSwitch === "function") {
      await onAfterSwitch();
    }

    if (norm === "openai_compat") {
      if (res.probe && res.probe.ok) {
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

function _ensureProxyModalDom() {
  let modal = $("proxy-config-modal");
  if (modal) return modal;

  modal = document.createElement("div");
  modal.id = "proxy-config-modal";
  modal.className = "modal hidden";
  modal.innerHTML = `
    <div class="modal-backdrop" id="proxy-modal-close-bg"></div>
    <div class="modal-box" style="width:min(680px,94vw)">
      <div class="modal-header">
        <h3>⚙️ Cấu hình Proxy OpenAI-Compatible (gemini-web-to-api)</h3>
        <button id="btn-close-proxy-modal" type="button" class="btn btn-sm">Đóng</button>
      </div>
      <div class="modal-body" id="proxy-modal-body">
        <div id="proxy-modal-banner" class="rpd-probe-banner">Đang kiểm tra kết nối tới Proxy...</div>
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
          Cấu hình được lưu vào <code>config.local.yaml</code> (không bị ghi đè khi cập nhật mã nguồn, không ảnh hưởng <code>config.yaml</code> và <code>api_keys.txt</code>).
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
  if (probe.ok) {
    const models = Array.isArray(probe.remote_models) ? probe.remote_models : [];
    const ms = probe.latency_ms != null ? ` (${probe.latency_ms}ms)` : "";
    const eps = Array.isArray(probe.endpoints) ? probe.endpoints : [];
    const totalEp = Number(probe.total_endpoints || eps.length || 1);
    const healthyEp = Number(probe.healthy_endpoints ?? totalEp);
    const epSummary = totalEp > 1
      ? " — " + eps.map((e) => `${e.ok ? "✓" : "✗"} ${_hostOfUrl(e.base_url)}${e.ok ? ` (${(e.remote_models || []).length} model)` : ` (${e.error || "lỗi"})`}`).join(" · ")
      : "";
    if (totalEp > 1 && healthyEp < totalEp) {
      banner.classList.add("is-warn");
      banner.textContent = `⚠️ Online ${healthyEp}/${totalEp} tài khoản Proxy${ms}${epSummary}`;
    } else if (probe.model_matched === false) {
      banner.classList.add("is-warn");
      banner.textContent = `⚠️ Đã kết nối Proxy${ms}, nhưng model '${probe.configured_model}' chưa khớp danh sách khả dụng. Hãy bấm chọn 1 model bên dưới.${epSummary}`;
    } else {
      banner.classList.add("is-ok");
      banner.textContent = totalEp > 1
        ? `✓ Đã kết nối đủ ${healthyEp}/${totalEp} tài khoản Proxy${ms} — phát hiện ${models.length} model khả dụng${epSummary}`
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

      store.PROXY_PROBE = data.probe || null;
      _renderProxyModalProbe(data.probe || null);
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
        _renderProxyModalProbe(res.probe || null);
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
