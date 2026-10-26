from pydantic import BaseModel

from .enums import TaskStatus


class CheckpointItem(BaseModel):
    key: str
    status: str  # pending | done | failed
    result_ref: str | None = None
    error: str | None = None


class Checkpoint(BaseModel):
    stage: str
    input_fingerprint: str
    items: list[CheckpointItem] = []
    updated_at: str | None = None


class BuildTask(BaseModel):
    task_id: str
    status: TaskStatus
    run_token: str | None = None
    generation: int = 0
    checkpoint: Checkpoint | None = None
    # 阶段结果（键=checkpoint item key）：与 checkpoint 同事务写入，resume 取用
    stage_results: dict = {}
    input_fingerprint: str = ""
    config_snapshot: dict = {}
    document_ids: list[str] = []
    scope: dict = {}  # {"object_versions": {obj_id: version}, "relations": {flow_id: flow_version}}
    created_by: str = ""


class AdapterCall(BaseModel):
    call_id: str
    task_id: str
    stage: str
    checkpoint_item_key: str | None = None
    adapter: str
    adapter_version: str
    model_identifier: str | None = None
    model_id_status: str = "not_applicable"  # known | unknown | not_applicable
    prompt_version: str | None = None
    input_fingerprint: str = ""
    usage: dict = {}
    duration_ms: int = 0
    attempts: int = 1
    status: str = "ok"
    error: str | None = None
