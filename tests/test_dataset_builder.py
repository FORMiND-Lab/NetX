import json
import os
import subprocess
from pathlib import Path

import pytest

from benchmarks.dataset import DatasetError, build, preflight, validate_sample
from benchmarks.dataset.builder import _git_metadata, _parse_autotune


SEQUENTIAL_FIXTURE = """
module arithmetic(input [7:0] a, b, output [15:0] product);
  assign product = a * b;
endmodule

module dut(input clk, rst, input [7:0] a, b, input select_product,
           output reg [15:0] result, output nonzero);
  wire [15:0] product;
  arithmetic u_arithmetic(.a(a), .b(b), .product(product));
  always @(posedge clk)
    if (rst)
      result <= 16'h0000;
    else
      result <= select_product ? product : {8'h00, a};
  assign nonzero = |result;
endmodule
"""


def make_source(tmp_path: Path, rtl: str = SEQUENTIAL_FIXTURE, name: str = "source") -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "design.v").write_text(rtl)
    (root / "LICENSE").write_text("Test fixture; MIT.\n")
    return root


def make_recipe(tmp_path: Path, sample_id: str = "fixture") -> Path:
    recipe = {
        "schema_version": 1,
        "id": sample_id,
        "project": {
            "name": "test fixture",
            "upstream_url": "https://example.invalid/fixture",
        },
        "source": {
            "top": "dut",
            "verilog_files": ["design.v"],
            "files": ["design.v", "LICENSE"],
            "include_dirs": [],
            "defines": [],
        },
        "arithmetic": {
            "modules": ["arithmetic"],
            "sequential": False,
        },
        "formal": {
            "clock": "clk",
            "reset": "rst",
            "reset_active": 1,
            "compare_outputs": ["result", "nonzero"],
            "expected": "equivalent",
            "proof_timeout_seconds": 30,
            "btor_depth": 5,
            "btor_timeout_seconds": 30,
        },
    }
    path = tmp_path / f"{sample_id}.json"
    path.write_text(json.dumps(recipe))
    return path


def test_prepare_only_builds_partial_sequential_sample(tmp_path: Path) -> None:
    source = make_source(tmp_path)
    recipe = make_recipe(tmp_path)
    sample = build(
        recipe,
        source,
        tmp_path / "data",
        prepare_only=True,
    )

    spec = (sample / "spec/model.v").read_text()
    control = (sample / "impl/model.v").read_text()
    gates = (sample / "impl/arithmetic_gates.v").read_text()
    miter = (sample / "formal/miter.sv").read_text()
    btor = (sample / "formal/miter.btor2").read_text()
    build_report = json.loads((sample / "reports/build.json").read_text())

    assert " * " in spec
    assert "\\$mul" not in gates
    assert any(gate in gates for gate in ("NAND2", "NOR2", "AND2", "XOR2"))
    assert (sample / "impl/primitive.lib").is_file()
    assert (sample / "impl/primitive_cells.v").is_file()
    library = (sample / "impl/primitive.lib").read_text()
    assert "cell(DFF_PP0)" in library
    assert "cell(ZERO)" not in library
    assert "cell(ONE)" not in library
    assert "module ZERO" not in (sample / "impl/primitive_cells.v").read_text()
    assert "module impl__dut" in control
    assert "always @(posedge clk)" in control
    assert "module impl__arithmetic" not in control
    assert miter.startswith("module top(")
    assert "assume(rst == 1'b1)" in miter
    assert "if (f_past_valid) assert" in miter
    assert any(" state " in f" {line} " for line in btor.splitlines())
    assert any(" next " in f" {line} " for line in btor.splitlines())
    assert any(" bad " in f" {line} " for line in btor.splitlines())
    assert build_report["structure"]["same_source_control_match"] is True
    assert json.loads((sample / "reports/formal.json").read_text())["proof"]["status"] == "NOT_RUN"
    btor_sby = (sample / "formal/btor_benchmark.sby").read_text()
    assert "[autotune]" not in btor_sby
    assert "chformal -lower" not in btor_sby
    assert "chformal -lower" not in (
        sample / "formal/equivalence.sby"
    ).read_text()
    engine_lines = [
        line
        for line in btor_sby.splitlines()
        if line.startswith("btor ")
    ]
    assert engine_lines
    assert all(line.split()[1] in {"btormc", "pono", "rIC3"} for line in engine_lines)

    validation = validate_sample(sample)
    assert validation["valid"] is True
    assert validation["proof"] == "NOT_RUN"
    for path in sample.rglob("*"):
        if path.is_file() and "source" not in path.relative_to(sample).parts:
            assert str(tmp_path) not in path.read_text()


def test_supports_combinational_top(tmp_path: Path) -> None:
    rtl = """
module arithmetic(input [3:0] a, b, output [7:0] product);
  assign product = a * b;
endmodule
module dut(input [3:0] a, b, input select_product,
           output [7:0] result, output nonzero);
  wire [7:0] product;
  arithmetic u_arithmetic(a, b, product);
  assign result = select_product ? product : {4'h0, a};
  assign nonzero = |result;
endmodule
"""
    source = make_source(tmp_path, rtl)
    recipe = json.loads(make_recipe(tmp_path, "combinational").read_text())
    recipe["formal"]["clock"] = None
    recipe["formal"]["reset"] = None
    recipe_path = tmp_path / "combinational.json"
    recipe_path.write_text(json.dumps(recipe))
    sample = build(recipe_path, source, tmp_path / "data", prepare_only=True)
    miter = (sample / "formal/miter.sv").read_text()
    assert "always @*" in miter
    assert "f_past_valid" not in miter
    equivalence_sby = (sample / "formal/equivalence.sby").read_text()
    assert "mode bmc" in equivalence_sby
    assert "depth 1" in equivalence_sby
    assert "chformal -lower" in equivalence_sby


def test_stateful_arithmetic_requires_explicit_contract(tmp_path: Path) -> None:
    rtl = """
module arithmetic(input clk, input [7:0] a, b, output reg [15:0] product);
  always @(posedge clk) product <= a * b;
endmodule
module dut(input clk, rst, input [7:0] a, b, input select_product,
           output [15:0] result, output nonzero);
  arithmetic u_arithmetic(clk, a, b, result);
  assign nonzero = |result;
endmodule
"""
    source = make_source(tmp_path, rtl)
    recipe = make_recipe(tmp_path, "stateful_arithmetic")
    with pytest.raises(DatasetError, match="contains state.*sequential=false"):
        build(recipe, source, tmp_path / "data", prepare_only=True)

    recipe_data = json.loads(recipe.read_text())
    recipe_data["id"] = "stateful_arithmetic_allowed"
    recipe_data["arithmetic"]["sequential"] = True
    allowed = tmp_path / "stateful_arithmetic_allowed.json"
    allowed.write_text(json.dumps(recipe_data))
    sample = build(allowed, source, tmp_path / "data", prepare_only=True)
    gates = (sample / "impl/arithmetic_gates.v").read_text()
    assert "\\$mul" not in gates
    assert "DFF_P " in gates
    assert "$_SDFF_" not in gates
    assert "$_DFF_" not in gates


def test_parameterized_arithmetic_can_include_submodules(tmp_path: Path) -> None:
    rtl = """
module helper #(parameter W = 4)
  (input [W-1:0] a, b, output [W:0] sum);
  assign sum = a + b;
endmodule
module arithmetic #(parameter W = 4)
  (input [W-1:0] a, b, output [2*W-1:0] result);
  wire [W:0] sum;
  helper #(.W(W)) i_helper(a, b, sum);
  assign result = (a * b) + sum;
endmodule
module dut(input clk, rst, input [3:0] a, b, input select_product,
           output [7:0] result, output nonzero);
  arithmetic #(.W(4)) i_arithmetic(a, b, result);
  assign nonzero = |result;
endmodule
"""
    source = make_source(tmp_path, rtl)
    recipe_data = json.loads(
        make_recipe(tmp_path, "parameterized_hierarchy").read_text()
    )
    recipe_data["arithmetic"]["include_submodules"] = True
    recipe = tmp_path / "parameterized_hierarchy.json"
    recipe.write_text(json.dumps(recipe_data))

    sample = build(recipe, source, tmp_path / "data", prepare_only=True)
    gates = (sample / "impl/arithmetic_gates.v").read_text()
    structure = json.loads((sample / "reports/build.json").read_text())[
        "structure"
    ]

    assert gates.count("module ") == 2
    assert "\\$mul" not in gates
    assert "\\$add" not in gates
    assert structure["requested_arithmetic_modules"] == ["arithmetic"]
    assert len(structure["arithmetic_modules"]) == 2


def test_rejects_missing_source_and_bad_manifest(tmp_path: Path) -> None:
    source = make_source(tmp_path)
    recipe_path = make_recipe(tmp_path, "bad_manifest")
    recipe = json.loads(recipe_path.read_text())
    recipe["source"]["verilog_files"] = ["missing.v"]
    recipe_path.write_text(json.dumps(recipe))
    with pytest.raises(DatasetError, match="missing from source.files"):
        build(recipe_path, source, tmp_path / "data", prepare_only=True)


def test_refuses_to_overwrite_existing_sample(tmp_path: Path) -> None:
    source = make_source(tmp_path)
    recipe = make_recipe(tmp_path, "no_overwrite")
    build(recipe, source, tmp_path / "data", prepare_only=True)
    unrelated = tmp_path / "data" / "unrelated"
    unrelated.mkdir()
    marker = unrelated / "keep"
    marker.write_text("keep")
    with pytest.raises(DatasetError, match="refusing to overwrite"):
        build(recipe, source, tmp_path / "data", prepare_only=True)
    assert marker.read_text() == "keep"


def test_modified_impl_root_is_recorded(tmp_path: Path) -> None:
    spec_source = make_source(tmp_path, name="spec_source")
    impl_rtl = SEQUENTIAL_FIXTURE.replace(
        "select_product ? product : {8'h00, a}",
        "select_product ? product : {8'h00, b}",
    )
    impl_source = make_source(tmp_path, impl_rtl, name="impl_source")
    recipe = make_recipe(tmp_path, "modified_control")
    sample = build(
        recipe,
        spec_source,
        tmp_path / "data",
        impl_root=impl_source,
        prepare_only=True,
    )
    manifest = json.loads((sample / "manifest.json").read_text())
    report = json.loads((sample / "reports/build.json").read_text())
    assert manifest["source"]["impl"]["same_as_spec"] is False
    assert report["same_source"] is False


def test_full_build_requires_sby_and_btor_solver(tmp_path: Path) -> None:
    flight = preflight()
    if flight["ok"]:
        pytest.skip("full OSS CAD Suite toolchain is installed")
    source = make_source(tmp_path)
    recipe = make_recipe(tmp_path, "missing_formal_tools")
    with pytest.raises(DatasetError, match="full build requirements are missing"):
        build(recipe, source, tmp_path / "data")


def test_sby_internal_timeout_is_reported_as_timeout() -> None:
    status, engine = _parse_autotune(
        "SBY summary: engine_0 (btor btormc) did not return a status\n"
        "SBY DONE (TIMEOUT, rc=8)\n"
    )
    assert status == "TIMEOUT"
    assert engine is None


def test_sby_lowercase_engine_status_records_selected_engine() -> None:
    status, engine = _parse_autotune(
        "SBY summary: engine_1 (btor pono) returned pass\n"
        "SBY DONE (PASS, rc=0)\n"
    )
    assert status == "PASS"
    assert engine == "btor pono"


def test_nested_archive_is_not_attributed_to_parent_git_repo(
    tmp_path: Path,
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    source_root = tmp_path / "data" / "downloaded-archive"
    source_root.mkdir(parents=True)

    metadata = _git_metadata(source_root)

    assert metadata == {
        "is_git": False,
        "origin": None,
        "head": None,
        "dirty": None,
    }


def test_or1200_integration_when_source_is_supplied(tmp_path: Path) -> None:
    root_value = os.environ.get("OR1200_ROOT")
    if not root_value:
        pytest.skip("set OR1200_ROOT to run the offline OR1200 integration test")
    if not preflight()["ok"]:
        pytest.skip("full OSS CAD Suite toolchain is required")
    recipe = Path("benchmarks/dataset/recipes/or1200_mult_mac.json")
    sample = build(recipe, Path(root_value), tmp_path / "data")
    report = validate_sample(sample)
    assert report["proof"] == "PASS"
    assert report["btor2"]["bad_count"] >= 1
