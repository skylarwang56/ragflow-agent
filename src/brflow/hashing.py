import hashlib
import json


def canonical_json(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_hash(obj) -> str:
    return sha256_hex(canonical_json(obj))


# 领域内容白名单构造器（实现在 models/hashing.py；models 侧不反向导入本模块，避免循环导入）
from .models.hashing import object_content_payload  # noqa: E402
