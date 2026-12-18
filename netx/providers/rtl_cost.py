"""Source-RTL operator cost audit (ICCAD 2022 Appendix A/B) for NetX.

Applies the published Appendix A/B operator pricing without synthesis or
optimization using `pyslang` (optional `scoring` extra). Functions are charged
at each call and modules at each instance; unsupported syntax fails closed.
"""
from collections import Counter
import hashlib
from pathlib import Path
import re


_BINARY = {
    "Add": "+", "Subtract": "-", "Multiply": "*", "Divide": "/", "Mod": "%",
    "BinaryAnd": "&", "BinaryOr": "|", "BinaryXor": "^", "BinaryXnor": "~^",
    "Equality": "==", "Inequality": "!=", "CaseEquality": "===", "CaseInequality": "!==",
    "GreaterThanEqual": ">=", "GreaterThan": ">", "LessThanEqual": "<=", "LessThan": "<",
    "LogicalAnd": "&&", "LogicalOr": "||", "LogicalShiftLeft": "<<",
    "LogicalShiftRight": ">>", "ArithmeticShiftLeft": "<<<", "ArithmeticShiftRight": ">>>",
    "Power": "**",
}
_UNARY = {
    "Plus": "unary+", "Minus": "unary-", "BitwiseNot": "~", "LogicalNot": "!",
    "BitwiseAnd": "reduce&", "BitwiseOr": "reduce|", "BitwiseXor": "reduce^",
    "BitwiseNand": "reduce~&", "BitwiseNor": "reduce~|", "BitwiseXnor": "reduce~^",
}
_FREE_EXPRESSIONS = {
    "NamedValue", "HierarchicalValue", "IntegerLiteral",
    "UnbasedUnsizedIntegerLiteral", "EmptyArgument", "Conversion",
}
_FREE_STATEMENTS = {
    "List", "Block", "ExpressionStatement", "Empty", "Return", "VariableDeclaration",
}
_FREE_SYMBOLS = {
    "InstanceBody", "InstanceArray", "Net", "Variable", "FormalArgument",
    "ContinuousAssign", "ProceduralBlock", "StatementBlock", "Genvar",
    "GenerateBlock", "GenerateBlockArray",
}
_SEQ_FREE_EXPRESSIONS = _FREE_EXPRESSIONS | {
    "LValueReference", "MemberAccess", "SimpleAssignmentPattern",
    "StructuredAssignmentPattern", "ReplicatedAssignmentPattern",
    "StreamingConcatenation", "RealLiteral", "StringLiteral", "TypeReference",
    "ValueRange", "OpenRange",
}
_SEQ_FREE_STATEMENTS = _FREE_STATEMENTS | {"VariableDecl"}
_SEQ_FREE_SYMBOLS = _FREE_SYMBOLS | {
    "TypeAlias", "TransparentMember", "EnumType", "EnumValue",
    "PackedStructType", "StructType", "UnpackedStructType",
    "ForwardingTypedef", "Field", "Modport", "EmptyMember",
}
_SEQ_ALLOWED_SYSCALLS = {
    "$signed", "$unsigned", "$clog2", "$bits", "$size", "$left", "$right", "$low", "$high",
}


def _import_pyslang():
    import pyslang
    from pyslang import ast, syntax
    return pyslang, ast, syntax


def _is_clocked_timing(timing, ast) -> bool:
    if timing is None:
        return False
    if isinstance(timing, ast.SignalEventControl):
        return timing.edge in (ast.EdgeKind.PosEdge, ast.EdgeKind.NegEdge)
    if isinstance(timing, ast.EventListControl):
        return any(_is_clocked_timing(ev, ast) for ev in timing.events)
    return False


def _type_total_bits(tp) -> int:
    if tp is None:
        return 0
    bw = getattr(tp, "bitWidth", 0) or 0
    if bw > 0:
        return int(bw)
    if getattr(tp, "isUnpackedArray", False):
        fr = getattr(tp, "fixedRange", None)
        elem = getattr(tp, "arrayElementType", None)
        if fr is not None and elem is not None:
            try:
                cnt = abs(int(fr.left) - int(fr.right)) + 1
                return cnt * _type_total_bits(elem)
            except Exception:
                return 0
    return 0


def _is_const_expr(expr, ast, const_syms: dict[tuple[str, str], int] | None = None, scope: str = "") -> bool:
    if expr is None:
        return True
    if isinstance(expr, (ast.IntegerLiteral, ast.UnbasedUnsizedIntegerLiteral)):
        return True
    if isinstance(expr, ast.ConversionExpression):
        return _is_const_expr(expr.operand, ast, const_syms, scope)
    if isinstance(expr, ast.NamedValueExpression):
        sym = getattr(expr, "symbol", None)
        if sym is None:
            return False
        if sym.kind.name in {"Parameter", "EnumValue", "Genvar"}:
            return True
        if const_syms is not None and (scope, sym.name) in const_syms:
            return True
        return False
    if isinstance(expr, ast.ConcatenationExpression):
        return all(_is_const_expr(op, ast, const_syms, scope) for op in expr.operands)
    if isinstance(expr, ast.ReplicationExpression):
        return _is_const_expr(expr.concat, ast, const_syms, scope)
    if isinstance(expr, ast.UnaryExpression):
        return _is_const_expr(expr.operand, ast, const_syms, scope)
    if isinstance(expr, ast.BinaryExpression):
        return _is_const_expr(expr.left, ast, const_syms, scope) and _is_const_expr(
            expr.right, ast, const_syms, scope
        )
    if isinstance(expr, ast.ConditionalExpression):
        conds = getattr(expr, "conditions", None)
        cond_ok = True if conds is None else all(
            _is_const_expr(getattr(c, "expr", None), ast, const_syms, scope) for c in conds
        )
        return (
            cond_ok
            and _is_const_expr(expr.left, ast, const_syms, scope)
            and _is_const_expr(expr.right, ast, const_syms, scope)
        )
    if isinstance(expr, ast.ElementSelectExpression):
        return _is_const_expr(expr.value, ast, const_syms, scope) and _is_const_expr(
            expr.selector, ast, const_syms, scope
        )
    if isinstance(expr, ast.RangeSelectExpression):
        return (
            _is_const_expr(expr.value, ast, const_syms, scope)
            and _is_const_expr(expr.left, ast, const_syms, scope)
            and _is_const_expr(expr.right, ast, const_syms, scope)
        )
    if expr.kind.name in {"SimpleAssignmentPattern", "StructuredAssignmentPattern", "ReplicatedAssignmentPattern"}:
        elems = getattr(expr, "elements", None)
        if elems is not None:
            return all(_is_const_expr(e, ast, const_syms, scope) for e in elems)
        return True
    return False


def _is_const_clear_stmt(stmt, ast) -> bool:
    if stmt is None:
        return True
    if isinstance(stmt, ast.BlockStatement):
        return _is_const_clear_stmt(stmt.body, ast)
    if isinstance(stmt, ast.StatementList):
        return all(_is_const_clear_stmt(s, ast) for s in stmt.list)
    if isinstance(stmt, ast.ExpressionStatement):
        expr = stmt.expr
        return isinstance(expr, ast.AssignmentExpression) and _is_const_expr(expr.right, ast)
    return stmt.kind.name == "Empty"


def _collect_target_vars(expr, ast, out: list) -> None:
    if expr is None:
        return
    if isinstance(expr, ast.NamedValueExpression):
        sym = getattr(expr, "symbol", None)
        if sym is not None and sym.kind.name == "Variable":
            out.append(sym)
    elif isinstance(expr, ast.ConcatenationExpression):
        for op in expr.operands:
            _collect_target_vars(op, ast, out)
    elif isinstance(expr, (ast.ElementSelectExpression, ast.RangeSelectExpression)):
        _collect_target_vars(expr.value, ast, out)
    elif expr.kind.name == "MemberAccess":
        _collect_target_vars(getattr(expr, "value", None), ast, out)


class _Counter:
    def __init__(self, source_manager, ast, *, sequential: bool = False):
        self.sm = source_manager
        self.ast = ast
        self.sequential = sequential
        self.operations = []
        self.modules = []
        self.scope = ""
        self.calls = []
        self.context = None
        self._clocked_depth = 0
        self._in_lhs = 0
        self._loop_vars: set[tuple[str, str]] = set()
        self._proc_local_vars: set[tuple[str, str]] = set()
        self._state_vars: set[tuple[str, str]] = set()
        self._const_syms: dict[tuple[str, str], int] = {}
        self._arg_const_map: dict[str, tuple[tuple[str, str], int]] = {}
        self._const_luts: dict[tuple[str, str], int] = {}
        self._charged_const_luts: set[tuple[str, str]] = set()

    def _record_state_vars(self, lhs_expr):
        syms: list = []
        _collect_target_vars(lhs_expr, self.ast, syms)
        for sym in syms:
            key = (self.scope, sym.name)
            if key in self._loop_vars or key in self._proc_local_vars or key in self._state_vars:
                continue
            self._state_vars.add(key)
            self.add(sym, "state_var", 1)

    def _resolve_const_source(self, expr) -> tuple[tuple[str, str], int] | None:
        cur = expr
        while cur is not None:
            if isinstance(cur, self.ast.ConversionExpression):
                cur = cur.operand
            elif isinstance(cur, (self.ast.ElementSelectExpression, self.ast.RangeSelectExpression)):
                cur = cur.value
            else:
                break
        if isinstance(cur, self.ast.NamedValueExpression):
            sym = getattr(cur, "symbol", None)
            if sym is not None:
                if sym.name in self._arg_const_map:
                    return self._arg_const_map[sym.name]
                key = (self.scope, sym.name)
                bw = self._const_syms.get(key, 0)
                if bw == 0 and sym.kind.name == "Parameter":
                    bw = _type_total_bits(getattr(sym, "type", None))
                    if bw > 64:
                        self._const_syms[key] = bw
                if bw > 64:
                    return key, int(bw)
            return None
        if cur is not None and _is_const_expr(cur, self.ast, self._const_syms, self.scope):
            bw = _type_total_bits(getattr(cur, "type", None))
            if bw > 64:
                loc = cur.sourceRange.start
                return (
                    (self.scope, f"@lit_{self.sm.getLineNumber(loc)}_{self.sm.getColumnNumber(loc)}"),
                    int(bw),
                )
        return None

    def _charge_dynamic_const_lut(self, node, base_expr, dynamic_idx_exprs: list):
        """Charge `(bits + 15) // 16` once per dynamically indexed/shifted >64-bit constant LUT."""
        if not any(
            not _is_const_expr(e, self.ast, self._const_syms, self.scope)
            for e in dynamic_idx_exprs
            if e is not None
        ):
            return
        src = self._resolve_const_source(base_expr)
        if src is None:
            return
        key, bw = src
        self._const_luts[key] = int(bw)
        if key not in self._charged_const_luts:
            self._charged_const_luts.add(key)
            self.add(node, "const_lut", (int(bw) + 15) // 16)

    def add(self, node, operator, cost):
        ast = self.ast
        loc = node.location if isinstance(node, ast.Symbol) else node.sourceRange.start
        width = node.type.bitWidth if isinstance(node, ast.Expression) else None
        self.operations.append({
            "instance": self.scope, "calls": list(self.calls), "line": self.sm.getLineNumber(loc),
            "column": self.sm.getColumnNumber(loc), "operator": operator, "width": width,
            "signed": node.type.isSigned if isinstance(node, ast.Expression) else None,
            "cost": cost,
        })

    def _prescan_const_syms(self, body):
        ast = self.ast
        # Pass 1: Parameters and constant-initialized Nets/Variables
        def _p1(n):
            if isinstance(n, (ast.InstanceSymbol, ast.SubroutineSymbol)):
                return ast.VisitAction.Skip
            if isinstance(n, ast.Symbol):
                k = n.kind.name
                if k == "Parameter":
                    bw = _type_total_bits(getattr(n, "type", None))
                    if bw > 64:
                        self._const_syms[(self.scope, n.name)] = int(bw)
                    return ast.VisitAction.Skip
                if k in {"Net", "Variable"}:
                    init_expr = getattr(n, "initializer", None)
                    if init_expr is not None and _is_const_expr(init_expr, ast, self._const_syms, self.scope):
                        bw = _type_total_bits(getattr(n, "type", None))
                        if bw > 64:
                            self._const_syms[(self.scope, n.name)] = int(bw)
            return ast.VisitAction.Advance

        # Pass 2: Continuous assignments aliasing constant tables (order-independent)
        def _p2(n):
            if isinstance(n, (ast.InstanceSymbol, ast.SubroutineSymbol)):
                return ast.VisitAction.Skip
            if isinstance(n, ast.Symbol) and n.kind.name == "ContinuousAssign":
                asg = getattr(n, "assignment", None)
                if isinstance(asg, ast.AssignmentExpression) and isinstance(asg.left, ast.NamedValueExpression):
                    sym = getattr(asg.left, "symbol", None)
                    if sym is not None and _is_const_expr(asg.right, ast, self._const_syms, self.scope):
                        bw = _type_total_bits(getattr(sym, "type", None))
                        if bw > 64:
                            self._const_syms[(self.scope, sym.name)] = int(bw)
                return ast.VisitAction.Skip
            return ast.VisitAction.Advance

        body.visit(_p1)
        body.visit(_p2)

    def instance(self, node):
        ast = self.ast
        for connection in node.portConnections:
            if connection.expression is not None:
                connection.expression.visit(self.visit)
        previous = self.scope
        previous_context = self.context
        self.context = ast.EvalContext(node)
        self.scope = node.hierarchicalPath
        if self.sequential:
            self._prescan_const_syms(node.body)
        start = len(self.operations)
        node.body.visit(self.visit)
        self.modules.append({
            "instance": self.scope,
            "module": node.definition.name,
            "cost": sum(r["cost"] for r in self.operations[start:]),
        })
        self.scope = previous
        self.context = previous_context

    def visit(self, node):
        ast = self.ast
        kind = node.kind.name
        if isinstance(node, ast.InstanceSymbol):
            self.instance(node)
            return ast.VisitAction.Skip
        if isinstance(node, ast.SubroutineSymbol):
            return ast.VisitAction.Skip
        if isinstance(node, ast.PrimitiveInstanceSymbol):
            self.add(node, "primitive", 1)
        elif isinstance(node, ast.Symbol):
            if kind in {"Port", "Parameter", "TypeParameter", "TypeAlias", "EnumType", "PackedStructType", "StructType", "UnpackedStructType"} and (
                self.sequential or kind in {"Port", "Parameter", "TypeParameter"}
            ):
                if self.sequential and kind == "Parameter":
                    bw = _type_total_bits(getattr(node, "type", None))
                    if bw > 64:
                        self._const_syms[(self.scope, node.name)] = int(bw)
                return ast.VisitAction.Skip
            if self.sequential:
                if kind == "StatementBlock":
                    for m in node:
                        if getattr(getattr(m, "kind", None), "name", None) == "Variable" and getattr(m, "name", None):
                            self._proc_local_vars.add((self.scope, m.name))
                elif kind == "Variable" and self._clocked_depth > 0:
                    self._proc_local_vars.add((self.scope, node.name))
                elif kind in {"Net", "Variable"}:
                    init_expr = getattr(node, "initializer", None)
                    if init_expr is not None and _is_const_expr(init_expr, ast, self._const_syms, self.scope):
                        bw = _type_total_bits(getattr(node, "type", None))
                        if bw > 64:
                            self._const_syms[(self.scope, node.name)] = int(bw)
                elif kind == "ContinuousAssign":
                    asg = getattr(node, "assignment", None)
                    if isinstance(asg, ast.AssignmentExpression) and isinstance(asg.left, ast.NamedValueExpression):
                        sym = getattr(asg.left, "symbol", None)
                        if sym is not None and _is_const_expr(asg.right, ast, self._const_syms, self.scope):
                            bw = _type_total_bits(getattr(sym, "type", None))
                            if bw > 64:
                                self._const_syms[(self.scope, sym.name)] = int(bw)
            allowed_syms = _SEQ_FREE_SYMBOLS if self.sequential else _FREE_SYMBOLS
            if kind not in allowed_syms:
                raise ValueError(f"unsupported RTL symbol: {kind}")
        elif isinstance(node, ast.BinaryExpression):
            operator = _BINARY.get(node.op.name)
            if operator is None:
                raise ValueError(f"unsupported binary operator: {node.op}")
            if self.sequential and operator in {">>", ">>>"}:
                self._charge_dynamic_const_lut(node, node.left, [node.right])
            self.add(node, operator, node.type.bitWidth if operator in {"&", "|", "^", "~^"} else 1)
        elif isinstance(node, ast.UnaryExpression):
            operator = _UNARY.get(node.op.name)
            if operator is None:
                raise ValueError(f"unsupported unary operator: {node.op}")
            self.add(node, operator, node.type.bitWidth if operator == "~" else 1)
        elif isinstance(node, ast.ConcatenationExpression):
            if not (self.sequential and self._in_lhs > 0):
                self.add(node, "concat", len(node.operands))
        elif isinstance(node, ast.ReplicationExpression):
            count = int(node.count.eval(self.context).value)
            if not 0 <= count <= 65536:
                raise ValueError("replication count outside the bounded source audit")
            for _ in range(count):
                node.concat.visit(self.visit)
            return ast.VisitAction.Skip
        elif isinstance(node, ast.ElementSelectExpression):
            if self.sequential and self._in_lhs == 0:
                self._charge_dynamic_const_lut(node, node.value, [node.selector])
            self.add(node, "select", 1)
        elif isinstance(node, ast.RangeSelectExpression):
            if self.sequential and self._in_lhs == 0:
                self._charge_dynamic_const_lut(node, node.value, [node.left, node.right])
            self.add(node, "select", 1)
        elif isinstance(node, ast.ConditionalExpression):
            self.add(node, "?:", 1)
        elif isinstance(node, ast.AssignmentExpression):
            if not self.sequential:
                if node.op is not None:
                    raise ValueError("compound assignments require an explicit pricing rule")
            else:
                if self._clocked_depth > 0:
                    self._record_state_vars(node.left)
                self._in_lhs += 1
                try:
                    node.left.visit(self.visit)
                finally:
                    self._in_lhs -= 1
                prev_lhs = self._in_lhs
                self._in_lhs = 0
                try:
                    node.right.visit(self.visit)
                finally:
                    self._in_lhs = prev_lhs
                return ast.VisitAction.Skip
        elif isinstance(node, ast.CallExpression):
            for argument in node.arguments:
                argument.visit(self.visit)
            if node.isSystemCall:
                allowed_sys = _SEQ_ALLOWED_SYSCALLS if self.sequential else {"$signed", "$unsigned"}
                if node.subroutineName not in allowed_sys:
                    raise ValueError(f"unsupported system call: {node.subroutineName}")
            else:
                name = node.subroutine.hierarchicalPath
                if any(c["function"] == name for c in self.calls):
                    raise ValueError(f"recursive function: {name}")
                prev_clocked = self._clocked_depth
                prev_arg_map = self._arg_const_map
                if self.sequential:
                    self._clocked_depth = 0
                    new_arg_map: dict[str, tuple[tuple[str, str], int]] = {}
                    formals = getattr(node.subroutine, "arguments", None) or []
                    for farg, actual in zip(formals, node.arguments):
                        a_expr = actual.right if isinstance(actual, ast.AssignmentExpression) else actual
                        src = self._resolve_const_source(a_expr)
                        if src is not None and getattr(farg, "name", None):
                            new_arg_map[farg.name] = src
                    self._arg_const_map = new_arg_map
                self.calls.append({"function": name, "line": self.sm.getLineNumber(node.sourceRange.start)})
                try:
                    node.subroutine.body.visit(self.visit)
                finally:
                    self.calls.pop()
                    self._clocked_depth = prev_clocked
                    self._arg_const_map = prev_arg_map
            return ast.VisitAction.Skip
        elif self.sequential and kind == "Inside":
            rlist = getattr(node, "rangeList", None)
            self.add(node, "inside", max(1, len(rlist) if rlist is not None else 1))
        elif isinstance(node, ast.Expression):
            allowed_exprs = _SEQ_FREE_EXPRESSIONS if self.sequential else _FREE_EXPRESSIONS
            if kind not in allowed_exprs:
                raise ValueError(f"unsupported RTL expression: {kind}")
        elif isinstance(node, ast.ConditionalStatement):
            self.add(node, "if", 1)
        elif isinstance(node, ast.CaseStatement):
            self.add(node, "case_item", 2 * len(node.items))
        elif isinstance(node, ast.TimedStatement):
            clocked = self.sequential and _is_clocked_timing(getattr(node, "timing", None), ast)
            if clocked:
                self._clocked_depth += 1
            try:
                node.stmt.visit(self.visit)
            finally:
                if clocked:
                    self._clocked_depth -= 1
            return ast.VisitAction.Skip
        elif isinstance(node, ast.ForLoopStatement):
            for variable in node.loopVars:
                self._loop_vars.add((self.scope, variable.name))
                self.context.createLocal(variable, variable.initializer.eval(self.context))
            for expression in node.initializers:
                if isinstance(expression, ast.AssignmentExpression):
                    variable = expression.left.getSymbolReference()
                    if variable is not None:
                        self._loop_vars.add((self.scope, variable.name))
                    self.context.createLocal(variable, expression.right.eval(self.context))
                expression.eval(self.context)
            # Sequential reset/bulk constant-clear loop (`for (...) mem[i] <= 0;`): charge 1x, not N*x.
            if self.sequential and self._clocked_depth > 0 and _is_const_clear_stmt(node.body, ast):
                if node.stopExpr is None:
                    raise ValueError("unbounded loop in source cost")
                value = node.stopExpr.eval(self.context)
                if value.value is None:
                    raise ValueError("runtime-dependent loop in source cost")
                if int(value.value):
                    node.body.visit(self.visit)
                return ast.VisitAction.Skip
            for _ in range(65536):
                if node.stopExpr is None:
                    raise ValueError("unbounded loop in source cost")
                value = node.stopExpr.eval(self.context)
                if value.value is None:
                    raise ValueError("runtime-dependent loop in source cost")
                if not int(value.value):
                    return ast.VisitAction.Skip
                node.body.visit(self.visit)
                for step in node.steps:
                    step.eval(self.context)
            raise ValueError("loop exceeds bounded source cost audit")
        elif isinstance(node, ast.RepeatLoopStatement):
            value = node.count.eval(self.context)
            if value.value is None:
                raise ValueError("runtime-dependent loop in source cost")
            count = int(value.value)
            if not 0 <= count <= 65536:
                raise ValueError("loop exceeds bounded source cost audit")
            for _ in range(count):
                node.body.visit(self.visit)
            return ast.VisitAction.Skip
        elif isinstance(node, ast.Statement):
            if self.sequential and self._clocked_depth > 0 and kind == "VariableDecl":
                sym = getattr(node, "symbol", None)
                if sym is not None and getattr(sym, "name", None):
                    self._proc_local_vars.add((self.scope, sym.name))
            allowed_stmts = _SEQ_FREE_STATEMENTS if self.sequential else _FREE_STATEMENTS
            if kind not in allowed_stmts:
                raise ValueError(f"unsupported RTL statement: {kind}")
        else:
            raise ValueError(f"unsupported RTL node: {type(node).__name__}")


def _compile_text(text, *, top=None, language_version=None):
    pyslang, ast, syntax = _import_pyslang()
    options = ast.CompilationOptions()
    options.flags |= ast.CompilationFlags.AllowUseBeforeDeclare
    if top is not None:
        options.topModules = {top}
    bag_items = [options]
    if language_version is not None:
        options.languageVersion = language_version
        for opt_cls in (
            pyslang.parsing.LexerOptions,
            pyslang.parsing.ParserOptions,
            pyslang.parsing.PreprocessorOptions,
        ):
            opt = opt_cls()
            opt.languageVersion = language_version
            bag_items.append(opt)
    bag = pyslang.Bag(bag_items)
    compilation = ast.Compilation(bag)
    if language_version is not None:
        tree = syntax.SyntaxTree.fromText(text, pyslang.SourceManager(), "source", "", bag)
    else:
        tree = syntax.SyntaxTree.fromText(text)
    compilation.addSyntaxTree(tree)
    return compilation, tree


def source_cost(text, *, top=None, sequential: bool = False):
    """Price one reachable hierarchy, retaining source operations and typed widths.

    When `sequential=True`, applies the unified NetX Sequential RTL Cost (`C_ops + C_state`):
      - ICCAD'22 operator pricing (`C_ops`, strictly reducing to combinational when FFs=0)
      - `+1` per distinct sequential state variable (`state_var`), rewarding register/array clustering
      - Free LHS assignment-target concatenation (`{carry, sum} <= ...`)
      - 1x pricing for constant-RHS bulk reset/clear `for` loops inside clocked blocks
      - Support for synthesizable SV sequential constructs (`typedef enum`, `struct packed`, `+=`/`-=`)
      - Read-only diagnostics (`bit_glue_pct`, `state_vars`, `const_lut_bits`).
    """
    pyslang, ast, _ = _import_pyslang()
    normalized = re.sub(r"~~([A-Za-z_$][A-Za-z0-9_$]*(?:\[[^\[\]\n]+\])*)", r"~(~\1)", text)
    compilation, tree = _compile_text(normalized, top=top)
    diagnostics = compilation.getAllDiagnostics()
    if any(d.isError() for d in diagnostics) and hasattr(pyslang, "LanguageVersion"):
        v05_comp, v05_tree = _compile_text(
            normalized, top=top, language_version=pyslang.LanguageVersion.v1364_2005
        )
        v05_diags = v05_comp.getAllDiagnostics()
        if not any(d.isError() for d in v05_diags):
            compilation, tree, diagnostics = v05_comp, v05_tree, v05_diags
    roots = compilation.getRoot().topInstances
    if any(d.isError() for d in diagnostics):
        raise ValueError(
            pyslang.DiagnosticEngine.reportAll(
                tree.sourceManager, [d for d in diagnostics if d.isError()]
            )
        )
    if len(roots) != 1:
        raise ValueError(f"expected one RTL top; found {[r.name for r in roots]}")
    counter = _Counter(tree.sourceManager, ast, sequential=sequential)
    counter.instance(roots[0])
    totals = Counter()
    for operation in counter.operations:
        totals[operation["operator"]] += operation["cost"]
    total_cost = sum(totals.values())
    res = {
        "schema": "netx.seq-rtl-cost.v1" if sequential else "netx.source-rtl-cost.v1",
        "parser": f"pyslang {pyslang.__version__}",
        "top": roots[0].name,
        "cost": total_cost,
        "cost_by_operator": dict(sorted(totals.items())),
        "modules": counter.modules,
        "operations": counter.operations,
        "diagnostics": pyslang.DiagnosticEngine.reportAll(tree.sourceManager, diagnostics),
    }
    if sequential:
        state_vars = int(totals.get("state_var", 0))
        bit_glue = sum(int(totals.get(k, 0)) for k in ("&", "|", "^", "~^", "~", "concat", "select"))
        scalar_bit_ops = sum(
            int(op["cost"])
            for op in counter.operations
            if (op["operator"] in {"&", "|", "^", "~^", "~", "select"} and (op.get("width") or 0) == 1)
        )
        res["c_ops"] = total_cost - state_vars
        res["c_state"] = state_vars
        res["state_vars"] = state_vars
        res["bit_glue_pct"] = round(100.0 * bit_glue / max(1, total_cost), 1)
        res["scalar_bit_op_pct"] = round(100.0 * scalar_bit_ops / max(1, total_cost), 1)
        res["const_lut_bits"] = sum(counter._const_luts.values())
    return res


def sequential_source_cost(text, *, top=None):
    """Unified NetX Sequential RTL Cost (`SeqRTLCost = C_ops + C_state`)."""
    return source_cost(text, top=top, sequential=True)


def sequential_cost_reduction(candidate_cost: int, *, orig_gates: int, orig_ffs: int) -> dict:
    """Unified denominator reduction: `1 - SeqRTLCost / (N_comb_gates + N_ffs)`.

    Strictly reduces to combinational `1 - cost / N_gates` when `orig_ffs == 0`.
    """
    orig_cost = int(orig_gates) + int(orig_ffs)
    if orig_cost <= 0:
        raise ValueError("original cost (orig_gates + orig_ffs) must be positive")
    if type(candidate_cost) is not int or candidate_cost < 0:
        raise ValueError("candidate cost must be a nonnegative integer")
    red = 1.0 - candidate_cost / orig_cost
    return {
        "original_gate_count": int(orig_gates),
        "original_ff_count": int(orig_ffs),
        "original_total_cost": orig_cost,
        "candidate_cost": candidate_cost,
        "reduction_denominator": "input-comb-gates-plus-ffs",
        "reduction": red,
        "reduction_pct": round(red * 100.0, 2),
        "passes_reduction_threshold": 10 * candidate_cost <= 3 * orig_cost,
    }


def file_cost(path):
    path = Path(path).resolve()
    content = path.read_bytes()
    return {
        "path": str(path),
        "sha256": hashlib.sha256(content).hexdigest(),
        **source_cost(content.decode()),
    }


def gate_reduction(candidate_cost, original_audit):
    """ICCAD 2022 Section 4: divide by original primitive gate count."""
    ops = original_audit["cost_by_operator"]
    if len(original_audit["modules"]) != 1 or set(ops) - {"primitive", "select"}:
        raise ValueError("contest reduction requires a flat primitive-gate input netlist")
    gates = ops.get("primitive", 0)
    if type(gates) is not int or gates <= 0:
        raise ValueError("contest reduction requires a positive input primitive gate count")
    if type(candidate_cost) is not int or candidate_cost < 0:
        raise ValueError("candidate cost must be a nonnegative integer")
    return {
        "original_gate_count": gates,
        "reduction_denominator": "input-primitive-gate-count",
        "reduction": 1 - candidate_cost / gates,
        "passes_reduction_threshold": 10 * candidate_cost <= 3 * gates,
    }


def cost_hotspots(audit: dict, *, text: str | None = None, top_n: int = 10) -> list[dict]:
    """Aggregate exact Appendix A/B operator costs by source line from `source_cost()` output."""
    ops = audit.get("operations") or []
    total_cost = int(audit.get("cost") or 0)
    if not ops or total_cost <= 0 or top_n <= 0:
        return []
    line_cost: Counter[int] = Counter()
    line_ops: dict[int, Counter[str]] = {}
    for op in ops:
        ln = int(op.get("line") or 0)
        c = int(op.get("cost") or 0)
        if ln <= 0 or c <= 0:
            continue
        line_cost[ln] += c
        bucket = line_ops.setdefault(ln, Counter())
        bucket[str(op.get("operator") or "?")] += c
    src_lines = text.splitlines() if isinstance(text, str) else []
    hotspots: list[dict] = []
    for ln, c in line_cost.most_common(top_n):
        row = {
            "line": ln,
            "cost": c,
            "share_pct": round(100.0 * c / total_cost, 1),
            "cost_by_operator": dict(sorted(line_ops[ln].items(), key=lambda kv: (-kv[1], kv[0]))),
        }
        if 1 <= ln <= len(src_lines):
            row["code"] = src_lines[ln - 1].strip()[:140]
        hotspots.append(row)
    return hotspots


def _quality_warning(audit):
    """Build an explicit warning when a candidate is unscorable or exceeds the 30% cost cap."""
    if audit.get("status") == "unavailable":
        reason = audit.get("reason") or "AST cost audit failed"
        return (
            f"COST AUDIT UNAVAILABLE ({reason}): this RTL cannot be scored by the official AST "
            f"operator-cost grader (e.g., recursive module instantiation / unsupported syntax). "
            f"Rewrite into standard non-recursive synthesizable Verilog before exporting."
        )
    cand_cost = audit.get("candidate_cost")
    max_allowed = audit.get("max_allowed_cost")
    orig_gates = audit.get("original_gate_count")
    if (
        not isinstance(cand_cost, int)
        or not isinstance(max_allowed, int)
        or not isinstance(orig_gates, int)
        or orig_gates <= 0
    ):
        return None
    if audit.get("passes_reduction_threshold"):
        return None
    pct = round(100.0 * (1.0 - cand_cost / orig_gates), 2)
    excess = max(0, cand_cost - max_allowed)
    top_lines = audit.get("top_cost_lines") or []
    line_hint = ""
    if top_lines:
        locs = ", ".join(f"L{h['line']}({h['cost']})" for h in top_lines[:4])
        line_hint = f" Highest-cost lines: {locs}."
    return (
        f"QUALITY THRESHOLD FAILED: candidate_cost={cand_cost} ({pct}% reduction) exceeds "
        f"max_allowed_cost={max_allowed} (<=30% of {orig_gates} original gates; must cut at least "
        f"{excess} more operators). A proved gate-level or partial rewrite below 70% reduction FAILS "
        f"grading — lift the true high-level word/architectural semantics or iteratively simplify "
        f"from a proved baseline with check_rewrite.{line_hint}"
    )


def _measure_source_cost(original_path, verilog, *, top="top", top_n_hotspots=8):
    from netx.verify.cache import load_cached_source_cost, store_cached_source_cost

    audit = {
        "status": "unavailable",
        "metric": "independent published-formula source RTL audit, not official checker",
        "candidate_sha256": hashlib.sha256(verilog.encode()).hexdigest(),
        "candidate_cost": None,
        "original_cost": None,
        "reduction": None,
        "original_gate_count": None,
        "max_allowed_cost": None,
        "remaining_cost_to_cut": None,
        "reduction_denominator": "input-primitive-gate-count",
        "required_reduction": 0.7,
        "passes_reduction_threshold": None,
    }
    candidate = source_cost(verilog, top=top)
    audit.update(
        status="partial",
        parser=candidate["parser"],
        candidate_cost=candidate["cost"],
        candidate_cost_by_operator=candidate["cost_by_operator"],
        top_cost_lines=cost_hotspots(candidate, text=verilog, top_n=top_n_hotspots),
        modules=candidate.get("modules", []),
    )
    path = Path(original_path)
    if path.suffix.lower() not in (".v", ".sv"):
        raise ValueError("original input is not source RTL")
    original_bytes = path.read_bytes()
    orig_sha = hashlib.sha256(original_bytes).hexdigest()
    audit["original_source_sha256"] = orig_sha
    parser_ver = candidate.get("parser", "unknown")
    original = load_cached_source_cost(orig_sha, parser_ver)
    if original is None:
        original = source_cost(original_bytes.decode())
        store_cached_source_cost(orig_sha, parser_ver, original)
    audit.update(
        original_cost=original["cost"],
        original_top=original["top"],
        original_cost_by_operator=original["cost_by_operator"],
    )
    red = gate_reduction(candidate["cost"], original)
    orig_gates = red["original_gate_count"]
    max_allowed = (3 * orig_gates) // 10
    audit.update(
        status="measured",
        max_allowed_cost=max_allowed,
        remaining_cost_to_cut=max(0, candidate["cost"] - max_allowed),
        reduction_pct=round(red["reduction"] * 100.0, 2),
        **red,
    )
    top_lines = audit.get("top_cost_lines") or []
    cand_cost = candidate["cost"]
    op_counts = candidate.get("cost_by_operator") or {}
    if isinstance(cand_cost, int) and cand_cost >= 200:
        _ITERATIVE_LOOP_OPS = {
            "-", "*", "/", "%", "?:", "if", ">=", "<=", ">", "<", "==", "!=",
            "<<", ">>", "<<<", ">>>", "&", "|", "^", "~^", "~", "!",
        }
        top0 = top_lines[0] if top_lines else {}
        top0_ops = top0.get("cost_by_operator") or {}
        bw_cost = sum(int(op_counts.get(op, 0)) for op in ("&", "|", "^", "~^", "~"))
        ctrl_cost = sum(int(op_counts.get(op, 0)) for op in ("?:", "&&", "||", "!", "concat"))
        structured_ctrl = int(op_counts.get("if", 0)) + int(op_counts.get("case_item", 0))
        if cand_cost >= 500 and bw_cost * 100 >= cand_cost * 40:
            bw_pct = round(100.0 * bw_cost / cand_cost, 1)
            audit["optimization_hint"] = (
                f"Operator cost ({cand_cost}) is dominated by width-charged bitwise operators "
                f"({bw_cost} ops, {bw_pct}%). Replace wide bitwise masks/gates with 1-bit logical "
                "operators (`&&`/`||`/`!`), word-level comparisons/arithmetic, or shared `always @(*)` "
                "`if`/`case` control blocks before committing a rewrite."
            )
        elif (
            isinstance(top0.get("cost"), int)
            and top0["cost"] >= 100
            and float(top0.get("share_pct") or 0.0) >= 20.0
            and any(k in _ITERATIVE_LOOP_OPS for k in top0_ops)
        ):
            audit["optimization_hint"] = (
                f"Absolute operator cost ({cand_cost}) is dominated by an unrolled iterative loop or repeated "
                f"expression (L{top0['line']} expands to {top0['cost']} ops). Before spending a refinement attempt "
                "on constant-factor tweaks to an O(W) loop, check whether a closed-form or O(log W) / "
                "faster-converging word-level reformulation drops cost by 10x+, and certify algorithmic rewrites "
                "directly via check_rtl_rewrite(proof_script_path=...)."
            )
        else:
            # Check whether deterministic AST control-flow refactoring (`refactor_control=True`)
            # yields a meaningful operator-cost drop on flat combinational control RTL.
            ref_hint = None
            if ctrl_cost * 100 >= cand_cost * 40 and len(verilog) <= 2_000_000:
                from netx.verify.control_refactor import try_refactor_control_rtl

                ref_res = try_refactor_control_rtl(verilog, top=top)
                if ref_res is not None:
                    _, b_cost, a_cost = ref_res
                    saved = b_cost - a_cost
                    if saved >= 20 or (saved >= 5 and saved * 100 >= b_cost * 10):
                        pct = round(100.0 * saved / b_cost, 1)
                        ref_hint = (
                            f"Deterministic control-flow refactoring (de-linearizing concatenated muxes and "
                            f"merging shared-guard `?:`/`&&`/`||` into `always @*` `if`/`case` control blocks) reduces "
                            f"this RTL from {b_cost} to {a_cost} ops (-{pct}%) with identical semantics. "
                            "Call `check_rtl_rewrite(session_id, evidence_id, artifact_sha256, "
                            "refactor_control=True)` to apply and formally certify it in one step."
                        )
            if ref_hint is not None:
                audit["optimization_hint"] = ref_hint
            elif cand_cost >= 500 and ctrl_cost * 100 >= cand_cost * 60 and structured_ctrl == 0:
                ctrl_pct = round(100.0 * ctrl_cost / cand_cost, 1)
                audit["optimization_hint"] = (
                    f"Operator cost ({cand_cost}) is dominated by flat per-assignment ternary/logical/concat "
                    f"expressions ({ctrl_cost} ops, {ctrl_pct}%) with zero `if`/`case` blocks. Cluster outputs "
                    "sharing common control inputs into shared `always @(*)` `if`/`case` control trees so "
                    "multiple outputs reuse one guard instead of repeating `?:`/`&&`/`concat` per assignment."
                )
    return audit


def audit_source_cost(original_path, verilog, *, top="top"):
    """Fast standalone source-RTL operator cost audit (no Yosys/ABC/Session parse)."""
    from netx.contracts.strategy import validate_rtl_text

    validate_rtl_text(verilog)
    try:
        audit = _measure_source_cost(original_path, verilog, top=top, top_n_hotspots=10)
    except (ImportError, OSError, UnicodeError, ValueError, TypeError, RuntimeError) as exc:
        return {
            "status": "error",
            "reason": f"{type(exc).__name__}: {exc}"[:1000],
            "candidate_sha256": hashlib.sha256(verilog.encode()).hexdigest(),
            "scope": "source-cost-only; does not check functional equivalence or synthesis legality",
        }
    out = {
        "status": "observed",
        "proof_admission": False,
        "scope": "source-cost-only (pyslang operator-cost audit); does not check functional equivalence or synthesis legality",
        "rtl_cost_audit": audit,
        "candidate_cost": audit.get("candidate_cost"),
        "original_gate_count": audit.get("original_gate_count"),
        "max_allowed_cost": audit.get("max_allowed_cost"),
        "remaining_cost_to_cut": audit.get("remaining_cost_to_cut"),
        "reduction_pct": audit.get("reduction_pct"),
        "passes_reduction_threshold": audit.get("passes_reduction_threshold"),
        "top_cost_lines": audit.get("top_cost_lines", []),
    }
    warn = _quality_warning(audit)
    if warn is not None:
        out["quality_warning"] = warn
    if audit.get("optimization_hint"):
        out["optimization_hint"] = audit["optimization_hint"]
    return out


def audit_result_for_path(original_path, result):
    """Annotate a returned artifact against `original_path`; scoring failure never erases proof."""
    text = result.get("candidate_verilog")
    if not isinstance(text, str):
        return result
    audit = {
        "status": "unavailable",
        "metric": "independent published-formula source RTL audit, not official checker",
        "candidate_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "candidate_cost": None,
        "original_cost": None,
        "reduction": None,
        "original_gate_count": None,
        "max_allowed_cost": None,
        "remaining_cost_to_cut": None,
        "reduction_denominator": "input-primitive-gate-count",
        "required_reduction": 0.7,
        "passes_reduction_threshold": None,
    }
    result["rtl_cost_audit"] = audit
    proved = result.get("status") == "proved" and result.get("artifact_status") == "proved"
    result["quality_accepted"] = None if proved else False
    should_warn = proved or (result.get("sim_only") is True and result.get("status") == "candidate")
    try:
        measured = _measure_source_cost(original_path, text, top="top", top_n_hotspots=8)
        audit.update(measured)
        result["quality_accepted"] = proved and bool(audit.get("passes_reduction_threshold"))
    except (ImportError, OSError, UnicodeError, ValueError, TypeError, RuntimeError) as exc:
        audit["reason"] = f"{type(exc).__name__}: {exc}"[:1000]
        if proved:
            result["quality_accepted"] = False
    if should_warn and (audit.get("passes_reduction_threshold") is False or audit.get("status") == "unavailable"):
        warn = _quality_warning(audit)
        if warn is not None:
            result["quality_warning"] = warn
    return result


def audit_result(session, result):
    """Annotate a returned artifact; scoring failure never erases its proof."""
    return audit_result_for_path(session.path, result)
