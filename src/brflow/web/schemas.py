"""工作台请求模型（W4）：仅承载交互输入，不携带身份——操作者恒为受控配置项。"""
from pydantic import BaseModel, Field


class CreateTaskRequest(BaseModel):
    doc_ids: list[str] = Field(min_length=1)


class ObjectRef(BaseModel):
    object_id: str
    version: int


class EditRequest(BaseModel):
    base_version: int
    title: str | None = None
    body: str | None = None
    image_refs: list[str] | None = None
    applicability: dict | None = None
    reason: str = ""


class SplitRequest(BaseModel):
    base_version: int
    head_title: str
    tail_title: str
    body_head: str
    body_tail: str
    head_image_refs: list[str] = []


class MergeRequest(BaseModel):
    first: ObjectRef
    second: ObjectRef
    title: str


class ReorderRequest(BaseModel):
    base_version: int
    step_object_ids: list[str] = Field(min_length=1)
