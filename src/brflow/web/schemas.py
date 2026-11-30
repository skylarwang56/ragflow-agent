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


class ImageSlot(BaseModel):
    """edit-with-images 的配图槽位：asset_id（已有图）或 upload_index（files 顺序，
    从 0 起）二选一；两者同时给出或均缺失视为不合法（服务端校验并拒绝）。"""
    asset_id: str | None = None
    upload_index: int | None = None


class EditWithImagesRequest(BaseModel):
    """POST /api/tasks/{task_id}/objects/{obj_id}/edit-with-images 的 edit 载荷
    （冻结契约 §3）：文字 + 新图 + 顺序一次原子保存；未提供维度继承基准版本，
    images=[] 清空配图。"""
    base_version: int
    title: str | None = None
    body: str | None = None
    images: list[ImageSlot] | None = None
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
