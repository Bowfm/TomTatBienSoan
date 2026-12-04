const $ = (id) => document.getElementById(id);

const COPY_BTN_ORIG_TEXT = "📋 Copy Cookie (để thêm TK mới)";
let cachedCookieSnapshot = null;
let copyBtnResetTimer = null;

function fmtTime(iso) {
  if (!iso) return "—";
  try {
    return new Date(iso).toLocaleTimeString("vi-VN");
  } catch {
    return iso;
  }
}

function shortPort(url) {
  try {
    const u = new URL(String(url || ""));
    return u.port ? `:${u.port}` : u.host;
  } catch {
    return String(url || "");
  }
}

async function sha256Prefix12(text) {
  if (!text) return "";
  try {
    const data = new TextEncoder().encode(text);
    const hashBuf = await crypto.subtle.digest("SHA-256", data);
    const hex = Array.from(new Uint8Array(hashBuf))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");
    return hex.slice(0, 12);
  } catch {
    return "";
  }
}

// Đọc trực tiếp cookie từ chrome.cookies ngay trong popup (BUG-116):
// không phụ thuộc Service Worker background.js (tránh lỗi nếu người dùng chưa bấm ↻ Tải lại
// extension hoặc Service Worker vừa ngủ), đồng thời nạp sẵn tức thì (~5ms) để copy đồng bộ
// trong đúng 1 tick user gesture khi người dùng bấm nút.
async function collectGeminiCookiesLocal() {
  if (typeof chrome === "undefined" || !chrome.cookies || typeof chrome.cookies.getAll !== "function") {
    return null;
  }
  const raw = await chrome.cookies.getAll({ url: "https://gemini.google.com/app" });
  const byName = new Map();
  for (const ck of raw || []) {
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
  const snap = {
    header,
    count: byName.size,
    psid,
    psidts,
    hasSid: Boolean(sid),
    fingerprint: psid ? await sha256Prefix12(psid) : "",
    fetchedAt: Date.now(),
  };
  cachedCookieSnapshot = snap;
  return snap;
}

function validateCookieSnapshot(ck) {
  if (!ck || !ck.psid || !ck.psidts) {
    return {
      ok: false,
      level: "warn",
      error: "Profile Chrome này chưa đăng nhập gemini.google.com (thiếu __Secure-1PSID / __Secure-1PSIDTS).",
    };
  }
  if (!ck.hasSid) {
    return {
      ok: false,
      level: "warn",
      error: `Chỉ đọc được ${ck.count} cookies (thiếu SID/HSID/SSID). Hãy mở chrome://extensions bấm Tải lại (↻) tiện ích để cấp quyền *://*.google.com/*.`,
    };
  }
  return { ok: true, ck };
}

function showCopyFeedback(text, level = "ok", manualText = "") {
  const fb = $("copy-feedback");
  if (fb) {
    fb.className = `copy-feedback is-${level}`;
    fb.textContent = text;
  }
  const wrap = $("manual-copy-wrap");
  const box = $("manual-copy-box");
  if (wrap && box) {
    if (manualText) {
      box.value = manualText;
      wrap.classList.remove("hidden");
      box.focus();
      box.select();
    } else {
      box.value = "";
      wrap.classList.add("hidden");
    }
  }
}

function syncModeOptions(endpoints, selectedMode) {
  const sel = $("sel-mode");
  if (!sel || !Array.isArray(endpoints) || !endpoints.length) return;
  const wantKeys = ["auto", ...endpoints.map((e) => e.id)].join("|");
  if (sel.dataset.optKeys !== wantKeys) {
    sel.innerHTML = "";
    const autoOpt = document.createElement("option");
    autoOpt.value = "auto";
    autoOpt.textContent = "Tự khớp tài khoản (Khuyên dùng)";
    sel.appendChild(autoOpt);
    for (const ep of endpoints) {
      const opt = document.createElement("option");
      opt.value = ep.id;
      opt.textContent = `Cố định ${ep.label || ep.id}`;
      sel.appendChild(opt);
    }
    sel.dataset.optKeys = wantKeys;
  }
  sel.value = selectedMode || "auto";
}

function render(data) {
  if (!data) return;
  const { cfg, lastState, localFingerprint, hasSessionCookies, cookieCount, probes } = data;
  if (cfg) {
    syncModeOptions(cfg.endpoints, cfg.mode || "auto");
    $("chk-enabled").checked = cfg.enabled !== false;
  }

  const badge = $("badge-status");
  badge.className = "pill";
  if (lastState?.ok) {
    badge.classList.add("pill-ok");
    badge.textContent = lastState.targetLabel ? `✓ ${lastState.targetLabel}` : "✓ Đã đồng bộ";
  } else if (lastState?.status === "unmatched" || lastState?.status === "not_logged_in") {
    badge.classList.add("pill-warn");
    badge.textContent = lastState.status === "not_logged_in" ? "Chưa đăng nhập" : "Chưa khớp cổng";
  } else if (lastState) {
    badge.classList.add("pill-err");
    badge.textContent = "Lỗi đồng bộ";
  } else {
    badge.classList.add("pill-warn");
    badge.textContent = "Chờ đồng bộ";
  }

  $("status-msg").textContent =
    lastState?.message ||
    (hasSessionCookies
      ? "Sẵn sàng đồng bộ cookie Gemini Web từ profile Chrome này."
      : "Profile Chrome này chưa đăng nhập https://gemini.google.com.");

  const metaParts = [
    `Mã tài khoản Chrome: ${localFingerprint || "chưa có"}`,
    `Cookies: ${cookieCount || 0}`,
  ];
  if (lastState?.lastSyncAt) {
    metaParts.push(`Đồng bộ gần nhất: ${fmtTime(lastState.lastSyncAt)}`);
  }
  $("status-meta").textContent = metaParts.join(" · ");

  const epBox = $("ep-list");
  epBox.innerHTML = "";
  const allProbes = Array.isArray(probes) ? probes : [];
  const pinnedMode = cfg?.mode && cfg.mode !== "auto" ? cfg.mode : "";
  const visibleProbes = allProbes.filter(
    (p) => p.reachable || (pinnedMode && p.ep.id === pinnedMode) || (lastState?.targetId && p.ep.id === lastState.targetId)
  );
  const hiddenOffline = allProbes.filter((p) => !visibleProbes.includes(p));

  for (const p of visibleProbes) {
    const row = document.createElement("div");
    row.className = "ep-item";
    const left = document.createElement("span");
    left.textContent = p.ep.label;
    const right = document.createElement("span");
    if (!p.reachable) {
      right.textContent = "Offline";
      right.style.color = "#94a3b8";
    } else if (p.fingerprint) {
      const matched = localFingerprint && p.fingerprint === localFingerprint;
      right.textContent = `${p.fingerprint}${matched ? " (Khớp ✓)" : ""}`;
      right.style.color = matched ? "#166534" : "#475569";
      if (matched) right.style.fontWeight = "600";
    } else {
      right.textContent = `HTTP ${p.httpStatus}`;
    }
    row.appendChild(left);
    row.appendChild(right);
    epBox.appendChild(row);
  }

  if (hiddenOffline.length > 0) {
    const summary = document.createElement("div");
    summary.className = "ep-offline-summary";
    const ports = hiddenOffline.map((p) => shortPort(p.ep.url)).join(", ");
    summary.textContent = visibleProbes.length
      ? `Cổng chưa bật (${hiddenOffline.length}): ${ports}`
      : `Chưa phát hiện container Proxy nào đang chạy (${ports}).`;
    epBox.appendChild(summary);
  }
}

function copyTextSync(text) {
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.style.position = "fixed";
  ta.style.top = "0";
  ta.style.left = "0";
  ta.style.width = "1px";
  ta.style.height = "1px";
  ta.style.opacity = "0.01";
  ta.style.pointerEvents = "none";
  document.body.appendChild(ta);
  ta.focus();
  ta.select();
  if (typeof ta.setSelectionRange === "function") {
    ta.setSelectionRange(0, text.length);
  }
  let ok = false;
  try {
    ok = Boolean(document.execCommand("copy"));
  } catch {
    ok = false;
  }
  ta.remove();
  return ok;
}

async function copyTextToClipboard(text) {
  // Ưu tiên copy đồng bộ trước khi mất user gesture, đồng thời ghi bằng Async Clipboard API nếu có
  const syncOk = copyTextSync(text);
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      return syncOk;
    }
  }
  return syncOk;
}

async function preloadCookies() {
  try {
    await collectGeminiCookiesLocal();
  } catch {
    // Sẽ đọc lại khi bấm nút
  }
}

async function refreshUI() {
  try {
    const data = await chrome.runtime.sendMessage({ type: "GET_STATUS" });
    render(data);
  } catch (err) {
    if ($("status-msg")) {
      $("status-msg").textContent = `Không kết nối được tiến trình nền tiện ích: ${String(err?.message || err)}. Hãy bấm Tải lại (↻) trong chrome://extensions.`;
    }
  }
}

async function triggerSync(refresh) {
  $("btn-sync").disabled = true;
  $("btn-refresh-sync").disabled = true;
  $("status-msg").textContent = refresh
    ? "Đang kích hoạt Chrome DBSC làm mới phiên và đẩy sang Proxy..."
    : "Đang đẩy cookie sang Proxy...";
  try {
    await chrome.runtime.sendMessage({ type: "SYNC_NOW", refresh });
    await preloadCookies();
    await refreshUI();
  } finally {
    $("btn-sync").disabled = false;
    $("btn-refresh-sync").disabled = false;
  }
}

async function readCookieForCopy() {
  // 1. Đọc trực tiếp từ chrome.cookies (không cần qua Service Worker)
  try {
    const localCk = await collectGeminiCookiesLocal();
    if (localCk) {
      return validateCookieSnapshot(localCk);
    }
  } catch {
    // Rơi xuống fallback IPC bên dưới
  }
  // 2. Fallback hỏi Service Worker (chỉ khi chrome.cookies không khả dụng trực tiếp)
  try {
    const res = await chrome.runtime.sendMessage({ type: "GET_COOKIE_HEADER", refresh: false });
    if (res && res.ok && res.header) {
      return {
        ok: true,
        ck: {
          header: res.header,
          count: res.count || 0,
          fingerprint: res.fingerprint || "",
          psid: "1",
          psidts: "1",
          hasSid: true,
        },
      };
    }
    return {
      ok: false,
      level: "err",
      error: res?.error || "Không đọc được Cookie từ profile Chrome này.",
    };
  } catch (err) {
    return {
      ok: false,
      level: "err",
      error: `Không đọc được Cookie (${String(err?.message || err)}). Hãy vào chrome://extensions bấm Tải lại (↻) tiện ích.`,
    };
  }
}

async function copyCookieHeader() {
  const btn = $("btn-copy-cookie");
  if (copyBtnResetTimer) {
    clearTimeout(copyBtnResetTimer);
    copyBtnResetTimer = null;
  }

  // Bước nhanh đồng bộ ngay trong user gesture nếu đã preload cookie hợp lệ (< 60s)
  let fastSyncOk = false;
  let fastClipPromise = null;
  let fastHeader = "";
  if (
    cachedCookieSnapshot &&
    Date.now() - Number(cachedCookieSnapshot.fetchedAt || 0) < 60000
  ) {
    const fastCheck = validateCookieSnapshot(cachedCookieSnapshot);
    if (fastCheck.ok) {
      fastHeader = fastCheck.ck.header;
      fastSyncOk = copyTextSync(fastHeader);
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        fastClipPromise = navigator.clipboard.writeText(fastHeader).then(
          () => true,
          () => false
        );
      }
    }
  }

  btn.textContent = "⏳ Đang đọc & copy Cookie...";
  try {
    const result = await readCookieForCopy();
    if (!result.ok) {
      showCopyFeedback(`⚠️ ${result.error}`, result.level || "warn");
      btn.textContent = COPY_BTN_ORIG_TEXT;
      return;
    }

    const ck = result.ck;
    let copied = false;
    if (fastHeader && ck.header === fastHeader) {
      const fastClipOk = fastClipPromise ? await fastClipPromise : false;
      copied = fastSyncOk || fastClipOk;
    } else {
      copied = await copyTextToClipboard(ck.header);
    }

    if (!copied) {
      showCopyFeedback(
        `⚠️ Trình duyệt chặn ghi clipboard tự động. Chuỗi ${ck.count} cookies đã được bôi đen bên dưới — hãy bấm Ctrl+C để sao chép:`,
        "warn",
        ck.header
      );
      btn.textContent = COPY_BTN_ORIG_TEXT;
      return;
    }

    const fpNote = ck.fingerprint ? ` (mã ${ck.fingerprint})` : "";
    showCopyFeedback(
      `✓ Đã copy ${ck.count} cookies${fpNote}! Dán vào Web UI → ⚙️ Cấu hình Proxy → ➕ Thêm tài khoản mới.`,
      "ok"
    );
    btn.textContent = `✓ Đã copy ${ck.count} cookies!`;
    copyBtnResetTimer = setTimeout(() => {
      btn.textContent = COPY_BTN_ORIG_TEXT;
      copyBtnResetTimer = null;
    }, 2500);
  } catch (err) {
    showCopyFeedback(`✗ Lỗi copy Cookie: ${String(err?.message || err)}`, "err");
    btn.textContent = COPY_BTN_ORIG_TEXT;
  }
}

$("btn-sync").addEventListener("click", () => triggerSync(false));
$("btn-refresh-sync").addEventListener("click", () => triggerSync(true));
$("btn-copy-cookie").addEventListener("click", () => copyCookieHeader());
if ($("manual-copy-box")) {
  $("manual-copy-box").addEventListener("click", (e) => {
    e.target.select();
  });
}
$("sel-mode").addEventListener("change", async () => {
  await chrome.runtime.sendMessage({ type: "SET_CONFIG", mode: $("sel-mode").value });
  await refreshUI();
});
$("chk-enabled").addEventListener("change", async () => {
  await chrome.runtime.sendMessage({ type: "SET_CONFIG", enabled: $("chk-enabled").checked });
  await refreshUI();
});

preloadCookies();
refreshUI();
