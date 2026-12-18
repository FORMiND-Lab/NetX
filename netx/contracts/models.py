from typing import Literal
from pydantic import BaseModel, ConfigDict, Field

# Combinational and sequential gate-level netlist reverse engineering.
TASKS = ('reverse',)


def canonical_task(task):
    return task


class OpenTarget(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    path: str
    task: Literal['reverse'] = 'reverse'
    seed: int = 0
    # Reverse AIGER targets only: analyze a proved primitive-gate Verilog view.
    structural_view: bool = False
    # Optional sequential overrides (auto-detected from netlist/contract.json when omitted).
    cells_path: str | None = None
    top: str | None = None
    clock: str | None = None
    reset: str | None = None
    reset_active: Literal[0, 1] | None = None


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
