from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator

# Generic problem names. ``eco`` is functional ECO between an implementation and
# old/new specifications; ``eco-weighted`` is resource-aware rectification of an
# implementation against one golden specification with per-signal weights.
TASKS = ('reverse', 'eco', 'eco-weighted')
# Earlier contest-named spellings stay accepted and are normalized on input.
TASK_ALIASES = {'eco2021': 'eco', 'eco2017': 'eco-weighted'}


def canonical_task(task):
    return TASK_ALIASES.get(task, task)


class OpenTarget(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    path: str
    task: Literal['reverse', 'eco', 'eco-weighted', 'eco2017', 'eco2021'] = 'reverse'

    @field_validator('task')
    @classmethod
    def _canonical(cls, value):
        return canonical_task(value)
    golden: str | None = None
    old_spec: str | None = None
    weights: str | None = None
    seed: int = 0
    # Reverse AIGER targets only: analyze a proved primitive-gate Verilog view.
    structural_view: bool = False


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
