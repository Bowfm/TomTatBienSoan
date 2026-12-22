"""Package services — Tầng nghiệp vụ trung tâm giữa presentation (CLI/Web) và core domain."""
from __future__ import annotations

from .archive_service import ArchiveService
from .batch_service import BatchManager, resolve_files
from .client_service import (
    get_live_client_if_any,
    get_rpd_details,
    lock_rpd_quota,
    make_client,
    probe_rpd_key_model,
    reset_anti_sweep_breaker,
    reset_cached_client,
    unlock_rpd_quota,
)
from .file_service import FileService
from .log_service import read_file_logs
from .provider_service import (
    build_proxy_model_outages_snapshot,
    get_provider_status,
    reset_proxy_model_outage,
    save_provider_config,
    set_proxy_account_policy,
    set_proxy_pro_judge_backfill,
)
from .proxy_account_service import add_proxy_account, list_proxy_slots
from .proxy_chrome_sync import (
    discover_chrome_sync_profiles,
    find_chrome_executable,
    get_configured_proxy_slots,
    probe_proxy_slot,
    trigger_chrome_dbsc_sync,
)
from .rerun_service import execute_file_rerun, execute_process_batch

__all__ = [
    "ArchiveService",
    "FileService",
    "BatchManager",
    "make_client",
    "reset_cached_client",
    "get_live_client_if_any",
    "get_rpd_details",
    "lock_rpd_quota",
    "unlock_rpd_quota",
    "probe_rpd_key_model",
    "reset_anti_sweep_breaker",
    "resolve_files",
    "read_file_logs",
    "build_proxy_model_outages_snapshot",
    "get_provider_status",
    "reset_proxy_model_outage",
    "save_provider_config",
    "set_proxy_account_policy",
    "set_proxy_pro_judge_backfill",
    "list_proxy_slots",
    "add_proxy_account",
    "find_chrome_executable",
    "discover_chrome_sync_profiles",
    "get_configured_proxy_slots",
    "probe_proxy_slot",
    "trigger_chrome_dbsc_sync",
    "execute_process_batch",
    "execute_file_rerun",
]
