from pydantic import BaseModel

from .enums import ObjectType, ReviewState


class SourceRef(BaseModel):
    document_id: str
    locator: dict
    excerpt_hash: str


class ObjectVersion(BaseModel):
    object_id: str
    version: int
    otype: ObjectType
    title: str
    body: str
    image_refs: list[str] = []
    applicability: dict = {}
    source_refs: list[SourceRef] = []
    access_labels: list[str] = []
    review_state: ReviewState = ReviewState.DRAFT
    revision_of: dict | None = None  # {"object_id":..., "version":...}
    created_in_task: str | None = None
