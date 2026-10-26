import json

import pytest

from brflow.auth.service import (IdentityRegistry, authorize, can_see,
                                 load_identities, require_role)
from brflow.errors import PermissionDeniedError, UnknownIdentityError
from brflow.models.enums import Role


@pytest.fixture()
def registry(tmp_path):
    data = {
        "version": 1,
        "users": [
            {"user_id": "alice", "roles": ["admin"], "allowed_labels": ["general", "blinded_sim"]},
            {"user_id": "bob", "roles": ["reviewer"], "allowed_labels": ["general", "blinded_sim"]},
            {"user_id": "carol", "roles": ["viewer"], "allowed_labels": ["general"]},
        ],
    }
    p = tmp_path / "identities.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return load_identities(p)


def test_known_and_unknown_identity(registry):
    assert registry.actor("alice").roles == [Role.ADMIN]
    with pytest.raises(UnknownIdentityError):
        registry.actor("mallory")  # 未配置 user_id
    with pytest.raises(UnknownIdentityError):
        load_identities(registry._path.parent / "missing.json")


def test_default_deny_matrix(registry):
    carol = registry.actor("carol")
    assert can_see(carol, ["general"]) is True
    assert can_see(carol, ["general", "blinded_sim"]) is True  # 交集非空即可见
    assert can_see(carol, ["blinded_sim"]) is False
    assert can_see(carol, []) is False            # 资源无标签 → 拒绝
    no_labels = registry.actor("carol").model_copy(update={"allowed_labels": []})
    assert can_see(no_labels, ["general"]) is False  # 身份无标签 → 拒绝


def test_role_and_acl_both_required(registry):
    carol = registry.actor("carol")
    with pytest.raises(PermissionDeniedError):
        require_role(carol, Role.ADMIN)  # 角色不符
    alice = registry.actor("alice")
    with pytest.raises(PermissionDeniedError):
        # alice 角色够（admin）但无 "blinded_real" 标签 → 默认拒绝（计划原稿用 ["blinded_sim"]，
        # 而 alice 恰持有该标签、双条件均通过无法构成拒绝场景，按测试意图最小修正）
        authorize(alice, roles=[Role.ADMIN], access_labels=["blinded_real"], what="受限对象")
    # alice 有 blinded_sim → 通过；carol 角色不够（viewer）即便标签够也拒（双条件缺一即拒）
    assert authorize(alice, roles=[Role.ADMIN], access_labels=["general"], what="x") is True
    with pytest.raises(PermissionDeniedError):
        authorize(carol, roles=[Role.ADMIN], access_labels=["general"], what="普通对象")


def test_config_hash_stable(registry):
    h1 = registry.config_hash
    assert h1 == registry.config_hash and len(h1) == 64
