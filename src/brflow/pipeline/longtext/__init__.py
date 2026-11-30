"""P2-A 长文预处理：来源结构递归分批、批次执行（checkpoint 端口）与跨批汇总。

公共入口（运行时与 ``scripts/preprocess_longtext.py`` 共用同一分块实现）：
- ``build_source_blocks``：解析载荷 → 来源块序（blocks.py）；
- ``plan_batches`` / ``assemble_batch_payload`` / ``validate_manifest``：批次清单
  （chunking.py，复用冻结契约 ``ModelBatchInput/BatchRange``）；
- ``execute_batches``：逐批执行、检查点恢复、截断有界重切（executor.py）；
- ``aggregate_batches``：跨批汇总与结构化异常（aggregate.py）。
"""
from .aggregate import AggregateResult, aggregate_batches
from .blocks import SourceBlockError, block_evidence, build_source_blocks
from .chunking import (
    DEFAULT_PROMPT_VERSION,
    DEFAULT_STRATEGY_VERSION,
    HASH_SCOPE,
    BatchCheckpointError,
    ChunkingError,
    LongtextBudget,
    assemble_batch_payload,
    plan_batches,
    validate_manifest,
)
from .executor import BatchRunReport, CallRecord, execute_batches

__all__ = [
    "DEFAULT_STRATEGY_VERSION", "DEFAULT_PROMPT_VERSION", "HASH_SCOPE",
    "LongtextBudget", "ChunkingError", "BatchCheckpointError", "SourceBlockError",
    "build_source_blocks", "block_evidence", "plan_batches", "assemble_batch_payload",
    "validate_manifest", "execute_batches", "BatchRunReport", "CallRecord",
    "aggregate_batches", "AggregateResult",
]
