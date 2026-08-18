import json
import os
import subprocess
from pathlib import Path

import pytest

from benchmarks.dataset import DatasetError, build, preflight, validate_sample
from benchmarks.dataset.builder import _generate_dut, _parse_autotune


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


def make_source(
    tmp_path: Path, rtl: str = SEQUENTIAL_FIXTURE, name: str = "source"
) -> Path:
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
    gates = (sample / "impl/netlist.v").read_text()
    dut = (sample / "formal/dut.sv").read_text()
    btor = (sample / "formal/dut.btor2").read_text()
    aig = (sample / "formal/dut.aig").read_bytes()
    metadata = json.loads((sample / "meta.json").read_text())
    dataset_root = sample.parents[1]

    assert sample == tmp_path / "data/SEC/fixture"
    assert (dataset_root / "LEC").is_dir()
    assert (dataset_root / "SEC").is_dir()
    assert " * " in spec
    assert "\\$mul" not in gates
    assert any(gate in gates for gate in ("NAND2", "NOR2", "AND2", "XOR2"))
    assert not (sample / "impl/primitive.lib").exists()
    assert not (sample / "impl/primitive_cell.v").exists()
    assert (dataset_root / "lib/primitive.lib").is_file()
    assert (dataset_root / "lib/primitive_cell.v").is_file()
    library = (dataset_root / "lib/primitive.lib").read_text()
    assert "cell(DFF_PP0)" in library
    assert "cell(ZERO)" not in library
    assert "cell(ONE)" not in library
    assert "module ZERO" not in (dataset_root / "lib/primitive_cell.v").read_text()
    assert metadata == {
        "source": "https://example.invalid/fixture",
        "module": "dut",
        "ip": ["arithmetic"],
    }
    assert "module impl__dut" in control
    assert "always @(posedge clk)" in control
    assert "module impl__arithmetic" not in control
    assert dut.startswith("module dut(")
    assert "assume(rst == 1'b1)" in dut
    assert "if (f_past_valid) assert" in dut
    assert any(" state " in f" {line} " for line in btor.splitlines())
    assert any(" next " in f" {line} " for line in btor.splitlines())
    assert any(" bad " in f" {line} " for line in btor.splitlines())
    assert aig.startswith((b"aig", b"aag"))
    assert sorted(path.name for path in (sample / "formal").iterdir()) == [
        "dut.aig",
        "dut.btor2",
        "dut.sv",
    ]
    for transient in ("source", "reports", "logs", "traces"):
        assert not (sample / transient).exists()

    validation = validate_sample(sample)
    assert validation["valid"] is True
    assert validation["module"] == "dut"
    assert validation["ip"] == ["arithmetic"]
    for path in sample.rglob("*"):
        if path.is_file() and path.suffix != ".aig":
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
    assert sample == tmp_path / "data/LEC/combinational"
    dut = (sample / "formal/dut.sv").read_text()
    assert "always @*" in dut
    assert "f_past_valid" not in dut
    metadata = json.loads((sample / "meta.json").read_text())
    assert set(metadata) == {"source", "module", "ip"}


@pytest.mark.parametrize("architecture", ["wallace", "dadda"])
def test_structural_multiplier_architectures(tmp_path: Path, architecture: str) -> None:
    rtl = """
module arithmetic(input signed [4:0] a, input [3:0] b,
                  output signed [9:0] product);
  assign product = a * b;
endmodule
module dut(input signed [4:0] a, input [3:0] b,
           output signed [9:0] product);
  arithmetic u_arithmetic(a, b, product);
endmodule
"""
    source = make_source(tmp_path, rtl)
    sample_id = f"structural_{architecture}"
    recipe_data = json.loads(make_recipe(tmp_path, sample_id).read_text())
    recipe_data["formal"].update(
        {
            "clock": None,
            "reset": None,
            "compare_outputs": ["product"],
        }
    )
    recipe_data["arithmetic"]["multiplier_architecture"] = architecture
    recipe = tmp_path / f"{sample_id}.json"
    recipe.write_text(json.dumps(recipe_data))

    sample = build(recipe, source, tmp_path / "data", prepare_only=True)
    gates = (sample / "impl/netlist.v").read_text()
    multiplier = json.loads((sample / "impl/multiplier.json").read_text())

    assert "\\$mul" not in gates
    assert multiplier["architecture"] == architecture
    assert multiplier["generator"] == "netx-structural-v1"
    assert multiplier["configurations"]
    assert multiplier["configurations"][0]["partial_products"] == 20
    if architecture == "wallace":
        assert multiplier["configurations"][0]["half_adders"] == 0
    else:
        assert multiplier["configurations"][0]["half_adders"] > 0

    primitive = sample.parents[1] / "lib" / "primitive_cell.v"
    proof = subprocess.run(
        [
            "yosys",
            "-Q",
            "-p",
            (
                f"read_verilog -formal -sv {primitive} "
                "spec/model.v impl/model.v impl/netlist.v formal/dut.sv; "
                "prep -top dut; flatten; chformal -lower; opt_clean; "
                "sat -verify -prove-asserts"
            ),
        ],
        cwd=sample,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    assert proof.returncode == 0, proof.stdout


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
    gates = (sample / "impl/netlist.v").read_text()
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
    gates = (sample / "impl/netlist.v").read_text()
    metadata = json.loads((sample / "meta.json").read_text())

    assert gates.count("module ") == 2
    assert "\\$mul" not in gates
    assert "\\$add" not in gates
    assert metadata["ip"] == ["arithmetic"]


def test_rejects_missing_source_entry(tmp_path: Path) -> None:
    source = make_source(tmp_path)
    recipe_path = make_recipe(tmp_path, "bad_source_entry")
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


def test_modified_impl_root_builds_with_minimal_metadata(tmp_path: Path) -> None:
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
    metadata = json.loads((sample / "meta.json").read_text())
    assert metadata == {
        "source": "https://example.invalid/fixture",
        "module": "dut",
        "ip": ["arithmetic"],
    }


def test_elastic_output_alignment_delays_spec_only(tmp_path: Path) -> None:
    sample = tmp_path / "sample"
    (sample / "formal").mkdir(parents=True)
    design = {
        "modules": {
            "pipe": {
                "ports": {
                    "clk": {"direction": "input", "bits": [1]},
                    "rst_n": {"direction": "input", "bits": [2]},
                    "out_ready": {"direction": "input", "bits": [3]},
                    "in_valid": {"direction": "input", "bits": [4]},
                    "in_data": {"direction": "input", "bits": list(range(5, 13))},
                    "in_ready": {"direction": "output", "bits": [13]},
                    "out_valid": {"direction": "output", "bits": [14]},
                    "out_data": {
                        "direction": "output",
                        "bits": list(range(15, 23)),
                    },
                }
            }
        }
    }
    recipe = {
        "source": {"top": "pipe"},
        "formal": {
            "clock": "clk",
            "reset": "rst_n",
            "reset_active": 0,
            "compare_outputs": ["in_ready", "out_data", "out_valid"],
            "elastic_output_alignment": {
                "ready_input": "out_ready",
                "ready_output": "in_ready",
                "valid_output": "out_valid",
                "data_outputs": ["out_data"],
            },
        },
    }

    _generate_dut(sample, recipe, design)
    dut = (sample / "formal/dut.sv").read_text()

    assert ".out_ready(spec_align_ready)" in dut
    assert ".out_ready(out_ready)" in dut
    assert "assign spec_align_ready = ~spec_align_valid | out_ready;" in dut
    assert "spec_align_valid <= spec_out_valid;" in dut
    assert "spec_align_out_data <= spec_out_data;" in dut
    assert (
        "assert({spec_in_ready, spec_align_out_data, spec_align_valid} == "
        "{impl_in_ready, impl_out_data, impl_out_valid});"
    ) in dut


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
        "SBY summary: engine_1 (btor pono) returned pass\nSBY DONE (PASS, rc=0)\n"
    )
    assert status == "PASS"
    assert engine == "btor pono"


def test_or1200_integration_when_source_is_supplied(tmp_path: Path) -> None:
    root_value = os.environ.get("OR1200_ROOT")
    if not root_value:
        pytest.skip("set OR1200_ROOT to run the offline OR1200 integration test")
    if not preflight()["ok"]:
        pytest.skip("full OSS CAD Suite toolchain is required")
    recipe = Path("benchmarks/dataset/recipes/or1200_mult_mac.json")
    sample = build(recipe, Path(root_value), tmp_path / "data")
    report = validate_sample(sample)
    assert report["valid"] is True
    assert report["btor2"]["bad_count"] >= 1
