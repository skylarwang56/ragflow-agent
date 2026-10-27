"""审计事件服务：追加-only 事件 + 哈希链 + 链校验。

事件与业务写入共用调用方事务的 conn（同事务纪律，见计划 Task 5）。
不记录 raw prompt/output：details 只放调用方显式给出的结构化摘要。
"""
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from ..hashing import canonical_hash
from ..storage import ids
from ..storage.tables import audit_events
from ..util import utc_now_iso

GENESIS = "GENESIS"

# 参与 hash 计算的全部业务字段（排除 seq 与 hash 本身）
_PAYLOAD_FIELDS = ("event_id", "ts", "actor", "action", "entity_type", "entity_id",
                   "entity_version", "content_hash", "task_id", "details", "prev_hash")

# prev_hash 唯一冲突后的尝试上限（含首次）：实测并发下一次重试即收敛，
# 上限只是防御性边界——SQLite 默认 busy 等待 + 语句级中止保证事务仍有效。
# 重试收敛的前提（评审后加固注记，评审 APPROVE 建议钉住）：当前库为默认
# 回滚日志（非 WAL）模式，重试中的链头重读必见最新已提交链头；若启用 WAL
# （事务内快照读），同事务重读可能仍见旧快照、重试恒冲突——启用 WAL 前必须
# 重新验证本重试路径（tests/unit/test_fix_wp2.py 的耗尽/非 prev_hash 边界用例）。
_MAX_APPEND_ATTEMPTS = 3


def append_event(conn, *, actor, action, entity_type, entity_id,
                 entity_version=None, content_hash=None, task_id=None, details=None) -> str:
    """在**调用方事务的 conn** 上追加一条审计事件并纳入哈希链；返回 event_id。

    读 last hash → 构造 payload → hash = canonical_hash(payload) → INSERT。
    用表式 insert（而非 text()）：details 走 JSON 类型绑定——pysqlite 的 text()
    无法绑定 dict 参数（实测 ProgrammingError），且 JSON 类型保证 details 以
    dict 回读，verify 重算才能与写入侧一致。

    并发保护（R4 修复，实测脚本验证过的行为依赖）：prev_hash 唯一约束保证合法
    链中每个 hash 只能作为 prev 出现一次——两个连接读到同一链头后先后 INSERT，
    后者必然 IntegrityError；SQLite 唯一冲突是语句级中止（外层事务保持有效，
    先前语句的变更保留），故在同一 conn 同一事务内重读链头、重算 hash 重试
    （有界）。跨连接、跨进程安全，不引入进程内锁。重试耗尽 → 原样抛出最后一
    次冲突：调用方事务整体回滚，不产生"业务写入成功而审计事件缺失"的提交。
    """
    last_conflict: IntegrityError | None = None
    for _ in range(_MAX_APPEND_ATTEMPTS):
        row = conn.execute(sa.text(
            "SELECT hash FROM audit_events ORDER BY seq DESC LIMIT 1")).first()
        prev_hash = row[0] if row else GENESIS
        event_id = ids.new_event_id()
        payload = {
            "event_id": event_id, "ts": utc_now_iso(), "actor": actor, "action": action,
            "entity_type": entity_type, "entity_id": entity_id,
            "entity_version": entity_version, "content_hash": content_hash,
            "task_id": task_id, "details": details or {},
            "prev_hash": prev_hash,
        }
        try:
            conn.execute(audit_events.insert().values(**payload, hash=canonical_hash(payload)))
            return event_id
        except IntegrityError as exc:
            if "audit_events.prev_hash" not in str(exc):
                raise  # 其余唯一冲突（如 event_id 撞名）不属于链并发，原样上抛
            last_conflict = exc
    raise last_conflict  # type: ignore[misc]


class AuditVerifier:
    @staticmethod
    def verify(engine) -> list[str]:
        """按 seq 顺序校验 prev_hash 链接与逐条 hash 重算；返回问题列表，空=链完整。"""
        problems: list[str] = []
        with engine.connect() as conn:
            rows = conn.execute(
                audit_events.select().order_by(audit_events.c.seq)).mappings().all()
        prev = GENESIS
        for r in rows:
            if r["prev_hash"] != prev:
                problems.append(f"seq={r['seq']} prev_hash 断链")
            payload = {k: r[k] for k in _PAYLOAD_FIELDS}
            if canonical_hash(payload) != r["hash"]:
                problems.append(f"seq={r['seq']} hash 重算不一致")
            prev = r["hash"]
        return problems
