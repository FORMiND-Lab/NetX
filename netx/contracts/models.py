from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


class OpenTarget(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    path: str
    task: Literal['reverse', 'eco2017', 'eco2021'] = 'reverse'
    golden: str | None = None
    old_spec: str | None = None
    weights: str | None = None
    seed: int = 0


class Call(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    session_id: str
    operation: str
    arguments: dict = Field(default_factory=dict)
    timeout: float = Field(default=60.0, gt=0, le=28800)
    expected_revision: int | None = None
