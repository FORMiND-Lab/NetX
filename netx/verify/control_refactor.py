"""General AST-based combinational RTL control-flow refactoring.

Transforms flat combinational Verilog assignments into structured, latch-free,
2-state `always @*` `if`/`else` control blocks while strictly preserving the
module header, port interface, bit widths, signedness, and combinational
semantics:

1. Concatenated assignment & concatenated mux-tree de-linearization:
   `assign {a, b, ...} = cond ? {t...} : {f...};` -> `always @* if (cond) ...`
   (eliminates per-bit `concat` overhead).
2. Recursive hoisting of nested shared-guard ternaries (`g ? t : f` where `g`
   guards >= 2 sites) so top-level and nested conditionals sharing `g` merge
   into one `if (g)` block.
3. Shared-guard grouping over 1-bit `&&` / `||` chains (peeling high-fanout
   guards into shared `if (g)` blocks) scheduled in completion-ratio
   topological DAG order to minimize guard splitting.
4. Recursive branch-level shared-guard nesting inside each `always @*` branch
   (preserving sequential dependencies and avoiding Yosys `$procmux` `1'x`
   artifacts by keeping intra-block read-later temporaries flat and default-
   initializing all block registers).
5. Repeated primary-input negation hoisting (`!pi` used >= 2 times -> single
   shared `wire _nx_inv_<pi> = !<pi>;`).

This module is strictly an untrusted candidate generator: callers MUST verify
functional equivalence independently through NetX's trusted checker.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import re

from netx.providers.rtl_cost import _import_pyslang, source_cost

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
_SIMPLE_GUARD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*(?:\[\d+\])?$")
_ATOM_RE = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_$]*(?:\[\d+(?::\d+)?\])?|\d+'[bodhBODH][0-9a-fA-F_]+|\d+)$"
)
_NEG_PAT = re.compile(
    r"(?<![A-Za-z0-9_$\)])!([A-Za-z_][A-Za-z0-9_$]*)(?![A-Za-z0-9_$\[\(])"
)
_WORD_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_$]*\b")

_BIN_OP_TOK = {
    "LogicalAnd": "&&",
    "LogicalOr": "||",
    "BinaryAnd": "&",
    "BinaryOr": "|",
    "BinaryXor": "^",
    "BinaryXnor": "~^",
    "Equality": "==",
    "Inequality": "!=",
    "Add": "+",
    "Subtract": "-",
    "Multiply": "*",
    "LessThan": "<",
    "LessThanEqual": "<=",
    "GreaterThan": ">",
    "GreaterThanEqual": ">=",
    "LogicalShiftLeft": "<<",
    "LogicalShiftRight": ">>",
}
_UNARY_OP_TOK = {
    "LogicalNot": "!",
    "BitwiseNot": "~",
    "BitwiseAnd": "&",
    "BitwiseOr": "|",
    "BitwiseXor": "^",
}


def _strip_parens(s: str) -> str:
    s = s.strip()
    while s.startswith("(") and s.endswith(")"):
        depth = 0
        ok = True
        for i, ch in enumerate(s):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i != len(s) - 1:
                    ok = False
                    break
        if ok and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    return s


def _wrap_atom(s: str) -> str:
    s = _strip_parens(s)
    if _ATOM_RE.match(s) or re.fullmatch(r"![A-Za-z_][A-Za-z0-9_$]*(?:\[\d+\])?", s):
        return s
    return f"({s})"


def _split_top_level_op(expr_s: str, op: str) -> list[str] | None:
    s = _strip_parens(expr_s)
    parts = []
    depth = 0
    start = 0
    i = 0
    n = len(s)
    olen = len(op)
    while i < n:
        ch = s[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif depth == 0 and s[i:i + olen] == op:
            parts.append(_strip_parens(s[start:i]))
            start = i + olen
            i += olen
            continue
        i += 1
    if not parts:
        return None
    parts.append(_strip_parens(s[start:]))
    return parts


def _split_top_level_ternary(expr_s: str) -> tuple[str, str, str] | None:
    s = _strip_parens(expr_s)
    depth = 0
    q_pos = -1
    q_depth = 0
    for i, ch in enumerate(s):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif depth == 0:
            if ch == "?":
                if q_pos == -1:
                    q_pos = i
                q_depth += 1
            elif ch == ":":
                if q_pos != -1:
                    q_depth -= 1
                    if q_depth == 0:
                        return (
                            _strip_parens(s[:q_pos]),
                            _strip_parens(s[q_pos + 1:i]),
                            _strip_parens(s[i + 1:]),
                        )
    return None


def _norm_guard_str(s: str) -> tuple[str, bool]:
    s = _strip_parens(s)
    if s.startswith("!") and _SIMPLE_GUARD_RE.match(_strip_parens(s[1:])):
        return _strip_parens(s[1:]), True
    return s, False


def _definitely_1bit(p: str, one_bit_syms: set[str]) -> bool:
    ps = _strip_parens(p)
    if ps in ("1'b0", "1'b1"):
        return True
    if ps.startswith("!"):
        return True
    if _IDENT_RE.match(ps):
        return ps in one_bit_syms
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*\[\d+\]", ps):
        return True
    if _split_top_level_op(ps, "&&") or _split_top_level_op(ps, "||"):
        return True
    if any(tok in ps for tok in ("==", "!=", "<=", ">=")):
        return True
    return False


def _can_guard_expr(
    expr_s: str, one_bit_syms: set[str], is_1bit_lhs: bool
) -> list[tuple[str, str, str]]:
    s = _strip_parens(expr_s)
    tern = _split_top_level_ternary(s)
    if tern is not None:
        c, t, f = tern
        g, neg = _norm_guard_str(c)
        if _SIMPLE_GUARD_RE.match(g):
            return [(g, f, t) if neg else (g, t, f)]
    if is_1bit_lhs:
        for op, is_and in (("&&", True), ("||", False)):
            parts = _split_top_level_op(s, op)
            if parts and len(parts) >= 2 and all(_definitely_1bit(p, one_bit_syms) for p in parts):
                out = []
                seen_g = set()
                op_join = " && " if is_and else " || "
                for idx, p in enumerate(parts):
                    g, neg = _norm_guard_str(p)
                    if not _SIMPLE_GUARD_RE.match(g) or g in seen_g:
                        continue
                    seen_g.add(g)
                    others = [_wrap_atom(x) for j, x in enumerate(parts) if j != idx]
                    o_str = others[0] if len(others) == 1 else "(" + op_join.join(others) + ")"
                    if is_and:
                        t_s, f_s = ("1'b0", o_str) if neg else (o_str, "1'b0")
                    else:
                        t_s, f_s = (o_str, "1'b1") if neg else ("1'b1", o_str)
                    out.append((g, t_s, f_s))
                return out
    return []


def _emit_grouped_branch(
    assigns: list[tuple[str, str, int]],
    indent: str,
    one_bit_syms: set[str],
    out_lines: list[str],
    *,
    max_depth: int = 4,
) -> None:
    """Recursively nest shared-guard `if`/`else` inside a branch's flat assignment list."""
    if max_depth <= 0 or len(assigns) < 2:
        for lhs, rhs, _ in assigns:
            out_lines.append(f"{indent}{lhs} = {rhs};")
        return

    # Keep variables read later in the same branch flat (avoids Yosys $procmux 1'x intermediates).
    all_rhs_ids = [set(_WORD_RE.findall(rhs)) for _, rhs, _ in assigns]
    read_later = set()
    for i, (lhs, _, _) in enumerate(assigns):
        if any(lhs in all_rhs_ids[j] for j in range(i + 1, len(assigns))):
            read_later.add(lhs)

    # Partition into maximal dependency-free chunks so reordering within a chunk is exact.
    written_in_chunk: set[str] = set()
    chunks: list[list[tuple[str, str, int]]] = []
    cur: list[tuple[str, str, int]] = []
    for item, rhs_ids in zip(assigns, all_rhs_ids):
        lhs = item[0]
        if (rhs_ids & written_in_chunk) or (lhs in written_in_chunk):
            if cur:
                chunks.append(cur)
            cur = [item]
            written_in_chunk = {lhs}
        else:
            cur.append(item)
            written_in_chunk.add(lhs)
    if cur:
        chunks.append(cur)

    for chunk in chunks:
        remaining = list(chunk)
        while len(remaining) >= 2:
            guard_hits: dict[str, list[tuple[int, str, str, str, int]]] = defaultdict(list)
            for idx, (lhs, rhs, w) in enumerate(remaining):
                if lhs in read_later:
                    continue
                for g, t_s, f_s in _can_guard_expr(rhs, one_bit_syms, w == 1):
                    guard_hits[g].append((idx, lhs, t_s, f_s, w))
            best_g = None
            best_list = None
            for g, lst in guard_hits.items():
                if len(lst) >= 2 and (best_list is None or len(lst) > len(best_list)):
                    best_g = g
                    best_list = lst
            if best_g is None or best_list is None:
                break
            picked = {x[0] for x in best_list}
            then_asg = [(lhs, t_s, w) for _, lhs, t_s, _, w in best_list]
            else_asg = [(lhs, f_s, w) for _, lhs, _, f_s, w in best_list]
            out_lines.append(f"{indent}if ({best_g}) begin")
            _emit_grouped_branch(
                then_asg, indent + "  ", one_bit_syms, out_lines, max_depth=max_depth - 1
            )
            out_lines.append(f"{indent}end else begin")
            _emit_grouped_branch(
                else_asg, indent + "  ", one_bit_syms, out_lines, max_depth=max_depth - 1
            )
            out_lines.append(f"{indent}end")
            remaining = [x for i, x in enumerate(remaining) if i not in picked]
        for lhs, rhs, _ in remaining:
            out_lines.append(f"{indent}{lhs} = {rhs};")


def refactor_control_rtl(
    verilog: str,
    *,
    top: str = "top",
    nested_branch_depth: int = 4,
    hoist_input_negations: bool = True,
) -> str:
    """Refactor flat combinational Verilog into structured shared-guard `always @* if/else` blocks.

    Returns the original `verilog` unchanged if the module uses constructs outside
    the strict combinational assignment subset (e.g. existing procedural blocks,
    functions, localparams, unpacked arrays, generate blocks, or submodules).
    """
    pyslang, slang_ast, slang_syntax = _import_pyslang()

    sm = pyslang.SourceManager()
    tree = slang_syntax.SyntaxTree.fromText(verilog, sm, "source")
    if tree.diagnostics:
        return verilog

    # Require exactly one module declaration in the source file.
    if tree.root.kind.name == "ModuleDeclaration":
        pass
    elif tree.root.kind.name == "CompilationUnit":
        mod_decls = [m for m in tree.root.members if m.kind.name == "ModuleDeclaration"]
        if len(mod_decls) != 1 or len(mod_decls) != len(tree.root.members):
            return verilog
    else:
        return verilog

    opts = slang_ast.CompilationOptions()
    opts.flags |= slang_ast.CompilationFlags.AllowUseBeforeDeclare
    opts.topModules = {top}
    comp = slang_ast.Compilation(pyslang.Bag([opts]))
    comp.addSyntaxTree(tree)
    root = comp.getRoot()
    top_inst = next((inst for inst in root.topInstances if inst.name == top), None)
    if top_inst is None:
        return verilog
    body = top_inst.body

    def expr_text(node) -> str:
        sr = node.sourceRange
        return re.sub(r"\s+", " ", verilog[sr.start.offset:sr.end.offset]).strip()

    def unwrap_conv(expr):
        while isinstance(expr, slang_ast.ConversionExpression):
            expr = expr.operand
        return expr

    def flatten_concat_bits(expr):
        expr = unwrap_conv(expr)
        if isinstance(expr, slang_ast.ConcatenationExpression):
            out = []
            for op in expr.operands:
                out.extend(flatten_concat_bits(op))
            return out
        return [(expr.type.bitWidth, expr_text(expr))]

    def flatten_concat_nodes(expr):
        expr = unwrap_conv(expr)
        if isinstance(expr, slang_ast.ConcatenationExpression):
            out = []
            for op in expr.operands:
                out.extend(flatten_concat_nodes(op))
            return out
        return [expr]

    def split_expr_to_widths(expr, target_widths: list[int]):
        expr = unwrap_conv(expr)
        if isinstance(expr, slang_ast.ConcatenationExpression):
            parts = flatten_concat_bits(expr)
            if [w for w, _ in parts] == target_widths:
                return [txt for _, txt in parts]
            res = []
            pi = 0
            for tw in target_widths:
                acc = []
                acc_w = 0
                while pi < len(parts) and acc_w < tw:
                    acc.append(parts[pi])
                    acc_w += parts[pi][0]
                    pi += 1
                if acc_w != tw:
                    return None
                res.append(
                    acc[0][1] if len(acc) == 1 else "{" + ", ".join(t for _, t in acc) + "}"
                )
            return res if pi == len(parts) else None
        if isinstance(expr, slang_ast.IntegerLiteral):
            val = int(expr.value)
            total_w = sum(target_widths)
            res = []
            pos = total_w
            for tw in target_widths:
                pos -= tw
                chunk = (val >> pos) & ((1 << tw) - 1)
                res.append(f"{tw}'h{chunk:x}" if tw > 1 else f"1'b{chunk}")
            return res
        return None

    def collect_read_symbols(expr) -> set[str]:
        names: set[str] = set()
        def visit(n):
            if isinstance(n, slang_ast.NamedValueExpression):
                names.add(n.symbol.name)
        expr.visit(visit)
        return names

    def collect_lhs_symbols(lhs) -> list[str]:
        names: list[str] = []
        def visit(n):
            if isinstance(n, slang_ast.NamedValueExpression):
                names.append(n.symbol.name)
        lhs.visit(visit)
        return names

    def is_not_1bit(expr):
        expr = unwrap_conv(expr)
        if isinstance(expr, slang_ast.UnaryExpression) and expr.op.name in ("LogicalNot", "BitwiseNot"):
            if expr.operand.type.bitWidth == 1:
                return unwrap_conv(expr.operand)
        return None

    def norm_guard(cond_expr) -> tuple[str, bool]:
        inner = is_not_1bit(cond_expr)
        if inner is not None:
            return _strip_parens(expr_text(inner)), True
        return _strip_parens(expr_text(cond_expr)), False

    def flatten_logical_chain(expr, op_name: str):
        expr = unwrap_conv(expr)
        if isinstance(expr, slang_ast.BinaryExpression) and expr.op.name == op_name:
            return flatten_logical_chain(expr.left, op_name) + flatten_logical_chain(expr.right, op_name)
        return [expr]

    def count_ternary_guards(expr, counts: Counter) -> None:
        def visit(n):
            if isinstance(n, slang_ast.ConditionalExpression) and len(n.conditions) == 1:
                g, _ = norm_guard(n.conditions[0].expr)
                counts[g] += 1
        expr.visit(visit)

    # Strict whitelist scan of module body.
    port_names: set[str] = set()
    output_ports: set[str] = set()
    input_ports: set[str] = set()
    port_list = []
    net_decls: dict[str, tuple[int, bool]] = {}
    assigns = []

    for mem in body:
        k = mem.kind.name
        if k == "EmptyMember":
            continue
        if k == "Port":
            t = mem.type
            if t.isUnpackedArray or not t.isIntegral:
                return verilog
            port_names.add(mem.name)
            port_list.append((mem.name, mem.direction.name, t.bitWidth, t.isSigned))
            if mem.direction.name == "Out":
                output_ports.add(mem.name)
            elif mem.direction.name == "In":
                input_ports.add(mem.name)
            else:
                return verilog
        elif k == "Net":
            t = mem.type
            if t.isUnpackedArray or not t.isIntegral:
                return verilog
            net_decls[mem.name] = (t.bitWidth, t.isSigned)
            if mem.initializer is not None:
                assigns.append({
                    "lhs_targets": [(mem.name, t.bitWidth)],
                    "lhs_names": {mem.name},
                    "rhs": mem.initializer,
                    "reads": collect_read_symbols(mem.initializer),
                    "all_plain_names": True,
                    "raw_lhs": mem.name,
                    "raw_rhs": expr_text(mem.initializer),
                })
        elif k == "ContinuousAssign":
            ae = mem.assignment
            lhs, rhs = ae.left, ae.right
            lhs_parts = flatten_concat_bits(lhs)
            lhs_syms = collect_lhs_symbols(lhs)
            all_plain = all(_IDENT_RE.match(t) for _, t in lhs_parts)
            assigns.append({
                "lhs_targets": [(t, w) for w, t in lhs_parts],
                "lhs_names": set(lhs_syms),
                "rhs": rhs,
                "reads": collect_read_symbols(rhs),
                "all_plain_names": all_plain,
                "raw_lhs": expr_text(lhs),
                "raw_rhs": expr_text(rhs),
            })
        else:
            # Bail safely on procedural blocks, parameters, functions, variables, instances, generates, etc.
            return verilog

    if not assigns or ");" not in verilog:
        return verilog

    lhs_counts = Counter()
    for a in assigns:
        for s in a["lhs_names"]:
            lhs_counts[s] += 1

    # Global guard frequency counts across ternaries and top-level 1-bit && / || chains.
    global_ite_guards: Counter = Counter()
    for a in assigns:
        count_ternary_guards(a["rhs"], global_ite_guards)

    global_gate_guards: Counter = Counter()
    for a in assigns:
        if len(a["lhs_targets"]) == 1 and a["lhs_targets"][0][1] == 1:
            rhs = unwrap_conv(a["rhs"])
            if isinstance(rhs, slang_ast.BinaryExpression) and rhs.op.name in ("LogicalAnd", "LogicalOr"):
                for term in flatten_logical_chain(rhs, rhs.op.name):
                    g, _ = norm_guard(term)
                    if _SIMPLE_GUARD_RE.match(g):
                        global_gate_guards[g] += 1

    # Helper for bottom-up hoisting of nested shared-guard ternaries.
    all_existing = set(port_names) | set(net_decls)
    temp_counter = [0]
    extracted_items: list[dict] = []
    extra_wire_decls: dict[str, tuple[int, bool]] = {}

    def fresh_temp(prefix: str) -> str:
        while True:
            temp_counter[0] += 1
            cand = f"{prefix}{temp_counter[0]}"
            if cand not in all_existing:
                all_existing.add(cand)
                return cand

    def rewrite_nested_expr(expr, *, allow_top_extract: bool) -> tuple[str, set[str]]:
        expr = unwrap_conv(expr)
        sub_guards: Counter = Counter()
        count_ternary_guards(expr, sub_guards)
        if not any(global_ite_guards[g] + global_gate_guards[g] >= 2 for g in sub_guards):
            txt = expr_text(expr)
            if not _ATOM_RE.match(txt):
                txt = f"({txt})"
            return txt, collect_read_symbols(expr)

        if isinstance(expr, slang_ast.ConditionalExpression) and len(expr.conditions) == 1:
            cond_node = expr.conditions[0].expr
            g_txt, flipped = norm_guard(cond_node)
            c_reads = collect_read_symbols(cond_node)
            l_str, l_reads = rewrite_nested_expr(expr.left, allow_top_extract=True)
            r_str, r_reads = rewrite_nested_expr(expr.right, allow_top_extract=True)
            if (
                allow_top_extract
                and (global_ite_guards[g_txt] + global_gate_guards[g_txt]) >= 2
                and _SIMPLE_GUARD_RE.match(g_txt)
            ):
                tname = fresh_temp("_nx_m")
                w = expr.type.bitWidth
                sgn = expr.type.isSigned
                extra_wire_decls[tname] = (w, sgn)
                t_branch = r_str if flipped else l_str
                f_branch = l_str if flipped else r_str
                extracted_items.append({
                    "kind": "ite",
                    "lhs_targets": [(tname, w)],
                    "lhs_names": {tname},
                    "guard": g_txt,
                    "then_tree": ("leaf", [t_branch]),
                    "else_tree": ("leaf", [f_branch]),
                    "reads": c_reads | l_reads | r_reads,
                    "guards": (g_txt,),
                    "raw_lhs": tname,
                    "raw_rhs": f"({g_txt} ? {t_branch} : {f_branch})",
                })
                return tname, {tname}
            c_str, _ = rewrite_nested_expr(cond_node, allow_top_extract=True)
            return f"({c_str} ? {l_str} : {r_str})", (c_reads | l_reads | r_reads)

        if isinstance(expr, slang_ast.BinaryExpression):
            tok = _BIN_OP_TOK.get(expr.op.name)
            if tok is not None:
                ls, lr = rewrite_nested_expr(expr.left, allow_top_extract=True)
                rs, rr = rewrite_nested_expr(expr.right, allow_top_extract=True)
                return f"(({ls}) {tok} ({rs}))", (lr | rr)
        if isinstance(expr, slang_ast.UnaryExpression):
            tok = _UNARY_OP_TOK.get(expr.op.name)
            if tok is not None:
                os_, or_ = rewrite_nested_expr(expr.operand, allow_top_extract=True)
                return f"({tok}({os_}))", or_
        if isinstance(expr, slang_ast.ConcatenationExpression):
            parts_s, parts_r = [], set()
            for op in expr.operands:
                ps, pr = rewrite_nested_expr(op, allow_top_extract=True)
                parts_s.append(ps)
                parts_r |= pr
            return "{" + ", ".join(parts_s) + "}", parts_r
        txt = expr_text(expr)
        if not _ATOM_RE.match(txt):
            txt = f"({txt})"
        return txt, collect_read_symbols(expr)

    def can_decompose_mux_tree(expr, target_widths: list[int], depth: int = 0) -> bool:
        """Pure side-effect-free check so speculative failures never leak temp wires."""
        expr = unwrap_conv(expr)
        if (
            isinstance(expr, slang_ast.ConditionalExpression)
            and len(expr.conditions) == 1
            and (len(target_widths) > 1 or depth == 0)
        ):
            return (
                can_decompose_mux_tree(expr.left, target_widths, depth + 1)
                and can_decompose_mux_tree(expr.right, target_widths, depth + 1)
            )
        if len(target_widths) == 1:
            return True
        return split_expr_to_widths(expr, target_widths) is not None

    def decompose_mux_tree(expr, target_widths: list[int], depth: int = 0):
        expr = unwrap_conv(expr)
        if (
            isinstance(expr, slang_ast.ConditionalExpression)
            and len(expr.conditions) == 1
            and (len(target_widths) > 1 or depth == 0)
        ):
            cond_node = expr.conditions[0].expr
            g_txt, flipped = norm_guard(cond_node)
            left_t = decompose_mux_tree(expr.left, target_widths, depth + 1)
            right_t = decompose_mux_tree(expr.right, target_widths, depth + 1)
            return ("ite", g_txt, right_t, left_t) if flipped else ("ite", g_txt, left_t, right_t)
        if len(target_widths) == 1:
            es, _ = rewrite_nested_expr(expr, allow_top_extract=True)
            return ("leaf", [es])
        split = split_expr_to_widths(expr, target_widths)
        assert split is not None
        if isinstance(expr, slang_ast.ConcatenationExpression):
            nodes = flatten_concat_nodes(expr)
            if len(nodes) == len(target_widths) and [n.type.bitWidth for n in nodes] == target_widths:
                return ("leaf", [rewrite_nested_expr(n, allow_top_extract=True)[0] for n in nodes])
        return ("leaf", split)

    def tree_idents(mt) -> set[str]:
        if mt[0] == "leaf":
            out: set[str] = set()
            for s in mt[1]:
                out.update(_WORD_RE.findall(s))
            return out
        return set(_WORD_RE.findall(mt[1])) | tree_idents(mt[2]) | tree_idents(mt[3])

    # Classify assignments into schedulable items.
    items: list[dict] = []

    def add_item(d: dict) -> None:
        d["id"] = len(items)
        items.append(d)

    for a in assigns:
        single_driver = all(lhs_counts[s] == 1 for s in a["lhs_names"])
        lhs_targets = a["lhs_targets"]
        widths = [w for _, w in lhs_targets]
        rhs = unwrap_conv(a["rhs"])
        before_ext = len(extracted_items)

        if a["all_plain_names"] and single_driver:
            # 1. Plain concat assignment split
            if len(lhs_targets) > 1 and not isinstance(rhs, slang_ast.ConditionalExpression):
                split = split_expr_to_widths(rhs, widths)
                if split is not None:
                    if isinstance(rhs, slang_ast.ConcatenationExpression):
                        fn = flatten_concat_nodes(rhs)
                        if len(fn) == len(lhs_targets) and [n.type.bitWidth for n in fn] == widths:
                            for (tname, tw), node in zip(lhs_targets, fn):
                                rs, rr = rewrite_nested_expr(node, allow_top_extract=False)
                                for ext in extracted_items[before_ext:]:
                                    add_item(ext)
                                before_ext = len(extracted_items)
                                add_item({
                                    "kind": "plain",
                                    "lhs_targets": [(tname, tw)],
                                    "lhs_names": {tname},
                                    "raw_lhs": tname,
                                    "raw_rhs": rs,
                                    "reads": rr,
                                    "guards": (),
                                })
                            continue
                    for (tname, tw), rexpr in zip(lhs_targets, split):
                        add_item({
                            "kind": "plain",
                            "lhs_targets": [(tname, tw)],
                            "lhs_names": {tname},
                            "raw_lhs": tname,
                            "raw_rhs": rexpr,
                            "reads": set(_WORD_RE.findall(rexpr)),
                            "guards": (),
                        })
                    continue

            # 2. Top-level conditional (scalar or concat-mux)
            if (
                isinstance(rhs, slang_ast.ConditionalExpression)
                and len(rhs.conditions) == 1
                and can_decompose_mux_tree(rhs, widths)
            ):
                mtree = decompose_mux_tree(rhs, widths)
                if mtree[0] == "ite":
                    _, g_txt, t_sub, f_sub = mtree
                    for ext in extracted_items[before_ext:]:
                        add_item(ext)
                    exact_reads = set(_WORD_RE.findall(g_txt)) | tree_idents(t_sub) | tree_idents(f_sub)
                    add_item({
                        "kind": "ite",
                        "lhs_targets": lhs_targets,
                        "lhs_names": a["lhs_names"],
                        "guard": g_txt,
                        "then_tree": t_sub,
                        "else_tree": f_sub,
                        "reads": exact_reads,
                        "guards": (g_txt,),
                        "raw_lhs": a["raw_lhs"],
                        "raw_rhs": a["raw_rhs"],
                    })
                    continue

            # 3. Top-level 1-bit LogicalAnd / LogicalOr chain
            if (
                len(lhs_targets) == 1
                and widths[0] == 1
                and isinstance(rhs, slang_ast.BinaryExpression)
                and rhs.op.name in ("LogicalAnd", "LogicalOr")
            ):
                op_name = rhs.op.name
                is_and = op_name == "LogicalAnd"
                terms = flatten_logical_chain(rhs, op_name)
                if all(t.type.bitWidth == 1 for t in terms):
                    rew_terms = []
                    for term in terms:
                        ts, _ = rewrite_nested_expr(term, allow_top_extract=True)
                        rew_terms.append((term, _wrap_atom(ts)))
                    for ext in extracted_items[before_ext:]:
                        add_item(ext)
                    cands = {}
                    op_str = " && " if is_and else " || "
                    for idx_t, (term_node, _term_str) in enumerate(rew_terms):
                        g_txt, g_neg = norm_guard(term_node)
                        if not _SIMPLE_GUARD_RE.match(g_txt):
                            continue
                        if global_ite_guards[g_txt] + global_gate_guards[g_txt] < 2:
                            continue
                        others = [s for j, (_, s) in enumerate(rew_terms) if j != idx_t]
                        o_str = others[0] if len(others) == 1 else "(" + op_str.join(others) + ")"
                        if is_and:
                            t_s, f_s = ("1'b0", o_str) if g_neg else (o_str, "1'b0")
                        else:
                            t_s, f_s = (o_str, "1'b1") if g_neg else ("1'b1", o_str)
                        if g_txt not in cands:
                            cands[g_txt] = (("leaf", [t_s]), ("leaf", [f_s]))
                    rew_full = op_str.join(s for _, s in rew_terms)
                    exact_reads = set(_WORD_RE.findall(rew_full))
                    if cands:
                        add_item({
                            "kind": "gated",
                            "lhs_targets": lhs_targets,
                            "lhs_names": a["lhs_names"],
                            "cands": cands,
                            "reads": exact_reads,
                            "guards": tuple(cands.keys()),
                            "raw_lhs": a["raw_lhs"],
                            "raw_rhs": rew_full,
                        })
                        continue
                    add_item({
                        "kind": "plain",
                        "lhs_targets": lhs_targets,
                        "lhs_names": a["lhs_names"],
                        "reads": exact_reads,
                        "guards": (),
                        "raw_lhs": a["raw_lhs"],
                        "raw_rhs": rew_full,
                    })
                    continue

        # Fallback: rewrite any nested shared ternaries inside plain scalar/word assignment
        if a["all_plain_names"] and single_driver and len(lhs_targets) == 1:
            rs, _ = rewrite_nested_expr(rhs, allow_top_extract=False)
            for ext in extracted_items[before_ext:]:
                add_item(ext)
            add_item({
                "kind": "plain",
                "lhs_targets": lhs_targets,
                "lhs_names": a["lhs_names"],
                "reads": set(_WORD_RE.findall(rs)),
                "guards": (),
                "raw_lhs": a["raw_lhs"],
                "raw_rhs": rs,
            })
        else:
            add_item({
                "kind": "plain",
                "lhs_targets": lhs_targets,
                "lhs_names": a["lhs_names"],
                "reads": a["reads"],
                "guards": (),
                "raw_lhs": a["raw_lhs"],
                "raw_rhs": a["raw_rhs"],
            })

    # Topological DAG scheduling with completion-ratio shared-guard batching.
    def_of: dict[str, int] = {}
    for it in items:
        for s in it["lhs_names"]:
            def_of[s] = it["id"]

    deps: dict[int, set[int]] = {}
    consumers: dict[int, list[int]] = defaultdict(list)
    for it in items:
        ds = {def_of[r] for r in it["reads"] if r in def_of and def_of[r] != it["id"]}
        deps[it["id"]] = ds
        for d in ds:
            consumers[d].append(it["id"])

    rem_guard: Counter = Counter()
    for it in items:
        for g in it["guards"]:
            rem_guard[g] += 1

    in_deg = {it["id"]: len(deps[it["id"]]) for it in items}
    ready = {it["id"] for it in items if in_deg[it["id"]] == 0}
    guard_buckets: dict[str, set[int]] = defaultdict(set)
    for iid in ready:
        for g in items[iid]["guards"]:
            guard_buckets[g].add(iid)

    def mark_done(iid: int) -> None:
        ready.discard(iid)
        for g in items[iid]["guards"]:
            s = guard_buckets.get(g)
            if s is not None:
                s.discard(iid)
                if not s:
                    del guard_buckets[g]
        for c in consumers[iid]:
            in_deg[c] -= 1
            if in_deg[c] == 0:
                ready.add(c)
                for g in items[c]["guards"]:
                    guard_buckets[g].add(c)

    plan = []
    while ready:
        plains = [iid for iid in ready if items[iid]["kind"] == "plain"]
        if plains:
            for iid in sorted(plains):
                plan.append(("plain", items[iid]))
                mark_done(iid)
            continue

        # 1. Prefer complete guards (zero guard splitting).
        best_g = None
        best_score = (-1, -1.0, -1)
        for g, mems in guard_buckets.items():
            n_mems = len(mems)
            has_multi = any(len(items[i]["lhs_targets"]) > 1 for i in mems)
            if n_mems < 2 and not has_multi:
                continue
            if n_mems == rem_guard[g]:
                score = (2, float(n_mems), 1 if has_multi else 0)
                if score > best_score:
                    best_score = score
                    best_g = g

        # 2. Flush ready singletons that can never share a guard (unblocks downstream).
        if best_g is None:
            singletons = [
                i for i in ready
                if len(items[i]["lhs_targets"]) == 1
                and all(rem_guard[g] == 1 for g in items[i]["guards"])
            ]
            if singletons:
                for iid in sorted(singletons):
                    it = items[iid]
                    plan.append(("plain", it))
                    for gg in it["guards"]:
                        rem_guard[gg] -= 1
                    mark_done(iid)
                continue

        # 3. Pick incomplete guard with unblocking consumers, highest completion ratio.
        if best_g is None:
            for g, mems in guard_buckets.items():
                n_mems = len(mems)
                has_multi = any(len(items[i]["lhs_targets"]) > 1 for i in mems)
                if n_mems < 2 and not has_multi:
                    continue
                if not any(consumers[i] for i in mems):
                    continue
                ratio = n_mems / max(1, rem_guard[g])
                score = (1, ratio, n_mems)
                if score > best_score:
                    best_score = score
                    best_g = g

        if best_g is not None:
            group = []
            while best_g in guard_buckets and guard_buckets[best_g]:
                for iid in sorted(guard_buckets[best_g]):
                    it = items[iid]
                    tt, ff = (
                        (it["then_tree"], it["else_tree"])
                        if it["kind"] == "ite"
                        else it["cands"][best_g]
                    )
                    group.append((it, tt, ff))
                    for gg in it["guards"]:
                        rem_guard[gg] -= 1
                    mark_done(iid)
            plan.append(("if", best_g, group))
        else:
            unblockers = [i for i in ready if consumers[i]] or list(ready)
            iid = min(
                unblockers,
                key=lambda i: (max((rem_guard[g] for g in items[i]["guards"]), default=0), i),
            )
            it = items[iid]
            plan.append(("plain", it))
            for gg in it["guards"]:
                rem_guard[gg] -= 1
            mark_done(iid)

    scheduled_count = sum(1 if s[0] == "plain" else len(s[2]) for s in plan)
    if scheduled_count != len(items):
        return verilog

    # Determine reg vs wire declarations and 1-bit symbol table.
    reg_internal: set[str] = set()
    reg_port_bridge: dict[str, tuple[str, int, bool]] = {}
    used_temps: set[str] = set()
    for step in plan:
        if step[0] == "plain":
            for tname, _ in step[1]["lhs_targets"]:
                if tname in extra_wire_decls:
                    used_temps.add(tname)
        else:
            for it, _, _ in step[2]:
                for tname, tw in it["lhs_targets"]:
                    if tname in extra_wire_decls:
                        used_temps.add(tname)
                    if tname in output_ports:
                        _w, sgn = net_decls.get(tname, (tw, False))
                        rname = f"_nx_r_{tname}"
                        while rname in all_existing:
                            rname += "_"
                        if tname not in reg_port_bridge:
                            all_existing.add(rname)
                            reg_port_bridge[tname] = (rname, tw, sgn)
                    else:
                        reg_internal.add(tname)

    def lhs_reg_name(tname: str) -> str:
        return reg_port_bridge[tname][0] if tname in reg_port_bridge else tname

    one_bit_syms: set[str] = set()
    for pname, _dir, pw, _sgn in port_list:
        if pw == 1:
            one_bit_syms.add(pname)
    for name, (w, _) in net_decls.items():
        if w == 1:
            one_bit_syms.add(name)
    for name in used_temps:
        if extra_wire_decls[name][0] == 1:
            one_bit_syms.add(name)
    for rname, w, _ in reg_port_bridge.values():
        if w == 1:
            one_bit_syms.add(rname)

    # Emit body statements first (with direct branch-level nested guard grouping!),
    # then count & hoist repeated `!input_port` negations cleanly in one pass.
    body_lines: list[str] = []

    def emit_branch_group(branch_items: list[tuple[dict, tuple]], indent: str) -> None:
        # Flush consecutive flat leaf assignments through `_emit_grouped_branch`,
        # and emit any deeper multi-lane `ite` subtrees directly in order!
        flat_buf: list[tuple[str, str, int]] = []

        def flush_flat() -> None:
            if not flat_buf:
                return
            _emit_grouped_branch(
                flat_buf, indent, one_bit_syms, body_lines, max_depth=nested_branch_depth
            )
            flat_buf.clear()

        def emit_sub(lhs_targets, mt, ind: str) -> None:
            if mt[0] == "leaf":
                for (tname, tw), expr_s in zip(lhs_targets, mt[1]):
                    body_lines.append(f"{ind}{lhs_reg_name(tname)} = {expr_s};")
            else:
                _, cg, tt, ff = mt
                body_lines.append(f"{ind}if ({cg}) begin")
                emit_sub(lhs_targets, tt, ind + "  ")
                body_lines.append(f"{ind}end else begin")
                emit_sub(lhs_targets, ff, ind + "  ")
                body_lines.append(f"{ind}end")

        for it, mt in branch_items:
            if mt[0] == "leaf":
                for (tname, tw), expr_s in zip(it["lhs_targets"], mt[1]):
                    flat_buf.append((lhs_reg_name(tname), expr_s, tw))
            else:
                flush_flat()
                emit_sub(it["lhs_targets"], mt, indent)
        flush_flat()

    for step in plan:
        if step[0] == "plain":
            it = step[1]
            body_lines.append(f"  assign {it['raw_lhs']} = {it['raw_rhs']};")
        else:
            _, g_txt, group = step
            body_lines.append("  always @* begin")
            for it, _, _ in group:
                for tname, tw in it["lhs_targets"]:
                    z = "1'b0" if tw == 1 else f"{tw}'d0"
                    body_lines.append(f"    {lhs_reg_name(tname)} = {z};")
            body_lines.append(f"    if ({g_txt}) begin")
            emit_branch_group([(it, tt) for it, tt, _ in group], "      ")
            body_lines.append("    end else begin")
            emit_branch_group([(it, ff) for it, _, ff in group], "      ")
            body_lines.append("    end")
            body_lines.append("  end")

    for pname, (rname, _, _) in sorted(reg_port_bridge.items()):
        body_lines.append(f"  assign {pname} = {rname};")

    # Hoist repeated `!input_port` negations (>= 2 occurrences) once at the top.
    hoist_decls: list[str] = []
    if hoist_input_negations:
        neg_counts: Counter = Counter()
        for line in body_lines:
            for m in _NEG_PAT.finditer(line):
                sym = m.group(1)
                if sym in input_ports and sym in one_bit_syms:
                    neg_counts[sym] += 1
        hoist_map: dict[str, str] = {}
        for sym, cnt in sorted(neg_counts.items()):
            if cnt >= 2:
                hname = f"_nx_inv_{sym}"
                while hname in all_existing:
                    hname += "_"
                all_existing.add(hname)
                hoist_map[sym] = hname
        if hoist_map:
            hoist_decls = [f"  wire {h} = !{s};" for s, h in sorted(hoist_map.items())]
            body_lines = [
                _NEG_PAT.sub(lambda m: hoist_map.get(m.group(1), m.group(0)), l)
                for l in body_lines
            ]

    # Assemble complete module preserving exact original module header.
    hdr_end = verilog.index(");") + 2
    header_txt = verilog[:hdr_end]
    ansi = bool(re.search(r"\binput\b|\boutput\b", header_txt))

    out_lines = [header_txt]
    if not ansi:
        for pname, pdir, pw, psgn in port_list:
            sg = "signed " if psgn else ""
            span = f"[{pw - 1}:0] " if pw > 1 else ""
            d = "input" if pdir == "In" else "output"
            out_lines.append(f"  {d} {sg}{span}{pname};")

    for name, (w, sgn) in net_decls.items():
        if name in port_names:
            continue
        sg = "signed " if sgn else ""
        span = f"[{w - 1}:0] " if w > 1 else ""
        kw = "reg" if name in reg_internal else "wire"
        out_lines.append(f"  {kw} {sg}{span}{name};")

    for name in sorted(used_temps):
        w, sgn = extra_wire_decls[name]
        sg = "signed " if sgn else ""
        span = f"[{w - 1}:0] " if w > 1 else ""
        kw = "reg" if name in reg_internal else "wire"
        out_lines.append(f"  {kw} {sg}{span}{name};")

    for _pname, (rname, w, sgn) in sorted(reg_port_bridge.items()):
        sg = "signed " if sgn else ""
        span = f"[{w - 1}:0] " if w > 1 else ""
        out_lines.append(f"  reg {sg}{span}{rname};")

    out_lines.extend(hoist_decls)
    out_lines.extend(body_lines)
    out_lines.append("endmodule\n")
    return "\n".join(out_lines)


def try_refactor_control_rtl(verilog: str, *, top: str = "top") -> tuple[str, int, int] | None:
    """Safely attempt control-flow refactoring and verify strict source-cost reduction.

    Returns `(refactored_verilog, before_cost, after_cost)` iff refactoring succeeded,
    re-parsed cleanly in pyslang, and strictly reduced operator cost (`after < before`).
    """
    try:
        before = source_cost(verilog, top=top)["cost"]
        refactored = refactor_control_rtl(verilog, top=top)
        if refactored == verilog:
            return None
        after = source_cost(refactored, top=top)["cost"]
        if isinstance(before, int) and isinstance(after, int) and after < before:
            return refactored, before, after
    except (ImportError, ValueError, TypeError, RuntimeError, KeyError, IndexError, RecursionError):
        return None
    return None
