from pydantic import BaseModel

from .enums import AssetOrigin


class Asset(BaseModel):
    asset_id: str
    kind: str = "image"
    rel_path: str
    sha256: str
    byte_size: int
    origin: AssetOrigin
    source_ref: dict = {}
    access_labels: list[str] = []


class VisionUnderstanding(BaseModel):
    und_id: str
    asset_id: str
    task_id: str
    source_locator: dict = {}
    context_ref: dict = {}
    description: str
    ocr_text: str | None = None
    conflict_detected: bool = False
    adapter: str
    adapter_version: str
