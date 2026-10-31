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


class BatchItem(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    operation: str
    arguments: dict = Field(default_factory=dict)
    timeout: float = Field(default=60.0, gt=0, le=28800, allow_inf_nan=False)


class BatchCall(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    session_id: str
    calls: list[BatchItem] = Field(min_length=1, max_length=8)
    timeout: float = Field(default=60.0, gt=0, le=28800, allow_inf_nan=False)
    expected_revision: int | None = None
