"""审计事件服务：追加-only 事件 + 哈希链 + 链校验。

事件与业务写入共用调用方事务的 conn（同事务纪律，见计划 Task 5）。
不记录 raw prompt/output：details 只放调用方显式给出的结构化摘要。
"""
import sqlalchemy as sa

from ..hashing import canonical_hash
from ..storage import ids
from ..storage.tables import audit_events
from ..util import utc_now_iso

GENESIS = "GENESIS"

# 参与 hash 计算的全部业务字段（排除 seq 与 hash 本身）
_PAYLOAD_FIELDS = ("event_id", "ts", "actor", "action", "entity_type", "entity_id",
                   "entity_version", "content_hash", "task_id", "details", "prev_hash")


def append_event(conn, *, actor, action, entity_type, entity_id,
                 entity_version=None, content_hash=None, task_id=None, details=None) -> str:
    """在**调用方事务的 conn** 上追加一条审计事件并纳入哈希链；返回 event_id。

    读 last hash → 构造 payload → hash = canonical_hash(payload) → INSERT。
    用表式 insert（而非 text()）：details 走 JSON 类型绑定——pysqlite 的 text()
    无法绑定 dict 参数（实测 ProgrammingError），且 JSON 类型保证 details 以
    dict 回读，verify 重算才能与写入侧一致。
    """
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
    conn.execute(audit_events.insert().values(**payload, hash=canonical_hash(payload)))
    return event_id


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
