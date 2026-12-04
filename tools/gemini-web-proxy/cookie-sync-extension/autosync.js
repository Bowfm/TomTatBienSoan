// TomTatBienSoan — Content Script kích hoạt đồng bộ Cookie DBSC tự động 1-click.
// Chỉ chạy khi truy cập http://127.0.0.1:<port>/health?ttbs_autosync=1 (không ảnh hưởng /health thường).

(() => {
  const params = new URLSearchParams(window.location.search || "");
  if (params.get("ttbs_autosync") !== "1") return;
  if (window.__ttbsAutoSyncStarted) return;
  window.__ttbsAutoSyncStarted = true;

  const minimize = params.get("minimize") !== "0";

  function buildUI() {
    document.title = "TomTatBienSoan — Đang đồng bộ Cookie DBSC...";
    const body = document.body;
    if (!body) return {};
    body.innerHTML = "";
    body.style.margin = "0";
    body.style.minHeight = "100vh";
    body.style.display = "flex";
    body.style.alignItems = "center";
    body.style.justifyContent = "center";
    body.style.background = "#f8fafc";
    body.style.fontFamily = "system-ui, -apple-system, Segoe UI, sans-serif";
    body.style.color = "#0f172a";

    const card = document.createElement("div");
    card.style.maxWidth = "480px";
    card.style.width = "calc(100% - 32px)";
    card.style.background = "#ffffff";
    card.style.border = "1px solid #cbd5e1";
    card.style.borderRadius = "12px";
    card.style.padding = "20px 22px";
    card.style.boxShadow = "0 6px 24px rgba(15, 23, 42, 0.08)";

    const title = document.createElement("h2");
    title.textContent = "TomTatBienSoan — Gemini Cookie Sync";
    title.style.margin = "0 0 10px 0";
    title.style.fontSize = "16px";

    const badge = document.createElement("div");
    badge.id = "ttbs-autosync-badge";
    badge.textContent = "⏳ Đang làm mới DBSC & đẩy cookie sang Proxy...";
    badge.style.display = "inline-block";
    badge.style.padding = "4px 10px";
    badge.style.borderRadius = "999px";
    badge.style.fontSize = "12px";
    badge.style.fontWeight = "600";
    badge.style.background = "#e0f2fe";
    badge.style.color = "#0369a1";
    badge.style.marginBottom = "10px";

    const msg = document.createElement("p");
    msg.id = "ttbs-autosync-msg";
    msg.textContent = "Vui lòng đợi vài giây, tiện ích đang tự động làm mới phiên Chrome DBSC...";
    msg.style.margin = "0 0 10px 0";
    msg.style.fontSize = "13px";
    msg.style.lineHeight = "1.5";
    msg.style.color = "#334155";

    const note = document.createElement("p");
    note.id = "ttbs-autosync-note";
    note.textContent = "";
    note.style.margin = "0 0 14px 0";
    note.style.fontSize = "12px";
    note.style.color = "#64748b";

    const retryBtn = document.createElement("button");
    retryBtn.id = "ttbs-autosync-retry";
    retryBtn.type = "button";
    retryBtn.textContent = "🔄 Làm mới DBSC + đẩy lại";
    retryBtn.style.padding = "7px 12px";
    retryBtn.style.borderRadius = "7px";
    retryBtn.style.border = "1px solid #cbd5e1";
    retryBtn.style.background = "#ffffff";
    retryBtn.style.color = "#0f172a";
    retryBtn.style.fontSize = "12px";
    retryBtn.style.fontWeight = "600";
    retryBtn.style.cursor = "pointer";

    card.appendChild(title);
    card.appendChild(badge);
    card.appendChild(msg);
    card.appendChild(note);
    card.appendChild(retryBtn);
    body.appendChild(card);

    return { badge, msg, note, retryBtn };
  }

  const ui = buildUI();

  async function runAutoSync() {
    if (ui.retryBtn) ui.retryBtn.disabled = true;
    if (ui.badge) {
      ui.badge.textContent = "⏳ Đang làm mới DBSC & đẩy cookie...";
      ui.badge.style.background = "#e0f2fe";
      ui.badge.style.color = "#0369a1";
    }
    if (ui.msg) {
      ui.msg.textContent = "Đang kích hoạt Chrome DBSC làm mới phiên và đẩy sang container Proxy...";
    }
    if (ui.note) ui.note.textContent = "";

    try {
      const res = await chrome.runtime.sendMessage({
        type: "AUTO_SYNC_TRIGGER",
        minimize,
      });
      const st = res?.state || {};
      if (res?.ok && st.ok) {
        const label = st.targetLabel || "Proxy";
        document.title = `✓ ${label} — Giữ phiên DBSC`;
        if (ui.badge) {
          ui.badge.textContent = `✓ Đã đồng bộ ${label}`;
          ui.badge.style.background = "#dcfce7";
          ui.badge.style.color = "#166534";
        }
        if (ui.msg) {
          ui.msg.textContent = st.message || `Đã đồng bộ cookie sang ${label}.`;
        }
        if (ui.note) {
          if (res.action === "closed_tab") {
            ui.note.textContent = "Tab kích hoạt này sẽ tự đóng sau giây lát.";
          } else if (res.action === "minimized") {
            ui.note.textContent =
              "Cửa sổ đang tự thu nhỏ xuống taskbar để giữ phiên DBSC tự động mỗi 15 phút. Đừng đóng cửa sổ nếu bạn đang chạy lô dài.";
          } else {
            ui.note.textContent =
              "Tiện ích sẽ tiếp tục giữ phiên DBSC tự động mỗi 15 phút khi cửa sổ này còn mở.";
          }
        }
      } else {
        document.title = "⚠️ Lỗi đồng bộ Cookie Proxy";
        if (ui.badge) {
          ui.badge.textContent = "⚠️ Chưa đồng bộ được";
          ui.badge.style.background = "#fee2e2";
          ui.badge.style.color = "#991b1b";
        }
        if (ui.msg) {
          ui.msg.textContent =
            st.message || res?.error || "Không đồng bộ được cookie từ profile Chrome này.";
        }
        if (ui.note) {
          ui.note.textContent =
            "Kiểm tra profile Chrome này đã đăng nhập gemini.google.com và container Docker Proxy đang chạy.";
        }
      }
    } catch (err) {
      document.title = "⚠️ Lỗi kết nối tiện ích";
      if (ui.badge) {
        ui.badge.textContent = "⚠️ Lỗi tiện ích";
        ui.badge.style.background = "#fee2e2";
        ui.badge.style.color = "#991b1b";
      }
      if (ui.msg) {
        ui.msg.textContent = `Không liên lạc được với tiện ích nền: ${String(err?.message || err)}`;
      }
      if (ui.note) {
        ui.note.textContent = "Hãy vào chrome://extensions bấm Tải lại (↻) tiện ích rồi thử lại.";
      }
    } finally {
      if (ui.retryBtn) ui.retryBtn.disabled = false;
    }
  }

  if (ui.retryBtn) {
    ui.retryBtn.addEventListener("click", () => {
      runAutoSync();
    });
  }

  runAutoSync();
})();
