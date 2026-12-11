"""Reference-free LOCA compression and operator metrics (arXiv:2611.25324).

Implements:
  - Section IV-A Boolean operator reduction:
      R = 1 - N_bool(answer) / N_bool(netlist)
    counting &, |, ^, and ~ after stripping comments and string literals.
  - Section III-C candidate selector:
      fewest total operators (including arithmetic, comparisons, shifts,
      selections, case items, and sequential assignments), tie-broken by line count.
  - Section V-C robustness checks:
      all-operator compression and table/selection share (case entries + ?:).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import re

LIFT_THRESHOLD_PCT = 60.0

_COMMENT_AND_STR_RE = re.compile(
    r"//[^\n]*|/\*.*?\*/|\"(?:\\.|[^\"\\])*\"",
    re.DOTALL,
)

# Multi-character Verilog operators ordered longest-first so lexing is unambiguous.
_ALL_OPS_RE = re.compile(
    r"<<<|>>>|===|!==|==|!=|<=|>=|<<|>>|&&|\|\||~&|~\||~\^|\^~|\*\*"
    r"|[&|^~+\-*/%<>!?:]"
)

_CASE_ITEM_RE = re.compile(
    r"^\s*(?:default|(?:[0-9]+'([bBoOdDhH])[0-9a-fA-FxXzZ_?]+|[0-9]+|[A-Za-z_][A-Za-z0-9_$]*)"
    r"(?:\s*,\s*(?:[0-9]+'[bBoOdDhH][0-9a-fA-FxXzZ_?]+|[0-9]+|[A-Za-z_][A-Za-z0-9_$]*))*)\s*:",
    re.MULTILINE,
)


def strip_comments_and_strings(verilog: str) -> str:
    """Remove Verilog // comments, /* ... */ comments, and string literals."""
    def _repl(match: re.Match[str]) -> str:
        text = match.group(0)
        if text.startswith("/*"):
            return "\n" * text.count("\n")
        return ""
    return _COMMENT_AND_STR_RE.sub(_repl, verilog)


def non_empty_line_count(verilog: str) -> int:
    """Count non-blank lines after stripping comments."""
    cleaned = strip_comments_and_strings(verilog)
    return sum(1 for ln in cleaned.splitlines() if ln.strip())


def count_bool_operators(verilog: str) -> dict[str, int]:
    """Count LOCA Boolean operators (&, |, ^, ~) after comment/string stripping.

    Returns both:
      - `char_total`: strict raw occurrence count of &, |, ^, ~ (matches literal
        character counting; conservative because && counts as 2 and || as 2).
      - `bitwise_total`: lexical bitwise operator count (&, |, ^, ~, ~&, ~|, ~^, ^~)
        excluding logical && and ||.
    """
    cleaned = strip_comments_and_strings(verilog)
    c_and = cleaned.count("&")
    c_or = cleaned.count("|")
    c_xor = cleaned.count("^")
    c_not = cleaned.count("~")
    char_total = c_and + c_or + c_xor + c_not

    # Lexical bitwise count excludes logical && and ||
    n_land = len(re.findall(r"&&", cleaned))
    n_lor = len(re.findall(r"\|\|", cleaned))
    bitwise_total = char_total - 2 * n_land - 2 * n_lor
    return {
        "char_total": char_total,
        "bitwise_total": bitwise_total,
        "and": c_and,
        "or": c_or,
        "xor": c_xor,
        "not": c_not,
        "logical_and": n_land,
        "logical_or": n_lor,
    }


@dataclass(frozen=True)
class OperatorMetrics:
    n_bool_char: int
    n_bool_bitwise: int
    n_all_ops: int
    n_ternary: int
    n_case_items: int
    n_nonblocking: int
    line_count: int
    pyslang_cost: int | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def count_all_operators(verilog: str, *, try_pyslang: bool = False, top: str | None = None) -> OperatorMetrics:
    """Count Boolean, total lexical, ternary/case, and optional pyslang AST operators."""
    cleaned = strip_comments_and_strings(verilog)
    b = count_bool_operators(verilog)
    tokens = _ALL_OPS_RE.findall(cleaned)
    n_ternary = tokens.count("?")
    n_nonblocking = tokens.count("<=")
    # Count case labels (only inside case/casez/casex blocks to avoid label false positives)
    n_case_items = 0
    in_case = 0
    for ln in cleaned.splitlines():
        s = ln.strip()
        if re.match(r"^(?:unique\s+|priority\s+)?case[xz]?\b", s):
            in_case += 1
            continue
        if in_case > 0:
            if re.match(r"^endcase\b", s):
                in_case -= 1
                continue
            if _CASE_ITEM_RE.match(ln):
                n_case_items += 1

    # Total operators = all operator tokens (count '?:' once instead of '?' and ':') + case items
    n_colon = tokens.count(":")
    # Exclude non-ternary colons (bit slices [7:0] and case labels) from operator count
    n_all_ops = len(tokens) - n_colon + n_case_items

    pyslang_cost: int | None = None
    if try_pyslang:
        try:
            from netx.providers.rtl_cost import source_cost
            pyslang_cost = int(source_cost(verilog, top=top)["cost"])
        except Exception:
            pyslang_cost = None

    return OperatorMetrics(
        n_bool_char=b["char_total"],
        n_bool_bitwise=b["bitwise_total"],
        n_all_ops=n_all_ops,
        n_ternary=n_ternary,
        n_case_items=n_case_items,
        n_nonblocking=n_nonblocking,
        line_count=non_empty_line_count(verilog),
        pyslang_cost=pyslang_cost,
    )


@dataclass(frozen=True)
class CompressionMetrics:
    netlist_bool: int
    answer_bool_char: int
    answer_bool_bitwise: int
    r_pct: float                 # Conservative R using strict char count (&, |, ^, ~)
    r_bitwise_pct: float         # Lexical bitwise R (excluding &&, ||)
    netlist_all_ops: int
    answer_all_ops: int
    r_all_ops_pct: float
    table_sel_count: int         # case_items + ternary ?:
    table_sel_pct_of_netlist: float
    line_count: int
    meets_lift_threshold: bool   # R > 60%

    def to_dict(self) -> dict:
        return asdict(self)


def compute_compression(netlist_verilog: str, answer_verilog: str) -> CompressionMetrics:
    """Compute exact LOCA compression metrics between anonymized netlist and candidate RTL."""
    nl = count_all_operators(netlist_verilog)
    ans = count_all_operators(answer_verilog)
    denom_bool = max(1, nl.n_bool_char)
    denom_all = max(1, nl.n_all_ops)

    r_pct = round(100.0 * (1.0 - ans.n_bool_char / denom_bool), 2)
    r_bitwise_pct = round(100.0 * (1.0 - ans.n_bool_bitwise / denom_bool), 2)
    r_all_ops_pct = round(100.0 * (1.0 - ans.n_all_ops / denom_all), 2)
    table_sel = ans.n_case_items + ans.n_ternary
    table_pct = round(100.0 * table_sel / denom_bool, 2)

    return CompressionMetrics(
        netlist_bool=nl.n_bool_char,
        answer_bool_char=ans.n_bool_char,
        answer_bool_bitwise=ans.n_bool_bitwise,
        r_pct=r_pct,
        r_bitwise_pct=r_bitwise_pct,
        netlist_all_ops=nl.n_all_ops,
        answer_all_ops=ans.n_all_ops,
        r_all_ops_pct=r_all_ops_pct,
        table_sel_count=table_sel,
        table_sel_pct_of_netlist=table_pct,
        line_count=ans.line_count,
        meets_lift_threshold=(r_pct > LIFT_THRESHOLD_PCT),
    )


def compare_candidate_rank(verilog: str) -> tuple[int, int, int]:
    """LOCA Section III-C candidate ranking key (smaller is better):
    fewest total operators, breaking ties by line count, then Boolean operators.
    """
    m = count_all_operators(verilog)
    return (m.n_all_ops, m.line_count, m.n_bool_char)
