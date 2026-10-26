"""身份、角色与资源 ACL：默认拒绝，放行 = 角色允许该动作 且 资源可见。"""
import json
from collections.abc import Sequence
from pathlib import Path

from ..errors import PermissionDeniedError, UnknownIdentityError
from ..hashing import canonical_hash
from ..models.actor import ActorContext
from ..models.enums import Role


class IdentityRegistry:
    def __init__(self, data: dict, path: Path):
        self._data = data
        self._path = path
        self._users = {u["user_id"]: u for u in data.get("users", [])}

    @property
    def config_hash(self) -> str:
        return canonical_hash(self._data)

    def actor(self, user_id: str) -> ActorContext:
        u = self._users.get(user_id)
        if u is None:
            raise UnknownIdentityError(f"未配置身份：{user_id}（默认拒绝）")
        return ActorContext(user_id=user_id, roles=[Role(r) for r in u.get("roles", [])],
                            allowed_labels=list(u.get("allowed_labels", [])))


def load_identities(path: Path) -> IdentityRegistry:
    if not path.exists():
        raise UnknownIdentityError(f"身份配置不存在：{path}（请先 brflow init --identities 或放置配置）")
    data = json.loads(path.read_text(encoding="utf-8"))
    return IdentityRegistry(data, path)


def require_role(actor: ActorContext, *roles: Role) -> None:
    if not any(r in actor.roles for r in roles):
        raise PermissionDeniedError(f"身份 {actor.user_id} 角色不足：需要 {'/'.join(r.value for r in roles)}")


def can_see(actor: ActorContext, access_labels: list[str]) -> bool:
    if not access_labels:        # 资源未标注/为空 → 拒绝
        return False
    if not actor.allowed_labels:  # 身份无授权标签 → 拒绝
        return False
    return bool(set(access_labels) & set(actor.allowed_labels))


def ensure_visible(actor: ActorContext, access_labels: list[str], what: str) -> None:
    if not can_see(actor, access_labels):
        raise PermissionDeniedError(f"无权限访问：{what}")


def authorize(actor: ActorContext, *, roles: Sequence[Role], access_labels: list[str], what: str) -> bool:
    # roles 接受 list 或 tuple（Sequence），经 *roles 展开交给 require_role
    require_role(actor, *roles)
    ensure_visible(actor, access_labels, what)
    return True
