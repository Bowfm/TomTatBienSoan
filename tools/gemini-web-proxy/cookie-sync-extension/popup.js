const $ = (id) => document.getElementById(id);

function fmtTime(iso) {
  if (!iso) return "—";
  try {
    return new Date(iso).toLocaleTimeString("vi-VN");
  } catch {
    return iso;
  }
}

function render(data) {
  if (!data) return;
  const { cfg, lastState, localFingerprint, hasSessionCookies, cookieCount, probes } = data;
  if (cfg) {
    $("sel-mode").value = cfg.mode || "auto";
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
  for (const p of probes || []) {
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
}

async function refreshUI() {
  const data = await chrome.runtime.sendMessage({ type: "GET_STATUS" });
  render(data);
}

async function triggerSync(refresh) {
  $("btn-sync").disabled = true;
  $("btn-refresh-sync").disabled = true;
  $("status-msg").textContent = refresh
    ? "Đang kích hoạt Chrome DBSC làm mới phiên và đẩy sang Proxy..."
    : "Đang đẩy cookie sang Proxy...";
  try {
    await chrome.runtime.sendMessage({ type: "SYNC_NOW", refresh });
    await refreshUI();
  } finally {
    $("btn-sync").disabled = false;
    $("btn-refresh-sync").disabled = false;
  }
}

$("btn-sync").addEventListener("click", () => triggerSync(false));
$("btn-refresh-sync").addEventListener("click", () => triggerSync(true));
$("sel-mode").addEventListener("change", async () => {
  await chrome.runtime.sendMessage({ type: "SET_CONFIG", mode: $("sel-mode").value });
  await refreshUI();
});
$("chk-enabled").addEventListener("change", async () => {
  await chrome.runtime.sendMessage({ type: "SET_CONFIG", enabled: $("chk-enabled").checked });
  await refreshUI();
});

refreshUI();
