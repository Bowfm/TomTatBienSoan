"""Tiện ích truy cập context dùng chung cho toàn bộ Flask Blueprints trong `web/routes/`."""
from __future__ import annotations

from flask import current_app

from ...config import Config
from ...services.archive_service import ArchiveService
from ...services.batch_service import BatchManager
from ...services.file_service import FileService


def get_cfg() -> Config:
    return current_app.config["TOMTAT_CFG"]


def is_mock_mode() -> bool:
    return bool(current_app.config.get("TOMTAT_MOCK", False))


def get_file_service() -> FileService:
    return FileService(get_cfg())


def get_archive_service() -> ArchiveService:
    return ArchiveService(get_cfg())


def get_batch_mgr() -> BatchManager:
    return current_app.config["TOMTAT_BATCH_MGR"]
