"""受控资产接口请求契约（路线1 ``asset_interface``；会话C 提出）。

**本包只定义请求契约与 Mock 实现；真实接口的 schema/部署/鉴权待外部确认**
（M.md §9：服务归属、测试环境等价部署、schema、稳定 asset ID、图片访问地址
与代理方式均未确认）。路线1 的真实探针在接口确认前不得执行；本契约用于：
- 探针/服务按同一接口形状编程，外部确认后按契约替换实现，不改调用方；
- Mock 实现供离线测试与探针干跑（明确标注 mock，不冒充真实路线）。

边界（AGENTS.md §3/§6）：内容字节以 sha256 自证；声明哈希与字节不符一律拒绝；
同字节去重返回同一稳定引用；不删除、不覆盖既有资产。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from brflow.errors import ContractError


class AssetStoreError(ContractError):
    """资产接口请求契约违例（哈希不符/引用不存在/重复冲突）。"""


@dataclass(frozen=True)
class AssetHandle:
    """put 成功后的稳定资产引用。

    ``ref`` 是接口内寻址句柄（真实 schema 待确认后由实现定义）；
    ``url`` 为图片访问地址（直链或代理——真实形态待外部确认）。
    """

    asset_id: str
    ref: str
    content_sha256: str
    url: str | None = None


@runtime_checkable
class AssetStore(Protocol):
    """受控资产接口请求契约（路线1；保留原图与版本，正文容器只写引用）。"""

    def put_asset(self, asset_id: str, *, content: bytes, content_sha256: str,
                  caption: str = "", meta: dict | None = None) -> AssetHandle:
        """上传/登记一个资产版本：字节以 sha256 自证，不符即拒绝；同字节去重复用。"""
        ...

    def read_asset(self, ref: str) -> bytes:
        """按稳定引用读取原始字节；引用不存在即报错（默认拒绝，不猜）。"""
        ...

    def asset_url(self, ref: str) -> str:
        """稳定引用对应的访问地址（真实接口确认为直链或代理后由实现给出）。"""
        ...


class MockAssetStore:
    """内存态 Mock 资产接口（离线测试/探针干跑；非真实路线实现）。

    - put：声明 sha256 与字节不一致 → ``AssetStoreError``；同字节去重返回同一引用；
    - read/url：未知引用一律 ``AssetStoreError``（默认拒绝）；
    - ``stored_refs()`` 供测试断言去重行为。
    """

    def __init__(self) -> None:
        self._by_ref: dict[str, bytes] = {}
        self._sha_to_ref: dict[str, str] = {}

    def put_asset(self, asset_id: str, *, content: bytes, content_sha256: str,
                  caption: str = "", meta: dict | None = None) -> AssetHandle:
        actual = hashlib_sha256(content)
        if content_sha256 != actual:
            raise AssetStoreError(
                f"资产 {asset_id} 声明 sha256 与字节不符"
                f"（声明 {content_sha256[:12]}… ≠ 实际 {actual[:12]}…）；拒绝入库")
        ref = self._sha_to_ref.get(actual)
        if ref is None:
            ref = f"mockasset:{asset_id}:{actual[:12]}"
            self._by_ref[ref] = content
            self._sha_to_ref[actual] = ref
        return AssetHandle(asset_id=asset_id, ref=ref, content_sha256=actual,
                           url=self.asset_url(ref))

    def read_asset(self, ref: str) -> bytes:
        data = self._by_ref.get(ref)
        if data is None:
            raise AssetStoreError(f"资产引用不存在：{ref}")
        return data

    def asset_url(self, ref: str) -> str:
        if ref not in self._by_ref:
            raise AssetStoreError(f"资产引用不存在：{ref}")
        return f"mock://assets/{ref}"

    def stored_refs(self) -> list[str]:
        return sorted(self._by_ref)


def hashlib_sha256(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


__all__ = [
    "AssetHandle", "AssetStore", "AssetStoreError", "MockAssetStore",
]
