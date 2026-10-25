from pydantic import BaseModel


class FlowStepRef(BaseModel):
    flow_object_id: str
    flow_version: int
    step_object_id: str
    step_version: int
    position: int
    conditions: dict = {}
