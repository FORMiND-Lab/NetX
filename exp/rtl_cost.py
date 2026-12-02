"""Typed source-RTL cost audit for the converted real-design dataset.

Apply ICCAD 2022 Appendix A/B without synthesis or optimization. Functions are
charged at each call and modules at each instance. Unsupported syntax fails
closed; this is not a general SystemVerilog synthesis cost model.
"""

from collections import Counter
import hashlib
import re
from pathlib import Path

import pyslang
from pyslang import ast, syntax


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
# A static hierarchical reference is wiring, just like a local named value;
# selections and operations on that value are visited and priced separately.
_FREE_EXPRESSIONS = {"NamedValue", "HierarchicalValue", "IntegerLiteral", "UnbasedUnsizedIntegerLiteral",
                     "EmptyArgument", "Conversion"}
_FREE_STATEMENTS = {"List", "Block", "ExpressionStatement", "Empty", "Return",
                    "VariableDeclaration"}
_FREE_SYMBOLS = {"InstanceBody", "Net", "Variable", "FormalArgument", "ContinuousAssign",
                 "ProceduralBlock", "StatementBlock", "Genvar", "GenerateBlock", "GenerateBlockArray"}


class _Counter:
    def __init__(self, source_manager):
        self.sm = source_manager
        self.operations = []
        self.modules = []
        self.scope = ""
        self.calls = []
        self.context = None

    def add(self, node, operator, cost):
        loc = node.location if isinstance(node, ast.Symbol) else node.sourceRange.start
        width = node.type.bitWidth if isinstance(node, ast.Expression) else None
        self.operations.append({
            "instance": self.scope, "calls": list(self.calls), "line": self.sm.getLineNumber(loc),
            "column": self.sm.getColumnNumber(loc), "operator": operator, "width": width,
            "signed": node.type.isSigned if isinstance(node, ast.Expression) else None,
            "cost": cost,
        })

    def instance(self, node):
        # Connection expressions belong to the parent; the body is counted once
        # per elaborated instance, including repeated instances of one module.
        for connection in node.portConnections:
            if connection.expression is not None:
                connection.expression.visit(self.visit)
        previous = self.scope
        previous_context = self.context
        self.context = ast.EvalContext(node)
        self.scope = node.hierarchicalPath
        start = len(self.operations)
        node.body.visit(self.visit)
        self.modules.append({"instance": self.scope, "module": node.definition.name,
                             "cost": sum(r["cost"] for r in self.operations[start:])})
        self.scope = previous
        self.context = previous_context

    def visit(self, node):
        kind = node.kind.name
        if isinstance(node, ast.InstanceSymbol):
            self.instance(node)
            return ast.VisitAction.Skip
        if isinstance(node, ast.SubroutineSymbol):
            return ast.VisitAction.Skip
        if isinstance(node, ast.PrimitiveInstanceSymbol):
            self.add(node, "primitive", 1)
        elif isinstance(node, ast.Symbol):
            # Declarations and parameter elaboration do not implement operations.
            if kind in {"Port", "Parameter", "TypeParameter"}:
                return ast.VisitAction.Skip
            if kind not in _FREE_SYMBOLS:
                raise ValueError(f"unsupported RTL symbol: {kind}")
        elif isinstance(node, ast.BinaryExpression):
            operator = _BINARY.get(node.op.name)
            if operator is None:
                raise ValueError(f"unsupported binary operator: {node.op}")
            self.add(node, operator, node.type.bitWidth if operator in {"&", "|", "^", "~^"} else 1)
        elif isinstance(node, ast.UnaryExpression):
            operator = _UNARY.get(node.op.name)
            if operator is None:
                raise ValueError(f"unsupported unary operator: {node.op}")
            self.add(node, operator, node.type.bitWidth if operator == "~" else 1)
        elif isinstance(node, ast.ConcatenationExpression):
            self.add(node, "concat", len(node.operands))
        elif isinstance(node, ast.ReplicationExpression):
            count = int(node.count.eval(self.context).value)
            if not 0 <= count <= 65536:
                raise ValueError('replication count outside the bounded source audit')
            # Price the equivalent expanded concatenation under the same
            # occurrence-counting convention as ordinary source expressions.
            for _ in range(count):
                node.concat.visit(self.visit)
            return ast.VisitAction.Skip
        elif isinstance(node, (ast.ElementSelectExpression, ast.RangeSelectExpression)):
            self.add(node, "select", 1)
        elif isinstance(node, ast.ConditionalExpression):
            self.add(node, "?:", 1)
        elif isinstance(node, ast.AssignmentExpression):
            if node.op is not None:
                raise ValueError("compound assignments require an explicit pricing rule")
        elif isinstance(node, ast.CallExpression):
            for argument in node.arguments:
                argument.visit(self.visit)
            if node.isSystemCall:
                if node.subroutineName not in {"$signed", "$unsigned"}:
                    raise ValueError(f"unsupported system call: {node.subroutineName}")
            else:
                name = node.subroutine.hierarchicalPath
                if any(c["function"] == name for c in self.calls):
                    raise ValueError(f"recursive function: {name}")
                self.calls.append({"function": name, "line": self.sm.getLineNumber(node.sourceRange.start)})
                node.subroutine.body.visit(self.visit)
                self.calls.pop()
            return ast.VisitAction.Skip
        elif isinstance(node, ast.Expression):
            if kind not in _FREE_EXPRESSIONS:
                raise ValueError(f"unsupported RTL expression: {kind}")
        elif isinstance(node, ast.ConditionalStatement):
            self.add(node, "if", 1)
        elif isinstance(node, ast.CaseStatement):
            self.add(node, "case_item", 2 * len(node.items))
        elif isinstance(node, ast.TimedStatement):
            # SEC extension: clock events and storage cost zero; source datapath
            # and reset/enable branches are still charged. No gate-area claim.
            node.stmt.visit(self.visit)
            return ast.VisitAction.Skip
        elif isinstance(node, ast.ForLoopStatement):
            # Constant loop control is elaboration, like a generate loop.
            # Runtime-dependent/unbounded loops are not assigned a fake cost.
            for variable in node.loopVars:
                self.context.createLocal(variable, variable.initializer.eval(self.context))
            for expression in node.initializers:
                if isinstance(expression, ast.AssignmentExpression):
                    variable = expression.left.getSymbolReference()
                    self.context.createLocal(variable, expression.right.eval(self.context))
                expression.eval(self.context)
            for _ in range(65536):
                if node.stopExpr is None:
                    raise ValueError('unbounded loop in source cost')
                value = node.stopExpr.eval(self.context)
                if value.value is None:
                    raise ValueError('runtime-dependent loop in source cost')
                if not int(value.value):
                    return ast.VisitAction.Skip
                node.body.visit(self.visit)
                for step in node.steps:
                    step.eval(self.context)
            raise ValueError('loop exceeds bounded source cost audit')
        elif isinstance(node, ast.RepeatLoopStatement):
            value = node.count.eval(self.context)
            if value.value is None:
                raise ValueError('runtime-dependent loop in source cost')
            count = int(value.value)
            if not 0 <= count <= 65536:
                raise ValueError('loop exceeds bounded source cost audit')
            for _ in range(count):
                node.body.visit(self.visit)
            return ast.VisitAction.Skip
        elif isinstance(node, ast.Statement):
            if kind not in _FREE_STATEMENTS:
                raise ValueError(f"unsupported RTL statement: {kind}")
        else:
            raise ValueError(f"unsupported RTL node: {type(node).__name__}")


def _compile_text(text, *, top=None, language_version=None):
    options = ast.CompilationOptions()
    # Match the accepted Yosys dialect: forward net declarations retain their
    # declared widths and are charged without rewriting or optimizing the RTL.
    options.flags |= ast.CompilationFlags.AllowUseBeforeDeclare
    if top is not None:
        options.topModules = {top}
    bag_items = [options]
    if language_version is not None:
        options.languageVersion = language_version
        for opt_cls in (pyslang.parsing.LexerOptions, pyslang.parsing.ParserOptions,
                        pyslang.parsing.PreprocessorOptions):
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


def source_cost(text, *, top=None):
    """Price one reachable hierarchy, retaining source operations and typed widths."""
    # Yosys accepts adjacent bitwise negations without parentheses. Slang's
    # stricter grammar needs grouping; retain both operators for source cost.
    normalized = re.sub(r"~~([A-Za-z_$][A-Za-z0-9_$]*(?:\[[^\[\]\n]+\])*)", r"~(~\1)", text)
    compilation, tree = _compile_text(normalized, top=top)
    diagnostics = compilation.getAllDiagnostics()
    if any(d.isError() for d in diagnostics) and hasattr(pyslang, "LanguageVersion"):
        # Verilog-2005 sources may use SystemVerilog-only keywords (e.g. `priority`)
        # as ordinary port/signal identifiers. Retry cleanly in strict IEEE 1364-2005.
        v05_comp, v05_tree = _compile_text(
            normalized, top=top, language_version=pyslang.LanguageVersion.v1364_2005
        )
        v05_diags = v05_comp.getAllDiagnostics()
        if not any(d.isError() for d in v05_diags):
            compilation, tree, diagnostics = v05_comp, v05_tree, v05_diags
    roots = compilation.getRoot().topInstances
    if any(d.isError() for d in diagnostics):
        raise ValueError(pyslang.DiagnosticEngine.reportAll(tree.sourceManager, [d for d in diagnostics if d.isError()]))
    if len(roots) != 1:
        raise ValueError(f"expected one RTL top; found {[r.name for r in roots]}")
    counter = _Counter(tree.sourceManager)
    counter.instance(roots[0])
    totals = Counter()
    for operation in counter.operations:
        totals[operation["operator"]] += operation["cost"]
    return {"schema": "netx.source-rtl-cost.v1", "parser": f"pyslang {pyslang.__version__}",
            "top": roots[0].name, "cost": sum(totals.values()),
            "cost_by_operator": dict(sorted(totals.items())), "modules": counter.modules,
            "operations": counter.operations,
            "diagnostics": pyslang.DiagnosticEngine.reportAll(tree.sourceManager, diagnostics)}


def file_cost(path):
    path = Path(path).resolve()
    content = path.read_bytes()
    return {"path": str(path), "sha256": hashlib.sha256(content).hexdigest(),
            **source_cost(content.decode())}


def gate_reduction(candidate_cost, original_audit):
    """ICCAD2022 Section 4: divide by input gate count, not source-RTL cost.

    Count original primitive instances before optimization. Bit/part selections
    on gate pins are wiring and do not add input gates. The Appendix A/B cost
    still applies to all operations in the *candidate*. Nonstructural sources
    have no supported contest denominator; never substitute synthesized gates
    or their source-operation cost.
    """
    ops=original_audit['cost_by_operator']
    if len(original_audit['modules'])!=1 or set(ops)-{'primitive','select'}:
        raise ValueError('contest reduction requires a flat primitive-gate input netlist')
    gates=ops.get('primitive',0)
    if type(gates) is not int or gates<=0:
        raise ValueError('contest reduction requires a positive input primitive gate count')
    if type(candidate_cost) is not int or candidate_cost<0:
        raise ValueError('candidate cost must be a nonnegative integer')
    return {'original_gate_count':gates,'reduction_denominator':'input-primitive-gate-count',
            'reduction':1-candidate_cost/gates,
            'passes_reduction_threshold':10*candidate_cost<=3*gates}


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
