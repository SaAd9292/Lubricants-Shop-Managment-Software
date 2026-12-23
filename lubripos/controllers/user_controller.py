"""User management controller: admin-guarded CRUD + password reset."""
from __future__ import annotations

from typing import Any

from ..app_context import AppContext
from ..services.user_service import UserService
from .base_controller import BaseController


class UserController(BaseController):
    _subject = "User"

    def __init__(self, ctx: AppContext) -> None:
        super().__init__(ctx)
        self.users = UserService(ctx.db, ctx.audit)

    def list(self, **kwargs) -> dict[str, Any]:
        return self.users.list_users(**kwargs)

    def get(self, user_id: int) -> dict[str, Any]:
        return self.users.get(user_id)

    def create(self, *, username, password, role, full_name="", must_change_pw=True,
               permissions=None):
        return self._guarded(lambda uid: self.users.create_user(
            username=username, password=password, role=role, full_name=full_name,
            must_change_pw=must_change_pw, permissions=permissions, actor_id=uid))

    def update(self, user_id, *, full_name=None, role=None, permissions=None):
        return self._guarded(lambda uid: self.users.update_user(
            user_id, full_name=full_name, role=role, permissions=permissions,
            actor_id=uid) or user_id)

    def reset_password(self, user_id, new_password, force_change=True):
        return self._guarded(lambda uid: self.users.reset_password(
            user_id, new_password, force_change=force_change, actor_id=uid) or user_id)

    def set_active(self, user_id, active):
        return self._guarded(lambda uid: self.users.set_active(
            user_id, active, actor_id=uid) or user_id)

    def delete(self, user_id):
        return self._guarded(lambda uid: self.users.delete_user(
            user_id, actor_id=uid) or user_id)
