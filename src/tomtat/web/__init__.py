"""Giao diện web local duyệt và chỉnh sửa kết quả."""
from ..services.batch_service import BatchManager
from .app import create_app

__all__ = ["create_app", "BatchManager"]
