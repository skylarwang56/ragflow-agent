from pydantic import BaseModel

from .enums import Role


class ActorContext(BaseModel):
    user_id: str
    roles: list[Role]
    allowed_labels: list[str]
