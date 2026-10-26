"""CLI 组合根：库的显式 init / 打开守卫（计划 Task 17）。

纪律（Global Constraints、前序评审三条硬要求）：
- 只有 ``brflow init`` 创建库。业务命令在库不存在时明确失败提示 init——
  检查必须发生在建引擎**之前**（"目录存在但文件缺失"同属此路径：sqlite 驱动
  会在 connect 时静默创建空库文件，T2 实测教训）；
- 未迁移库（文件有效但无 alembic_version 表）→ 友好提示"库未初始化，请先运行
  brflow init"，不裸 traceback；
- "unable to open database file"（路径为目录/权限不足/目录缺失）→ 初始化/路径提示；
- 损坏库（malformed / not a database / quick_check 不过）→ StorageCorruptError
  （make_engine/check_sqlite_integrity 已翻译）；init 仅在显式 --isolate-corrupted
  时把原文件移入隔离文件名后重建，绝不静默覆盖；
- init 遇到"已存在但未初始化的有效库文件"同样要求显式 --isolate-corrupted（不静默接管）。
"""
import time
from pathlib import Path

from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from .auth.service import IdentityRegistry, load_identities
from .config import Settings
from .errors import BrflowError, StorageCorruptError
from .storage.db import check_sqlite_integrity, make_engine
from .storage.repo import Store
from .storage.schema import _MIGRATIONS_DIR, current_revision, upgrade_to_head


def _db_path(settings: Settings) -> Path:
    return Path(settings.db_url.removeprefix("sqlite:///"))


def _head_revision() -> str:
    from alembic.script import ScriptDirectory

    return ScriptDirectory(str(_MIGRATIONS_DIR)).get_current_head()


def _translate_open_error(exc: OperationalError, db_path: Path) -> BrflowError:
    if "unable to open database file" in str(exc):
        return BrflowError(
            f"无法打开数据库文件：{db_path}（目录不存在、权限不足或路径被其他文件占用）。"
            "请检查 BRFLOW_DATA_ROOT / BRFLOW_DB_URL 配置；若库从未初始化，请先运行 brflow init。")
    return BrflowError(
        f"数据库访问失败：{exc}。请检查路径与权限；若库从未初始化，请先运行 brflow init。")


def _open_engine(settings: Settings, db_path: Path) -> Engine:
    """建引擎并显式连接检查；OperationalError 翻译为中文提示（损坏错误原样上抛）。"""
    try:
        return make_engine(settings.db_url)
    except OperationalError as exc:
        raise _translate_open_error(exc, db_path) from exc


def _open_validated_engine(settings: Settings) -> tuple[Engine, Path]:
    """库文件存在（先于建引擎，防静默建库）→ 可打开 → 完整性通过。"""
    settings.check_db_url_supported()
    db_path = _db_path(settings)
    if not db_path.exists():
        raise BrflowError(
            f"数据库不存在：{db_path}。请先运行 brflow init 显式初始化"
            "（业务命令不会自动创建库，也不接受目录存在但文件缺失的空库）。")
    engine = _open_engine(settings, db_path)
    check_sqlite_integrity(engine)
    return engine, db_path


def _isolate(db_path: Path, label: str) -> None:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    target = db_path.with_name(f"brflow.corrupted-{stamp}")
    db_path.rename(target)
    print(f"已隔离{label}库文件：{target.name}（原文件保留，未删除）")


def init_store(settings: Settings, *, identities: Path | None,
               isolate_corrupted: bool) -> int:
    """brflow init：仅初始化新库 + 目录 + 可选种子身份；已初始化 → 提示跳过。"""
    settings.check_db_url_supported()
    db_path = _db_path(settings)
    if db_path.exists():
        engine = None
        try:
            engine = _open_engine(settings, db_path)
            check_sqlite_integrity(engine)
            try:
                initialized: bool | None = current_revision(engine) is not None
            except OperationalError:
                initialized = False  # 有效 sqlite 但未迁移（空库文件/外部库）
        except StorageCorruptError:
            # 页头损坏时 make_engine 的连接检查即抛（引擎可能未建出），统一在此处理
            if engine is not None:
                engine.dispose()
            if not isolate_corrupted:
                raise BrflowError(
                    f"库文件已存在且疑似损坏：{db_path}。"
                    "如确认重建，请使用 brflow init --isolate-corrupted"
                    "（原文件将移入隔离名，不删除）。")
            _isolate(db_path, "损坏")
        else:
            engine.dispose()
            if initialized:
                print("库已初始化，跳过（如需结构升级请运行 brflow db upgrade）。")
                return 0
            if not isolate_corrupted:
                raise BrflowError(
                    f"库文件已存在但未初始化（空库或非 brflow 库）：{db_path}。"
                    "这可能由 SQLite 静默建空文件或外部工具产生；如确认重建，"
                    "请使用 brflow init --isolate-corrupted（原文件将移入隔离名，不删除）。")
            _isolate(db_path, "未初始化")
    for d in (settings.assets_dir, settings.exports_dir, settings.log_dir,
              settings.identities_file.parent):
        d.mkdir(parents=True, exist_ok=True)
    if identities is not None:
        if not identities.is_file():
            raise BrflowError(f"身份种子文件不存在：{identities}")
        settings.identities_file.write_bytes(identities.read_bytes())
    engine = make_engine(settings.db_url)  # 显式连接检查（不依赖惰性建连）
    try:
        upgrade_to_head(engine)
    finally:
        engine.dispose()
    print(f"已初始化：{db_path}")
    return 0


def upgrade_store(settings: Settings) -> int:
    """brflow db upgrade：显式执行待定 schema 迁移（普通命令不自动升级）。

    库文件存在但未初始化（无 alembic_version 表/无版本记录，如外部工具或 SQLite
    静默创建的空库）→ 拒绝并提示 init：不静默接管外部库，与 init 的
    --isolate-corrupted 显式隔离纪律对称（评审修复 4；选简单方案，不加额外旗标）。
    """
    engine, db_path = _open_validated_engine(settings)
    try:
        try:
            revision = current_revision(engine)
        except OperationalError as exc:
            raise BrflowError(
                f"库未初始化（缺少迁移版本表）：{db_path}。"
                "brflow db upgrade 不接管外部库或空库文件；请先运行 brflow init。") from exc
        if revision is None:
            raise BrflowError(
                f"库未初始化（无迁移版本记录）：{db_path}。"
                "brflow db upgrade 不接管外部库或空库文件；请先运行 brflow init。")
        upgrade_to_head(engine)
    finally:
        engine.dispose()
    print(f"结构升级完成（已到 head）：{db_path}")
    return 0


def open_store(settings: Settings) -> tuple[Store, IdentityRegistry]:
    """业务命令组合根：库存在/可打开/完整/迁移到 head → (Store, 身份注册表)。

    任何一步不满足 → BrflowError（中文提示，退出码 1），绝不静默创建/升级/重建。
    """
    engine, db_path = _open_validated_engine(settings)
    try:
        revision = current_revision(engine)
    except OperationalError as exc:
        engine.dispose()
        raise BrflowError(
            f"库未初始化（缺少迁移版本表）：{db_path}。"
            "该文件可能是外部工具或 SQLite 静默创建的空库；请先运行 brflow init。") from exc
    head = _head_revision()
    if revision != head:
        engine.dispose()
        raise BrflowError(
            f"库结构版本落后（当前 {revision}，代码需要 {head}）。请运行 brflow db upgrade。")
    try:
        registry = load_identities(settings.identities_file)
    except BrflowError:
        engine.dispose()
        raise
    except Exception as exc:  # JSON/结构/角色取值问题 → 中文提示，不裸 traceback
        engine.dispose()
        raise BrflowError(
            f"身份配置无法解析：{settings.identities_file}（{exc}）。"
            "请检查 JSON 格式与 roles 取值，或用 brflow init --identities 重新放置种子。") from exc
    return Store(engine, settings), registry
