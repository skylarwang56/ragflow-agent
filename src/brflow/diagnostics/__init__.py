"""诊断命令支撑（计划 Task 18）：审计链检查与 doctor 聚合诊断。

边界：
- doctor 诊断的恰是"坏环境"，自身绝不抛异常：任何一项失败降级为失败/未检查，
  逐项输出，由 CLI 计算总体退出码；
- 诊断只读（PRAGMA、迁移版本、哈希链重算、配置解析），不写库、不改状态、不修复；
- doctor 不要求调用者身份：身份配置损坏是诊断对象之一，要求身份会形成死锁；
- 迁移检查语义见 migrate_check 模块（结构版本三态，非"MySQL 兼容性证明"）。
"""
import json
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.exc import OperationalError

from ..audit.service import AuditVerifier
from ..config import Settings
from ..errors import StorageCorruptError
from ..storage.db import check_sqlite_integrity, make_engine
from .migrate_check import full_object_hash_check, migrate_check

__all__ = ["audit_chain_check", "doctor_report", "full_object_hash_check",
           "migrate_check"]


def _item(item: str, ok: bool, detail: str) -> dict:
    return {"item": item, "ok": ok, "detail": detail}


def audit_chain_check(engine) -> tuple[bool, str]:
    """审计链检查：完整 → (True, "完整 N 条事件")；问题 → (False, 指名 seq 的清单)。"""
    problems = AuditVerifier.verify(engine)
    with engine.connect() as conn:
        n = conn.execute(sa.text("SELECT COUNT(*) FROM audit_events")).scalar_one()
    if problems:
        return False, f"发现 {len(problems)} 处问题：" + "；".join(problems)
    return True, f"完整 {n} 条事件"


def doctor_report(settings: Settings) -> list[dict]:
    """聚合诊断：完整性 → 迁移版本 → 审计链 → 身份配置，逐项 {item, ok, detail}。

    库不可用（不存在/无法打开/完整性失败）时，后续库检查项按"未检查"计失败；
    身份配置独立于库，始终检查。
    """
    items: list[dict] = []
    db_path = Path(settings.db_url.removeprefix("sqlite:///"))
    engine = None
    open_failure: str | None = None

    # 1) 完整性（含"库能否打开"）
    if not db_path.exists():
        open_failure = f"数据库不存在：{db_path}（请先运行 brflow init）"
        items.append(_item("完整性", False, open_failure))
    else:
        try:
            engine = make_engine(settings.db_url)
        except StorageCorruptError as exc:
            open_failure = str(exc)
        except OperationalError as exc:
            open_failure = (f"数据库无法打开：{exc}"
                            "（若从未初始化请先运行 brflow init；路径或权限问题请检查配置）")
        if open_failure is not None:
            items.append(_item("完整性", False, open_failure))
        else:
            try:
                check_sqlite_integrity(engine)
            except StorageCorruptError as exc:
                open_failure = str(exc)
                engine.dispose()
                engine = None
                items.append(_item("完整性", False, open_failure))
            else:
                items.append(_item("完整性", True, "通过（quick_check=ok）"))

    # 2) 迁移版本 + 3) 审计链（依赖库可用）
    if engine is None:
        items.append(_item("迁移版本", False, f"未检查：{open_failure}"))
        items.append(_item("审计链", False, f"未检查：{open_failure}"))
    else:
        try:
            r = migrate_check(engine)
            if r["ok"]:
                items.append(_item(
                    "迁移版本", True,
                    f"一致（current={r['current']}，head={r['head']}；"
                    "SQLite 自测，不代表 MySQL 兼容）"))
                ok, detail = audit_chain_check(engine)
                items.append(_item("审计链", ok, detail))
            else:
                items.append(_item("迁移版本", False,
                                   r["mismatch_reason"] + "（SQLite 自测，不代表 MySQL 兼容）"))
                # head 读取失败与"版本落后"都属迁移检查未通过，但审计链未检查的原因不同
                why = ("未检查：迁移版本读取失败" if r["head"] is None
                       else "未检查：迁移版本不一致")
                items.append(_item("审计链", False, why))
        finally:
            engine.dispose()

    # 4) 身份配置（独立于库）
    items.append(_identities_item(settings))
    return items


def _identities_item(settings: Settings) -> dict:
    """身份配置可读性与基本形状校验（独立解析，不依赖 auth 层的惰性角色校验）。"""
    path = settings.identities_file
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _item("身份配置", False,
                     f"身份配置不存在：{path}（请先 brflow init --identities 或放置配置）")
    except (OSError, json.JSONDecodeError) as exc:
        return _item("身份配置", False, f"身份配置无法读取/解析：{path}（{exc}）")
    users = data.get("users") if isinstance(data, dict) else None
    if not isinstance(users, list) or not users:
        return _item("身份配置", False, f"身份配置缺少非空 users 清单：{path}")
    for u in users:
        if not isinstance(u, dict) or not isinstance(u.get("user_id"), str):
            return _item("身份配置", False, f"身份配置存在缺少 user_id 的条目：{path}")
        roles = u.get("roles")
        if not isinstance(roles, list) or any(
                r not in ("admin", "reviewer", "viewer") for r in roles):
            return _item("身份配置", False,
                         f"身份 {u.get('user_id')} 的 roles 非法（仅 admin/reviewer/viewer）：{path}")
    return _item("身份配置", True, f"可读（{len(users)} 个用户）：{path}")
