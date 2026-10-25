from pydantic import BaseModel


class ImportedDocument(BaseModel):
    doc_id: str
    filename: str
    format: str
    parse_payload: dict
    payload_sha256: str
    simulated: bool = True
    source_label: str = ""
