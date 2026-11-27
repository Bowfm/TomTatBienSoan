// Tự động kiểm tra và thực thi cập nhật công cụ từ GitHub
import { $, api, showToast } from "../utils.js";

export async function initUpdateChecker() {
  const btn = $("btn-self-update");
  const banner = $("update-notification-banner");
  const bannerMsg = $("update-banner-msg");
  const btnBannerUpdate = $("btn-banner-update");
  const btnBannerDismiss = $("btn-banner-dismiss");

  const formatUpdateSummary = (info) => {
    const parts = [`Bản mới: ${info.latest_commit}`];
    if (info.current_commit) parts.push(`hiện tại: ${info.current_commit}`);
    if (info.ahead_by && Number(info.ahead_by) > 1) parts.push(`+${info.ahead_by} commit`);
    let text = `(${parts.join(", ")})`;
    if (info.latest_message) text += ` — "${info.latest_message}"`;
    return text;
  };

  const waitForServerAndReload = async () => {
    const deadline = Date.now() + 18000;
    await new Promise((r) => setTimeout(r, 700));
    while (Date.now() < deadline) {
      try {
        const resp = await fetch("/api/check-update", { cache: "no-store" });
        if (resp.ok) {
          window.location.reload();
          return;
        }
      } catch (_) {
        // Máy chủ đang khởi động lại, chờ tiếp
      }
      await new Promise((r) => setTimeout(r, 400));
    }
    window.location.reload();
  };

  const doUpdate = async () => {
    showToast("Đang tải bản cập nhật mới nhất từ GitHub...");
    if (btn) btn.disabled = true;
    if (btnBannerUpdate) btnBannerUpdate.disabled = true;
    try {
      const res = await api("/api/self-update", { method: "POST", body: "{}" });
      if (!res.ok) {
        throw new Error(res.output || "Cập nhật thất bại.");
      }
      if (banner) banner.classList.add("hidden");
      if (btn) {
        btn.classList.remove("btn-update-available");
        btn.textContent = "🔄 Cập nhật";
      }
      if (res.restarting) {
        showToast("Đã tải bản mới! Đang khởi động lại máy chủ để nạp code Python mới...");
        await waitForServerAndReload();
        return;
      }
      if (res.restart_required) {
        showToast("Đã tải xong! Hãy tắt (tat_server.bat) và mở lại khoi_dong.bat để áp dụng code Python mới.");
        setTimeout(() => window.location.reload(), 1800);
        return;
      }
      showToast(res.output ? res.output.split("\n")[0] : "Đã cập nhật xong! Đang tải lại giao diện...");
      setTimeout(() => window.location.reload(), 900);
    } catch (err) {
      showToast(err.message, true);
      if (btn) btn.disabled = false;
      if (btnBannerUpdate) btnBannerUpdate.disabled = false;
    }
  };

  if (btn) {
    btn.addEventListener("click", async () => {
      if (btn.classList.contains("btn-update-available")) {
        await doUpdate();
        return;
      }
      showToast("Đang kiểm tra phiên bản trên GitHub...");
      try {
        const info = await api("/api/check-update?live=1");
        if (info.has_update) {
          btn.classList.add("btn-update-available");
          btn.textContent = "🔔 Có update mới!";
          if (banner && bannerMsg) {
            bannerMsg.textContent = formatUpdateSummary(info);
            banner.classList.remove("hidden");
          }
          await doUpdate();
        } else if (info.status === "offline") {
          showToast("Không thể kết nối đến GitHub để kiểm tra phiên bản.", true);
        } else {
          showToast(`✓ Bạn đang ở phiên bản mới nhất (${info.current_commit || "mới nhất"})!`);
        }
      } catch (e) {
        await doUpdate();
      }
    });
  }

  if (btnBannerUpdate) btnBannerUpdate.addEventListener("click", doUpdate);
  if (btnBannerDismiss) {
    btnBannerDismiss.addEventListener("click", () => {
      if (banner) banner.classList.add("hidden");
    });
  }

  try {
    const info = await api("/api/check-update");
    if (info.has_update) {
      if (btn) {
        btn.classList.add("btn-update-available");
        btn.textContent = "🔔 Có update mới!";
        btn.title = info.latest_message
          ? `Có bản cập nhật mới (${info.latest_commit}): ${info.latest_message}`
          : (info.message || "Có bản cập nhật mới trên GitHub (bấm để tải)");
      }
      if (banner && bannerMsg) {
        bannerMsg.textContent = formatUpdateSummary(info);
        banner.classList.remove("hidden");
      }
    } else if (info.status === "up_to_date") {
      if (btn) {
        btn.title = `Đã là phiên bản mới nhất (${info.current_commit})`;
      }
    }
  } catch (err) {
    // Bỏ qua nếu offline
  }
}

