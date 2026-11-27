"""ClientService — quản lý cache LLM client dùng chung và các thao tác quản trị RPD/Key/Anti-Sweep."""
from __future__ import annotations

import sys
import threading

from .. import config as _cfg_mod
from ..config import Config
from ..llm import (
    BaseClient,
    GeminiClient,
    MockClient,
    OpenAICompatClient,
    get_key_rpd_details,
    get_rpd_status,
    lock_quota_on_disk,
    unlock_quota_on_disk,
)
from ..llm.quota_logs import _safe_key_id

_CLIENT_LOCK = threading.Lock()
_CACHED_CLIENT: BaseClient | None = None
_CACHED_PROVIDER: str = ""
_CACHED_KEYS: list[str] = []


def _cache_holder():
    """Trả về module lưu trạng thái cache (`batch_service` nếu đã nạp để tương thích monkeypatch)."""
    return sys.modules.get("tomtat.services.batch_service") or sys.modules[__name__]


def reset_cached_client() -> None:
    """Xóa cache LLM client trong RAM (dùng khi đổi nhà cung cấp AI giữa gemini <-> openai_compat)."""
    holder = _cache_holder()
    with _CLIENT_LOCK:
        holder._CACHED_CLIENT = None
        holder._CACHED_PROVIDER = ""
        holder._CACHED_KEYS = []


def make_client(cfg: Config, force_mock: bool = False):
    """Khởi tạo hoặc trả về LLM client đã lưu trong cache (tự đồng bộ nóng khi đổi provider/key/config)."""
    if force_mock:
        return MockClient(cfg)

    provider = _cfg_mod.get_llm_provider(cfg)
    holder = _cache_holder()

    if provider == "openai_compat":
        oc = _cfg_mod.get_openai_compat_config(cfg)
        if not oc.get("base_url"):
            raise RuntimeError(
                "Chưa cấu hình openai_compat.base_url (ví dụ http://127.0.0.1:4981/openai/v1). "
                "Hãy mở Cấu hình Proxy hoặc chỉnh config.local.yaml."
            )
        with _CLIENT_LOCK:
            cached = holder._CACHED_CLIENT
            if (
                cached is None
                or holder._CACHED_PROVIDER != "openai_compat"
                or not isinstance(cached, OpenAICompatClient)
            ):
                holder._CACHED_CLIENT = OpenAICompatClient(cfg)
                holder._CACHED_PROVIDER = "openai_compat"
                holder._CACHED_KEYS = []
            else:
                cached.sync_config(cfg)
            return holder._CACHED_CLIENT

    keys = _cfg_mod.get_api_keys()
    if not keys:
        raise RuntimeError(
            "Chưa đặt GEMINI_API_KEY (trong biến môi trường, file .env hoặc api_keys.txt). "
            "Hãy cấu hình API key (xem .env.example), chuyển sang Proxy (gemini-web-to-api), hoặc chạy thử với cờ --mock."
        )
    with _CLIENT_LOCK:
        cached = holder._CACHED_CLIENT
        if (
            cached is None
            or holder._CACHED_PROVIDER != "gemini"
            or not isinstance(cached, GeminiClient)
        ):
            holder._CACHED_CLIENT = GeminiClient(cfg, keys)
            holder._CACHED_PROVIDER = "gemini"
            holder._CACHED_KEYS = list(keys)
        else:
            if holder._CACHED_KEYS != keys:
                cached.sync_keys(keys)
                holder._CACHED_KEYS = list(keys)
            cached.sync_config(cfg)
        return holder._CACHED_CLIENT


def get_live_client_if_any(cfg: Config | None = None) -> BaseClient | None:
    """Trả về LLM client đang chạy trong RAM (nếu khớp provider hiện hành), đồng bộ nóng keys/config nếu cần."""
    holder = _cache_holder()
    with _CLIENT_LOCK:
        cached = holder._CACHED_CLIENT
        if cached is None:
            return None
        if cfg is not None and holder._CACHED_PROVIDER and _cfg_mod.get_llm_provider(cfg) != holder._CACHED_PROVIDER:
            return None
        if isinstance(cached, GeminiClient):
            keys = _cfg_mod.get_api_keys()
            if keys and holder._CACHED_KEYS != keys:
                cached.sync_keys(keys)
                holder._CACHED_KEYS[:] = list(keys)
            if cfg is not None:
                cached.sync_config(cfg)
        elif cfg is not None and hasattr(cached, "sync_config"):
            cached.sync_config(cfg)
        return cached


def _resolve_key_by_id(keys: list[str], key_id: str | None) -> str | None:
    if not key_id:
        return None
    for k in keys:
        if _safe_key_id(k) == key_id:
            return k
    return None


def _current_live_client(cfg: Config) -> BaseClient | None:
    holder = _cache_holder()
    fn = getattr(holder, "get_live_client_if_any", get_live_client_if_any)
    return fn(cfg)


def get_rpd_details(cfg: Config, api_keys: list[str] | None = None) -> dict:
    """Lấy bảng trạng thái chi tiết còn/hết RPD của từng model theo từng key."""
    if api_keys is None:
        api_keys = _cfg_mod.get_api_keys()
    live = _current_live_client(cfg)
    return get_key_rpd_details(cfg, api_keys=api_keys, live_client=live)


def reset_anti_sweep_breaker(cfg: Config) -> dict:
    """Mở lại cầu dao Anti-Sweep trên client đang chạy trong RAM sau khi người dùng đã kiểm tra key."""
    keys = _cfg_mod.get_api_keys()
    live = _current_live_client(cfg)
    if live is not None and hasattr(live, "reset_anti_sweep"):
        live.reset_anti_sweep()
    return {
        "ok": True,
        "details": get_rpd_details(cfg, api_keys=keys),
    }


def unlock_rpd_quota(
    cfg: Config,
    *,
    key_id: str | None = None,
    model: str | None = None,
    include_disabled: bool = False,
    include_manual: bool = False,
) -> dict:
    """Mở khóa trạng thái hết RPD / strikes_429 / cooldown / khóa thủ công trên cả RAM và đĩa."""
    keys = _cfg_mod.get_api_keys()
    target_key: str | None = None
    if key_id:
        target_key = _resolve_key_by_id(keys, key_id)
        if target_key is None:
            raise ValueError("Không tìm thấy API key cần mở khóa trong cấu hình hiện hành.")

    live = _current_live_client(cfg)
    if live is not None:
        unlocked = live.unlock_quota(
            key=target_key,
            model=model,
            include_disabled=include_disabled,
            include_manual=include_manual,
        )
    else:
        unlocked = unlock_quota_on_disk(
            cfg,
            api_keys=keys,
            key=target_key,
            model=model,
            include_disabled=include_disabled,
            include_manual=include_manual,
        )

    return {
        "ok": True,
        "unlocked": unlocked,
        "rpd_status": get_rpd_status(cfg, api_keys=keys),
        "details": get_rpd_details(cfg, api_keys=keys),
    }


def lock_rpd_quota(
    cfg: Config,
    *,
    key_id: str,
    model: str | None = None,
    permanent: bool | None = None,
    note: str = "",
) -> dict:
    """Khóa thủ công 1 API key (toàn bộ model) hoặc 1 cặp `(key, model)` trên cả RAM và đĩa."""
    keys = _cfg_mod.get_api_keys()
    target_key = _resolve_key_by_id(keys, key_id)
    if target_key is None:
        raise ValueError("Không tìm thấy API key cần khóa trong cấu hình hiện hành.")

    model_clean = model.strip() if isinstance(model, str) and model.strip() else None
    live = _current_live_client(cfg)
    if live is not None:
        locked = live.lock_quota(
            key=target_key,
            model=model_clean,
            permanent=permanent,
            note=note,
        )
    else:
        locked = lock_quota_on_disk(
            cfg,
            api_keys=keys,
            key=target_key,
            model=model_clean,
            permanent=permanent,
            note=note,
        )

    return {
        "ok": True,
        "locked": locked,
        "scope": "pair" if model_clean else "key",
        "rpd_status": get_rpd_status(cfg, api_keys=keys),
        "details": get_rpd_details(cfg, api_keys=keys),
    }


def probe_rpd_key_model(
    cfg: Config,
    *,
    key_id: str,
    model: str,
    force_mock: bool = False,
) -> dict:
    """Gửi 1 request kiểm tra thực tế cho cặp (key_id, model) để đối chiếu với Google AI Studio."""
    if force_mock:
        raise RuntimeError("Đang chạy ở chế độ giả lập (--mock), không thể kiểm tra API thật.")
    if _cfg_mod.get_llm_provider(cfg) == "openai_compat":
        raise RuntimeError(
            "Đang sử dụng chế độ Proxy (openai_compat), không áp dụng kiểm tra key Google AI Studio."
        )
    keys = _cfg_mod.get_api_keys()
    target_key = _resolve_key_by_id(keys, key_id)
    if target_key is None:
        raise ValueError("Không tìm thấy API key cần kiểm tra trong cấu hình hiện hành.")
    client = make_client(cfg, force_mock=False)
    if not hasattr(client, "probe_key_model"):
        raise RuntimeError("Client hiện tại không hỗ trợ kiểm tra trực tiếp cặp (key, model).")
    res = client.probe_key_model(target_key, model)
    res["key_id"] = key_id
    res["rpd_status"] = get_rpd_status(cfg, api_keys=keys)
    res["details"] = get_rpd_details(cfg, api_keys=keys)
    return res
