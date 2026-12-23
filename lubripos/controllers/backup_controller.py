"""Backup controller: admin-guarded backup/restore + folder config."""
from __future__ import annotations

from typing import Any

from ..app_context import AppContext
from .base_controller import BaseController


class BackupController(BaseController):
    _subject = "Backup"
    _error_prefix = "Error"

    def __init__(self, ctx: AppContext) -> None:
        super().__init__(ctx)
        self.backup = ctx.backup

    def backup_dir(self) -> str:
        return str(self.backup.get_backup_dir())

    def set_backup_dir(self, path: str | None):
        return self._guarded(lambda uid: self.backup.set_backup_dir(path, user_id=uid) or path)

    def list(self) -> list[dict[str, Any]]:
        return self.backup.list_backups()

    def create(self, dest_path: str | None = None):
        return self._guarded(
            lambda uid: self.backup.create_backup(
                backup_type="manual", user_id=uid, dest_path=dest_path))

    def restore(self, path: str):
        return self._guarded(lambda uid: self.backup.restore_backup(path, user_id=uid))

    def delete(self, path: str):
        return self._guarded(lambda uid: self.backup.delete_backup(path, user_id=uid))
