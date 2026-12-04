// TomTatBienSoan — Chrome MV3 Background Service Worker
// Tự động giữ phiên Chrome DBSC và đẩy Cookie Gemini Web sang container Proxy cục bộ (/admin/cookies).

const KEEPALIVE_ALARM = "gemini-cookie-keepalive";
const WATCHED_COOKIE_NAMES = new Set([
  "__Secure-1PSIDTS",
  "__Secure-1PSIDRTS",
  "__Secure-1PSID",
  "__Secure-1PSIDCC",
  "__Secure-3PSIDTS",
  "__Secure-3PSIDCC",
  "SIDCC",
  "OSID",
  "__Secure-OSID",
]);

let debounceTimer = null;
let syncInFlight = null;

async function loadDefaults() {
  const url = chrome.runtime.getURL("defaults.json");
  const resp = await fetch(url);
  if (!resp.ok) {
    throw new Error("Không đọc được defaults.json trong thư mục extension.");
  }
  return await resp.json();
}

async function getConfig() {
  const defs = await loadDefaults();
  const saved = await chrome.storage.local.get([
    "mode",
    "apiKey",
    "lastMatchedId",
    "enabled",
  ]);
  return {
    apiKey: (saved.apiKey || defs.apiKey || "").trim(),
    endpoints: Array.isArray(defs.endpoints) ? defs.endpoints : [],
    keepaliveMinutes: Number(defs.keepaliveMinutes || 15),
    mode: saved.mode || "auto", // "auto" | "acc1" .. "acc8"
    lastMatchedId: saved.lastMatchedId || "",
    enabled: saved.enabled !== false,
  };
}

async function sha256Prefix12(text) {
  const data = new TextEncoder().encode(text);
  const hashBuf = await crypto.subtle.digest("SHA-256", data);
  const hex = Array.from(new Uint8Array(hashBuf))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
  return hex.slice(0, 12);
}

async function collectGeminiCookies() {
  // Đọc theo https://gemini.google.com/app để lấy đủ cả cookie phạm vi /app (OSID, COMPASS)
  // lẫn cookie non-Secure trên .google.com (SID, HSID, SSID, APISID, SAPISID, SIDCC, NID)
  // nhờ host_permissions "*://*.google.com/*" trong manifest.json (BUG-102).
  const raw = await chrome.cookies.getAll({ url: "https://gemini.google.com/app" });
  // Khi trùng tên giữa .google.com và gemini.google.com, ưu tiên domain/path cụ thể hơn
  const byName = new Map();
  for (const ck of raw) {
    if (!ck || !ck.name) continue;
    const prev = byName.get(ck.name);
    if (!prev) {
      byName.set(ck.name, ck);
      continue;
    }
    const curSpec = (ck.domain || "").length * 100 + (ck.path || "").length;
    const prevSpec = (prev.domain || "").length * 100 + (prev.path || "").length;
    if (curSpec >= prevSpec) {
      byName.set(ck.name, ck);
    }
  }
  const psid = (byName.get("__Secure-1PSID")?.value || "").trim();
  const psidts = (byName.get("__Secure-1PSIDTS")?.value || "").trim();
  const sid = (byName.get("SID")?.value || "").trim();
  const header = Array.from(byName.values())
    .map((c) => `${c.name}=${c.value}`)
    .join("; ");
  return {
    header,
    count: byName.size,
    psid,
    psidts,
    hasSid: Boolean(sid),
    fingerprint: psid ? await sha256Prefix12(psid) : "",
  };
}

async function fetchWithTimeout(url, options = {}, timeoutMs = 6000) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    return await fetch(url, { ...options, signal: ctrl.signal });
  } finally {
    clearTimeout(timer);
  }
}

async function probeEndpointStatus(ep, apiKey) {
  try {
    const resp = await fetchWithTimeout(
      `${ep.url}/admin/cookies`,
      {
        method: "GET",
        headers: { Authorization: `Bearer ${apiKey}` },
      },
      2500
    );
    const data = await resp.json().catch(() => ({}));
    return {
      ep,
      reachable: true,
      httpStatus: resp.status,
      fingerprint: data.psid_fingerprint || "",
      source: data.source || "",
      updatedAt: data.updated_at || "",
      cacheAgeSeconds: data.cache_age_seconds ?? null,
    };
  } catch (err) {
    return {
      ep,
      reachable: false,
      httpStatus: 0,
      fingerprint: "",
      error: String(err?.message || err),
    };
  }
}

async function triggerBrowserDbscRefresh() {
  // Gửi 1 yêu cầu GET nhẹ có credentials:"include" để bộ máy DBSC/TPM nội bộ của Chrome
  // tự gia hạn __Secure-1PSIDTS trước khi hết hạn ~1–2 tiếng (ngay cả khi không mở tab Gemini).
  try {
    const resp = await fetchWithTimeout(
      "https://gemini.google.com/app?hl=en",
      {
        method: "GET",
        credentials: "include",
        cache: "no-store",
      },
      12000
    );
    // Đọc bỏ để kết nối đóng sạch
    try {
      await resp.arrayBuffer();
    } catch (_) {}
  } catch (_) {
    // Bỏ qua lỗi mạng tạm thời, vẫn tiếp tục đọc cookie hiện có
  }
}

function setBadge(text, color) {
  try {
    chrome.action.setBadgeText({ text });
    chrome.action.setBadgeBackgroundColor({ color });
  } catch (_) {}
}

function badgeForEndpoint(epId) {
  const m = /^acc(\d+)$/i.exec(String(epId || ""));
  if (m) return m[1];
  return "OK";
}

async function saveLastState(patch) {
  const prev = (await chrome.storage.local.get("lastState")).lastState || {};
  const next = { ...prev, ...patch, checkedAt: new Date().toISOString() };
  await chrome.storage.local.set({ lastState: next });
  return next;
}

async function resolveTargetEndpoint(cfg, localFingerprint) {
  if (cfg.mode !== "auto") {
    const pinned = cfg.endpoints.find((e) => e.id === cfg.mode);
    return { target: pinned || null, reason: pinned ? "pinned" : "invalid_pin", probes: [] };
  }
  // Ưu tiên kiểm tra duy nhất cổng đã từng khớp của profile này trước để tránh
  // gửi fan-out tới tất cả container mỗi lần sự kiện cookie đổi.
  if (cfg.lastMatchedId) {
    const rememberedEp = cfg.endpoints.find((e) => e.id === cfg.lastMatchedId);
    if (rememberedEp) {
      const rp = await probeEndpointStatus(rememberedEp, cfg.apiKey);
      if (rp.reachable && (!rp.fingerprint || !localFingerprint || rp.fingerprint === localFingerprint)) {
        const matchType = rp.fingerprint && rp.fingerprint === localFingerprint
          ? "fingerprint_match"
          : "remembered_profile";
        return { target: rememberedEp, reason: matchType, probes: [rp] };
      }
    }
  }
  const probes = await Promise.all(
    cfg.endpoints.map((ep) => probeEndpointStatus(ep, cfg.apiKey))
  );
  // 1. Ưu tiên khớp chính xác SHA-256 fingerprint của __Secure-1PSID
  if (localFingerprint) {
    const exact = probes.find((p) => p.reachable && p.fingerprint === localFingerprint);
    if (exact) {
      await chrome.storage.local.set({ lastMatchedId: exact.ep.id });
      return { target: exact.ep, reason: "fingerprint_match", probes };
    }
  }
  // 2. Nếu trước đó profile Chrome này đã từng khớp 1 cổng (nay cổng đó mới restart/hết phiên)
  if (cfg.lastMatchedId) {
    const remembered = probes.find((p) => p.ep.id === cfg.lastMatchedId && p.reachable);
    if (remembered) {
      return { target: remembered.ep, reason: "remembered_profile", probes };
    }
  }
  return { target: null, reason: "no_match", probes };
}

async function performSync({ triggerRefresh = false, reason = "manual" } = {}) {
  if (syncInFlight) {
    return await syncInFlight;
  }
  syncInFlight = (async () => {
    const cfg = await getConfig();
    const isExplicitTrigger = reason === "manual" || reason === "autosync";
    if (!cfg.enabled && !isExplicitTrigger) {
      return await saveLastState({ ok: true, status: "paused", message: "Đang tạm tắt tự động đồng bộ." });
    }
    if (!cfg.apiKey) {
      setBadge("KEY", "#dc2626");
      return await saveLastState({ ok: false, status: "error", message: "Thiếu GEMINI_COOKIE_API_KEY trong defaults.json." });
    }

    if (triggerRefresh) {
      await triggerBrowserDbscRefresh();
      await new Promise((r) => setTimeout(r, 1200));
    }

    let ck = await collectGeminiCookies();
    if (!ck.psid || !ck.psidts) {
      setBadge("OUT", "#d97706");
      return await saveLastState({
        ok: false,
        status: "not_logged_in",
        localFingerprint: ck.fingerprint,
        cookieCount: ck.count,
        message: "Profile Chrome này chưa đăng nhập gemini.google.com (thiếu __Secure-1PSID / __Secure-1PSIDTS).",
      });
    }
    if (!ck.hasSid) {
      setBadge("PERM", "#d97706");
      return await saveLastState({
        ok: false,
        status: "error",
        localFingerprint: ck.fingerprint,
        cookieCount: ck.count,
        message: `Chỉ đọc được ${ck.count} cookies (thiếu SID/HSID/SSID). Hãy bấm Tải lại (↻) tiện ích trong chrome://extensions để cấp quyền *://*.google.com/*.`,
      });
    }

    // Với sự kiện tự động khi Chrome đổi cookie phụ (SIDCC/1PSIDCC...), bỏ qua nếu cặp
    // __Secure-1PSID + __Secure-1PSIDTS không đổi và mới đồng bộ thành công trong vòng 5 phút.
    let pairDigest = await sha256Prefix12(`${ck.psid}|${ck.psidts}`);
    if (String(reason || "").startsWith("cookie:")) {
      const prev = (await chrome.storage.local.get("lastState")).lastState || {};
      const lastOkMs = prev.lastSyncAt ? Date.parse(prev.lastSyncAt) : 0;
      if (prev.ok && prev.lastSyncedPair === pairDigest && lastOkMs > 0 && Date.now() - lastOkMs < 5 * 60 * 1000) {
        return prev;
      }
    }

    const { target, reason: matchReason, probes } = await resolveTargetEndpoint(cfg, ck.fingerprint);
    if (!target) {
      const onlineLabels = probes.filter((p) => p.reachable).map((p) => p.ep.label);
      setBadge("?", "#d97706");
      return await saveLastState({
        ok: false,
        status: "unmatched",
        localFingerprint: ck.fingerprint,
        cookieCount: ck.count,
        message: onlineLabels.length
          ? `Không tự khớp được tài khoản (${ck.fingerprint}) với ${onlineLabels.join(", ")}. Nếu đây là tài khoản mới, bấm "📋 Copy Cookie" rồi thêm trong Web UI → Cấu hình Proxy.`
          : "Không kết nối được tới container Proxy nào (4981–4988). Hãy kiểm tra Docker đang chạy.",
      });
    }

    const pushToProxy = async (cookieSnap) => {
      const resp = await fetchWithTimeout(
        `${target.url}/admin/cookies`,
        {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Authorization: `Bearer ${cfg.apiKey}`,
          },
          body: JSON.stringify({ cookies: cookieSnap.header }),
        },
        20000
      );
      const rawText = await resp.text().catch(() => "");
      let data = {};
      try {
        data = rawText ? JSON.parse(rawText) : {};
      } catch (_) {
        data = {};
      }
      return { resp, rawText, data };
    };

    try {
      let { resp, rawText, data } = await pushToProxy(ck);
      // Khi Chrome profile vừa mở lại sau nhiều giờ ngủ, bộ máy DBSC đôi khi cần thêm ~2s
      // để hoàn tất challenge TPM và ghi __Secure-1PSIDTS mới vào kho cookie. Nếu lần đẩy đầu
      // bị Google từ chối (HTTP 400) trong chế độ làm mới DBSC, thử lại đúng 1 nhịp.
      if (!resp.ok && resp.status === 400 && triggerRefresh) {
        await new Promise((r) => setTimeout(r, 2000));
        await triggerBrowserDbscRefresh();
        await new Promise((r) => setTimeout(r, 1200));
        const refreshedCk = await collectGeminiCookies();
        if (refreshedCk.psid && refreshedCk.psidts && refreshedCk.hasSid) {
          ck = refreshedCk;
          pairDigest = await sha256Prefix12(`${ck.psid}|${ck.psidts}`);
          ({ resp, rawText, data } = await pushToProxy(ck));
        }
      }
      if (!resp.ok) {
        setBadge("ERR", "#dc2626");
        const errDetail =
          data.error ||
          data.message ||
          (rawText ? rawText.trim().slice(0, 140) : "") ||
          (resp.status === 429 ? "Vượt giới hạn tần suất (Too Many Requests), hãy thử lại sau vài giây" : "lỗi không rõ");
        return await saveLastState({
          ok: false,
          status: "error",
          targetId: target.id,
          targetLabel: target.label,
          localFingerprint: ck.fingerprint,
          cookieCount: ck.count,
          message: `Proxy ${target.label} từ chối (HTTP ${resp.status}): ${errDetail}`,
        });
      }

      const st = data.status || "updated";
      setBadge(badgeForEndpoint(target.id), "#16a34a");
      return await saveLastState({
        ok: true,
        status: st,
        matchReason,
        targetId: target.id,
        targetLabel: target.label,
        localFingerprint: ck.fingerprint,
        lastSyncedPair: pairDigest,
        cookieCount: ck.count,
        proxyUpdatedAt: data.updated_at || "",
        lastSyncAt: new Date().toISOString(),
        message:
          st === "updated"
            ? `Đã cập nhật cookie mới sang ${target.label} (${ck.count} cookies).`
            : `Cookie trên ${target.label} vẫn đang mới nhất (noop).`,
      });
    } catch (err) {
      setBadge("OFF", "#dc2626");
      return await saveLastState({
        ok: false,
        status: "offline",
        targetId: target.id,
        targetLabel: target.label,
        localFingerprint: ck.fingerprint,
        cookieCount: ck.count,
        message: `Không gọi được ${target.label}: ${String(err?.message || err)}`,
      });
    }
  })();

  try {
    return await syncInFlight;
  } finally {
    syncInFlight = null;
  }
}

async function finishAutoSyncTab(sender, { ok = false, minimize = true } = {}) {
  if (!ok || !sender || !sender.tab || sender.tab.id == null) {
    return "kept_open";
  }
  const tabId = sender.tab.id;
  const windowId = sender.tab.windowId;
  try {
    if (windowId != null && chrome.tabs && typeof chrome.tabs.query === "function") {
      const tabs = await chrome.tabs.query({ windowId });
      if (Array.isArray(tabs) && tabs.length > 1) {
        // Profile đã mở sẵn các tab làm việc khác -> tự đóng sạch tab kích hoạt thừa
        setTimeout(() => {
          try {
            chrome.tabs.remove(tabId).catch?.(() => {});
          } catch (_) {}
        }, 500);
        return "closed_tab";
      }
    }
    if (minimize && windowId != null && chrome.windows && typeof chrome.windows.update === "function") {
      // Profile vừa mới bật lên (chỉ có 1 tab trạng thái) -> giữ sống để alarm DBSC 15p chạy ngầm,
      // đồng thời thu nhỏ gọn xuống taskbar để không che màn hình.
      setTimeout(() => {
        try {
          chrome.windows.update(windowId, { state: "minimized" }).catch?.(() => {});
        } catch (_) {}
      }, 700);
      return "minimized";
    }
  } catch (_) {
    // Bỏ qua nếu cửa sổ/tab đã bị người dùng đóng trước đó
  }
  return "kept_open";
}

async function ensureAlarm() {
  const cfg = await getConfig().catch(() => ({ keepaliveMinutes: 15 }));
  const period = Math.max(5, Number(cfg.keepaliveMinutes || 15));
  await chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: period });
}

chrome.runtime.onInstalled.addListener(async () => {
  await ensureAlarm();
  await performSync({ triggerRefresh: false, reason: "installed" });
});

chrome.runtime.onStartup.addListener(async () => {
  await ensureAlarm();
  await performSync({ triggerRefresh: true, reason: "startup" });
});

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm?.name === KEEPALIVE_ALARM) {
    await performSync({ triggerRefresh: true, reason: "keepalive" });
  }
});

chrome.cookies.onChanged.addListener((changeInfo) => {
  if (changeInfo.removed) return;
  const ck = changeInfo.cookie;
  if (!ck || !ck.domain || !ck.domain.endsWith("google.com")) return;
  if (!WATCHED_COOKIE_NAMES.has(ck.name)) return;

  if (debounceTimer) clearTimeout(debounceTimer);
  debounceTimer = setTimeout(() => {
    debounceTimer = null;
    performSync({ triggerRefresh: false, reason: `cookie:${ck.name}` });
  }, 4000);
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || typeof msg !== "object") return false;
  if (msg.type === "AUTO_SYNC_TRIGGER") {
    (async () => {
      try {
        await ensureAlarm();
        const state = await performSync({ triggerRefresh: true, reason: "autosync" });
        const action = await finishAutoSyncTab(sender, {
          ok: Boolean(state?.ok),
          minimize: msg.minimize !== false,
        });
        sendResponse({ ok: Boolean(state?.ok), state, action });
      } catch (err) {
        sendResponse({
          ok: false,
          error: String(err?.message || err),
          action: "kept_open",
        });
      }
    })();
    return true;
  }
  if (msg.type === "GET_STATUS") {
    (async () => {
      const cfg = await getConfig();
      const stored = await chrome.storage.local.get("lastState");
      const probes = await Promise.all(
        cfg.endpoints.map((ep) => probeEndpointStatus(ep, cfg.apiKey))
      );
      const ck = await collectGeminiCookies();
      sendResponse({
        cfg: { mode: cfg.mode, enabled: cfg.enabled, endpoints: cfg.endpoints, keepaliveMinutes: cfg.keepaliveMinutes },
        lastState: stored.lastState || null,
        localFingerprint: ck.fingerprint,
        hasSessionCookies: Boolean(ck.psid && ck.psidts),
        cookieCount: ck.count,
        probes,
      });
    })();
    return true;
  }
  if (msg.type === "GET_COOKIE_HEADER") {
    (async () => {
      try {
        if (msg.refresh) {
          await triggerBrowserDbscRefresh();
          await new Promise((r) => setTimeout(r, 800));
        }
        const ck = await collectGeminiCookies();
        if (!ck.psid || !ck.psidts) {
          sendResponse({
            ok: false,
            error: "Profile Chrome này chưa đăng nhập gemini.google.com (thiếu __Secure-1PSID / __Secure-1PSIDTS).",
          });
          return;
        }
        if (!ck.hasSid) {
          sendResponse({
            ok: false,
            error: `Chỉ đọc được ${ck.count} cookies (thiếu SID/HSID/SSID). Hãy bấm Tải lại (↻) tiện ích trong chrome://extensions rồi thử lại.`,
          });
          return;
        }
        sendResponse({
          ok: true,
          header: ck.header,
          count: ck.count,
          fingerprint: ck.fingerprint,
        });
      } catch (err) {
        sendResponse({ ok: false, error: String(err?.message || err) });
      }
    })();
    return true;
  }
  if (msg.type === "SYNC_NOW") {
    performSync({ triggerRefresh: Boolean(msg.refresh), reason: "manual" }).then((state) => {
      sendResponse({ ok: true, state });
    });
    return true;
  }
  if (msg.type === "SET_CONFIG") {
    (async () => {
      const patch = {};
      if (typeof msg.mode === "string") patch.mode = msg.mode;
      if (typeof msg.enabled === "boolean") patch.enabled = msg.enabled;
      await chrome.storage.local.set(patch);
      await ensureAlarm();
      const state = await performSync({ triggerRefresh: false, reason: "config_change" });
      sendResponse({ ok: true, state });
    })();
    return true;
  }
  return false;
});
