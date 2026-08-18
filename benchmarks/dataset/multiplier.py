"""Structural multiplier generators used by the dataset builder.

Yosys has a named radix-4 Booth pass, but it does not expose named Wallace or
Dadda multiplier passes.  This module emits a parameter-specialized ``$mul``
techmap whose partial-product reduction schedule is controlled by NetX.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable


CUSTOM_MULTIPLIER_ARCHITECTURES = {"wallace", "dadda"}
MULTIPLIER_ARCHITECTURES = {
    "array",
    "booth",
    "booth-lowpower",
    *CUSTOM_MULTIPLIER_ARCHITECTURES,
}


@dataclass(frozen=True, order=True)
class MultiplierConfig:
    a_width: int
    b_width: int
    y_width: int
    a_signed: bool
    b_signed: bool

    @classmethod
    def from_yosys_cell(cls, cell: dict[str, Any]) -> "MultiplierConfig":
        parameters = cell.get("parameters", {})

        def integer(name: str) -> int:
            value = parameters.get(name)
            if isinstance(value, int):
                return value
            if isinstance(value, str) and value and set(value) <= {"0", "1"}:
                return int(value, 2)
            raise ValueError(f"$mul has invalid {name} parameter: {value!r}")

        return cls(
            a_width=integer("A_WIDTH"),
            b_width=integer("B_WIDTH"),
            y_width=integer("Y_WIDTH"),
            a_signed=bool(integer("A_SIGNED")),
            b_signed=bool(integer("B_SIGNED")),
        )


class _Emitter:
    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.lines: list[str] = []
        self.index = 0
        self.full_adders = 0
        self.half_adders = 0

    def wire(self, stem: str) -> str:
        name = f"{self.prefix}_{stem}_{self.index}"
        self.index += 1
        self.lines.append(f"      wire {name};")
        return name

    def half_adder(self, left: str, right: str, stem: str) -> tuple[str, str]:
        result = self.wire(f"{stem}_sum")
        carry = self.wire(f"{stem}_carry")
        self.lines.append(f"      assign {result} = {left} ^ {right};")
        self.lines.append(f"      assign {carry} = {left} & {right};")
        self.half_adders += 1
        return result, carry

    def full_adder(
        self, left: str, right: str, third: str, stem: str
    ) -> tuple[str, str]:
        result = self.wire(f"{stem}_sum")
        carry = self.wire(f"{stem}_carry")
        self.lines.append(f"      assign {result} = {left} ^ {right} ^ {third};")
        self.lines.append(
            f"      assign {carry} = ({left} & {right}) | "
            f"({left} & {third}) | ({right} & {third});"
        )
        self.full_adders += 1
        return result, carry


def _partial_products(
    emitter: _Emitter, a_width: int, b_width: int, product_width: int
) -> list[list[str]]:
    columns: list[list[str]] = [[] for _ in range(product_width)]
    for a_index in range(a_width):
        for b_index in range(b_width):
            column = a_index + b_index
            if column >= product_width:
                continue
            bit = emitter.wire(f"pp_{a_index}_{b_index}")
            emitter.lines.append(
                f"      assign {bit} = a_magnitude[{a_index}] & b_magnitude[{b_index}];"
            )
            columns[column].append(bit)
    return columns


def _wallace_reduce(emitter: _Emitter, columns: list[list[str]]) -> list[list[str]]:
    stage = 0
    width = len(columns)
    while max((len(column) for column in columns), default=0) > 2:
        reduced: list[list[str]] = [[] for _ in range(width)]
        for column_index, column in enumerate(columns):
            cursor = 0
            group = 0
            while cursor + 2 < len(column):
                result, carry = emitter.full_adder(
                    column[cursor],
                    column[cursor + 1],
                    column[cursor + 2],
                    f"wallace_s{stage}_c{column_index}_g{group}",
                )
                reduced[column_index].append(result)
                if column_index + 1 < width:
                    reduced[column_index + 1].append(carry)
                cursor += 3
                group += 1
            reduced[column_index].extend(column[cursor:])
        columns = reduced
        stage += 1
    return columns


def _dadda_targets(maximum_height: int) -> list[int]:
    thresholds = [2]
    while thresholds[-1] < maximum_height:
        thresholds.append((thresholds[-1] * 3) // 2)
    if thresholds[-1] >= maximum_height:
        thresholds.pop()
    return list(reversed(thresholds))


def _dadda_reduce(emitter: _Emitter, columns: list[list[str]]) -> list[list[str]]:
    width = len(columns)
    maximum_height = max((len(column) for column in columns), default=0)
    for stage, target in enumerate(_dadda_targets(maximum_height)):
        reduced: list[list[str]] = [[] for _ in range(width)]
        for column_index, original in enumerate(columns):
            column = list(original)
            group = 0
            while len(column) + len(reduced[column_index]) > target:
                excess = len(column) + len(reduced[column_index]) - target
                if excess >= 2 and len(column) >= 3:
                    result, carry = emitter.full_adder(
                        column.pop(),
                        column.pop(),
                        column.pop(),
                        f"dadda_s{stage}_c{column_index}_g{group}",
                    )
                elif len(column) >= 2:
                    result, carry = emitter.half_adder(
                        column.pop(),
                        column.pop(),
                        f"dadda_s{stage}_c{column_index}_g{group}",
                    )
                else:
                    raise ValueError(
                        "cannot satisfy Dadda column target; generator bug"
                    )
                reduced[column_index].append(result)
                if column_index + 1 < width:
                    reduced[column_index + 1].append(carry)
                group += 1
            reduced[column_index].extend(column)
        columns = reduced
    if max((len(column) for column in columns), default=0) > 2:
        raise ValueError("Dadda reduction did not produce two rows")
    return columns


def _final_adder(
    emitter: _Emitter, columns: list[list[str]], product_width: int
) -> list[str]:
    carry = "1'b0"
    product: list[str] = []
    for column_index in range(product_width):
        bits = columns[column_index]
        left = bits[0] if bits else "1'b0"
        right = bits[1] if len(bits) > 1 else "1'b0"
        result, carry = emitter.full_adder(left, right, carry, f"final_c{column_index}")
        product.append(result)
    return product


def _match(config: MultiplierConfig) -> str:
    return " && ".join(
        (
            f"A_WIDTH == {config.a_width}",
            f"B_WIDTH == {config.b_width}",
            f"Y_WIDTH == {config.y_width}",
            f"A_SIGNED == {int(config.a_signed)}",
            f"B_SIGNED == {int(config.b_signed)}",
        )
    )


def _architecture_body(
    config: MultiplierConfig, architecture: str, branch: int
) -> tuple[list[str], dict[str, int]]:
    if architecture not in CUSTOM_MULTIPLIER_ARCHITECTURES:
        raise ValueError(f"unsupported custom multiplier architecture: {architecture}")
    if min(config.a_width, config.b_width, config.y_width) <= 0:
        raise ValueError(f"multiplier widths must be positive: {config}")

    full_product_width = config.a_width + config.b_width
    # Multiplication modulo 2**Y only depends on operand bits below Y. Match
    # Yosys' wreduce behavior so a low-bit observable cone does not pay for a
    # full-width partial-product matrix.
    product_width = min(config.y_width, full_product_width)
    core_a_width = min(config.a_width, product_width)
    core_b_width = min(config.b_width, product_width)
    emitter = _Emitter(f"netx_{architecture}_{branch}")
    lines = [
        f"      wire [{config.a_width - 1}:0] a_magnitude;",
        f"      wire [{config.b_width - 1}:0] b_magnitude;",
        "      wire product_negative;",
        f"      wire [{product_width - 1}:0] magnitude_product;",
        f"      wire [{product_width - 1}:0] signed_product;",
        (
            "      assign a_magnitude = "
            f"({int(config.a_signed)} && A[{config.a_width - 1}]) "
            "? (~A + 1'b1) : A;"
        ),
        (
            "      assign b_magnitude = "
            f"({int(config.b_signed)} && B[{config.b_width - 1}]) "
            "? (~B + 1'b1) : B;"
        ),
        (
            "      assign product_negative = "
            f"({int(config.a_signed)} && A[{config.a_width - 1}]) ^ "
            f"({int(config.b_signed)} && B[{config.b_width - 1}]);"
        ),
    ]
    columns = _partial_products(emitter, core_a_width, core_b_width, product_width)
    if architecture == "wallace":
        columns = _wallace_reduce(emitter, columns)
    else:
        columns = _dadda_reduce(emitter, columns)
    product = _final_adder(emitter, columns, product_width)
    lines.extend(emitter.lines)
    lines.append(
        "      assign magnitude_product = {" + ", ".join(reversed(product)) + "};"
    )
    lines.append(
        "      assign signed_product = product_negative "
        "? (~magnitude_product + 1'b1) : magnitude_product;"
    )
    if config.y_width <= product_width:
        lines.append(f"      assign Y = signed_product[{config.y_width - 1}:0];")
    else:
        extension = config.y_width - product_width
        extension_bit = (
            f"signed_product[{product_width - 1}]"
            if config.a_signed or config.b_signed
            else "1'b0"
        )
        lines.append(
            f"      assign Y = {{{{{extension}{{{extension_bit}}}}}, "
            "signed_product};"
        )
    return lines, {
        "partial_products": core_a_width * core_b_width,
        "full_adders": emitter.full_adders,
        "half_adders": emitter.half_adders,
    }


def generate_techmap(
    configs: Iterable[MultiplierConfig], architecture: str
) -> tuple[str, list[dict[str, Any]]]:
    unique = sorted(set(configs))
    if not unique:
        raise ValueError("no $mul configurations were supplied")
    if architecture not in CUSTOM_MULTIPLIER_ARCHITECTURES:
        raise ValueError(f"unsupported custom multiplier architecture: {architecture}")

    matches = [_match(config) for config in unique]
    lines = [
        "/* Generated by NetX; do not edit. */",
        '(* techmap_celltype = "$mul" *)',
        "module _netx_structural_multiplier(A, B, Y);",
        "  parameter A_SIGNED = 0;",
        "  parameter B_SIGNED = 0;",
        "  parameter A_WIDTH = 1;",
        "  parameter B_WIDTH = 1;",
        "  parameter Y_WIDTH = 1;",
        "  input [A_WIDTH-1:0] A;",
        "  input [B_WIDTH-1:0] B;",
        "  output [Y_WIDTH-1:0] Y;",
        "  wire _TECHMAP_FAIL_ = !("
        + " || ".join(f"({item})" for item in matches)
        + ");",
        "  generate",
    ]
    reports: list[dict[str, Any]] = []
    for index, config in enumerate(unique):
        keyword = "if" if index == 0 else "else if"
        lines.append(f"    {keyword} ({_match(config)}) begin: config_{index}")
        body, metrics = _architecture_body(config, architecture, index)
        lines.extend(body)
        lines.append("    end")
        reports.append(
            {
                "a_width": config.a_width,
                "b_width": config.b_width,
                "y_width": config.y_width,
                "a_signed": config.a_signed,
                "b_signed": config.b_signed,
                **metrics,
            }
        )
    lines.extend(("  endgenerate", "endmodule", ""))
    return "\n".join(lines), reports


def multiplier_configs(
    design: dict[str, Any], modules: Iterable[str]
) -> list[MultiplierConfig]:
    result: list[MultiplierConfig] = []
    design_modules = design.get("modules", {})
    for module_name in modules:
        module = design_modules.get(module_name, {})
        for cell in module.get("cells", {}).values():
            if isinstance(cell, dict) and cell.get("type") == "$mul":
                result.append(MultiplierConfig.from_yosys_cell(cell))
    return result
