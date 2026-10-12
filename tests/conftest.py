"""Keep generated circuit fixtures in each pytest run directory."""

import pytest


@pytest.fixture(autouse=True)
def generated_circuits(tmp_path, request, monkeypatch):
    if hasattr(request.module, "GEN"):
        monkeypatch.setattr(request.module, "GEN", str(tmp_path / "generated"))
