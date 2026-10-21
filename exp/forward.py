"""Forward block replacement: recover a step view block by block from its
inputs toward its outputs, and check that the replacements are robust.

A replacement proves that some nets equal a word-level expression for every
value of the current words that bound their logic (input words, register
groups and earlier replacements); NetX's `replace` makes it, and fold.json
beside the netlist records them in order. Small-budget symbolic tools make
the first replacements, then an LLM with NetX MCP continues. The host never
trusts the record: it re-proves every entry in order in a fresh session (R1)
and proves the composed design (netlist gates minus the drivers of replaced
nets, plus one assign per replacement) equal to the netlist at every output
(R2). Only `equiv` counts.
"""

from contextlib import contextmanager
import hashlib
import json
import multiprocessing
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from netx.api.exprparse import parse_expr
from netx.api.session import OpError, Session
from netx.circuit.netlist import Netlist, Word
from netx.expr import ast
from netx.verify import sca
from netx.verify.cec import YOSYS, check_expr, miter_texts, netlist_to_verilog

from benchmarks.dataset.builder import DatasetError
from benchmarks.dataset.recovery import recovery_input

from .recovery import MODEL, episode, isolation_preflight
from .sessions import publish, sessions

PROTOCOL = "forward-replace-v3"
# Fixture: a selection feeding a shared adder that two outputs read, plus an
# output that is constant only because of how its inputs are related.
# Submodules are synthesized separately so the words keep their nets.
FIXTURE_RTL = """module mux8(input [7:0] a, c, input s, output [7:0] y); assign y = s ? a : c; endmodule
module add8(input [7:0] p, q, output [7:0] y); assign y = p + q; endmodule
module original(input [7:0] a, b, c, input s, output [7:0] o1, output o2, output [7:0] o3);
  wire [7:0] x, sum;
  mux8 u_x(.a(a), .c(c), .s(s), .y(x));
  add8 u_sum(.p(x), .q(b), .y(sum));
  assign o1 = s ? sum : 8'd0;
  assign o2 = sum < c;
  assign o3 = (x ^ a) & {8{s}};
endmodule
"""
FIXTURE_PORTS = [("a", "input", 8), ("b", "input", 8), ("c", "input", 8), ("s", "input", 1),
                 ("o1", "output", 8), ("o2", "output", 1), ("o3", "output", 8)]
# Decision-ladder controls: Arisca proves this multiply-add from its 48 input
# bits; no method decides the plain array multiplier (as Yosys synth maps it)
# within seconds.
MAC_RTL = "module original(input [13:0] a, b, input [19:0] c, output [27:0] y); assign y = a * b + c; endmodule\n"
MAC_PORTS = [("a", "input", 14), ("b", "input", 14), ("c", "input", 20), ("y", "output", 28)]
MUL_RTL = "module original(input [15:0] a, b, output [31:0] y); assign y = a * b; endmodule\n"
MUL_PORTS = [("a", "input", 16), ("b", "input", 16), ("y", "output", 32)]
CELLS = """module AND2(input A, B, output Y); assign Y = A & B; endmodule
module OR2(input A, B, output Y); assign Y = A | B; endmodule
module XOR2(input A, B, output Y); assign Y = A ^ B; endmodule
module INV(input A, output Y); assign Y = ~A; endmodule
module MUX2(input A, B, S, output Y); assign Y = S ? B : A; endmodule
"""
# Yosys's internal gates and the CELLS that model them (same pins).
CELL_NAMES = {"$_AND_": "AND2", "$_OR_": "OR2", "$_XOR_": "XOR2", "$_NOT_": "INV", "$_MUX_": "MUX2"}
# Operators that make a replacement word-level when they read a whole
# multi-bit word: arithmetic, comparison, shift and selection.
OPERATORS = (ast.Add, ast.Sub, ast.Neg, ast.Mul, ast.Pow, ast.Shl, ast.Shr, ast.Cmp, ast.Eq, ast.Ne, ast.Ite)
FORWARD_PROMPT = """Recover the word-level structure of the supplied anonymous gate-level circuit,
block by block from its inputs toward its outputs. Read contract.json; the
design input is netlist.v with cells.v. Use the NetX MCP server (tools of
server `netx`). load("netlist.v") builds the arbitrary-state step view: each
flip-flop becomes a 1-bit input word named after its Q net and a `<q>.next`
output word; ports keep their names and the clock is not an input. It also
resumes fold.json, which holds the replacements that deterministic tools
found, if any (named t<k>).

The current words are the input words, register groups and replacements.
`frontier` lists unreplaced nets whose logic, stopped at the current words, is
small, grouped into candidate words (bits LSB first) with the current words
that bound them. `locate(expr, width)` finds, by simulation over the current
words, the nets that carry each bit of a word expression, or its complement
(`inverted`); `direct` and `complement` list one net per bit when every bit
matches. `group(name, words)` makes one register word from 1-bit state or
port words, LSB first; a single word just names that bit.
`replace(name, bits, expr)` proves that the nets equal `expr` for every value
of their bounding words and then makes `name` a current word; `expr` may use
only those bounding words. It enumerates every value when the bounding words
have at most 2^24, uses symbolic algebra (Arisca, AMulet2) when `expr` is a
polynomial (+, -, *) of whole words, possibly XORed with a constant, and ABC
otherwise. When `expr` holds only because of how earlier replacements relate
the bounding words, replace checks the block again through their logic and
accepts it with `context` naming them, so a counterexample is one that occurs
in the design. Only `equiv` replaces; `undecided` found neither a proof nor a
counterexample.
Every replacement is a cut for all later blocks: replacing a small control
bit early can split a word-level block that reads it, and `retract(names)`
undoes replacements (with the later ones that use them). `define`, `cone`,
`simulate`, `focus(targets, cuts)` with the bounding words as cuts, and the
fitters (fit_linear, interpolate, fit_comparator, search_predicate, search,
probe_affine) help find expressions; `check` on an output may use current
words. Expressions are Verilog-like.

Replace word-level operations (selections, arithmetic, comparisons, shifts,
decoders, next-state logic) with names that say what each word means; prefer
whole words to single bits, and group registers before replacing logic that
reads them. Nets may hold the complement of a meaningful value; replace them
with the complemented expression or use the other polarity. Keep going until
every output is expressed by replacements or no further block can be
recovered. No reference RTL, source lookup, other cases,
or external network is available. Generic tools include shell, Python,
Yosys/ABC and Icarus; Python dependencies are available with
/python-runtime/bin/python3.12. The result is fold.json, which replace,
group and retract maintain; the host reads it after the run, proves every
entry again with replace and gives no feedback. A result whose entries replace
did not prove is not accepted, so do not edit fold.json yourself; leave a block
that replace cannot decide unreplaced and describe it in explanation.txt.
Write explanation.txt naming the main words.
"""


def source_revision():
    root = Path(__file__).resolve().parents[1]
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "status", "--porcelain", "--", "exp", "netx"], cwd=root,
                                capture_output=True, text=True).stdout.strip())
    return {"revision": revision, "working_tree_dirty": dirty}


def write_fixture(directory, rtl_text=FIXTURE_RTL, ports=FIXTURE_PORTS):
    """Synthesize a fixture into a cell-library recovery input."""
    directory.mkdir(parents=True)
    rtl, raw = directory / "rtl.v", directory / "synthesized.v"
    rtl.write_text(rtl_text)
    subprocess.run([YOSYS, "-q", "-p", f"read_verilog {rtl}; synth -top original; abc -g AND,OR,XOR,MUX; "
                    f"flatten; opt_clean; write_verilog -noattr -noexpr {raw}"], check=True, capture_output=True)
    text = raw.read_text()
    raw.unlink()
    for gate, cell in CELL_NAMES.items():
        text = text.replace(f"\\{gate} ", f"{cell} ")
    (directory / "netlist.v").write_text(text)
    (directory / "cells.v").write_text(CELLS)
    (directory / "contract.json").write_text(json.dumps(
        {"clock": None, "reset": None, "candidate_top": "recovered", "input_constraints": [], "output_masks": {},
         "ports": [{"name": n, "direction": d, "width": w} for n, d, w in ports]}, indent=1) + "\n")
    return directory / "netlist.v"


@contextmanager
def workspace(netlist, fold=None):
    """A temporary recovery workspace over `netlist`, with a copy of `fold`."""
    netlist = Path(netlist)
    with tempfile.TemporaryDirectory(prefix="netx-forward-") as scratch:
        work = Path(scratch)
        for name in ("netlist.v", "cells.v", "contract.json"):
            (work / name).symlink_to(netlist.with_name(name).resolve())
        if fold is not None:
            (work / "fold.json").write_text(json.dumps(fold))
        yield work


def whole_words(e, widths):
    """Whether `e` reads a multi-bit word other than one bit at a time."""
    if isinstance(e, ast.Slice) and isinstance(e.a, ast.Var) and e.hi == e.lo:
        return False
    if isinstance(e, ast.Var):
        return widths.get(e.name, 1) > 1
    return any(whole_words(c, widths) for c in ast.children(e))


def operator_word(e, widths):
    """Whether `e` applies an arithmetic, comparison, shift or selection to a
    whole multi-bit word (the non-vacuity condition)."""
    if isinstance(e, OPERATORS) and whole_words(e, widths):
        return True
    return any(operator_word(c, widths) for c in ast.children(e))


def entry_widths(session):
    return {w.name: w.width for w in session.base.in_words} | {n: session.words[n].width for n in session.entries}


def _fit(session, fitter, po, seconds):
    """One fitter on the current view in a forked child, killed at `seconds`
    (fit_linear, interpolate and fit_comparator have no timeout of their own)."""
    context = multiprocessing.get_context("fork")
    receive, send = context.Pipe(duplex=False)

    def run():
        try:
            options = {"timeout": seconds} if fitter in ("search", "search_predicate") else {}
            send.send(getattr(session, fitter)(po, **options))
        except Exception as exc:  # a fitter refusing the view is a failed fit
            send.send({"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]})

    child = context.Process(target=run)
    child.start()
    child.join(seconds)
    if child.is_alive():
        child.kill()
        child.join()
        return {"ok": False, "error": "timeout"}
    return receive.recv() if receive.poll() else {"ok": False, "error": "no result"}


def lift(session, candidate, name, seconds):
    """Fit one frontier candidate on its block and replace it when a fit
    reads whole words and is proved; bit-level fits are not replaced, since
    every replacement bounds all later blocks."""
    record = {"bits": candidate["bits"], "inputs": candidate["inputs"], "gates": candidate["gates"], "fits": []}
    started = time.monotonic()
    session.define(name, candidate["bits"])
    session.focus([name], candidate["inputs"])
    widths = dict(session.widths)
    fitters = (("search_predicate", "fit_comparator") if candidate["width"] == 1 else
               (("fit_linear", "interpolate") if len(candidate["inputs"]) <= 8 else ()) + ("search",))
    found = None
    for fitter in fitters:
        fit = _fit(session, fitter, name, seconds)
        if not fit.get("ok"):
            record["fits"].append({"fitter": fitter, "error": str(fit.get("error"))[:200]})
            continue
        word = whole_words(parse_expr(fit["expr"], widths), widths)
        record["fits"].append({"fitter": fitter, "expr": fit["expr"], "whole_words": word})
        if word:
            found = fit["expr"]
            break
    session.focus()
    if found is not None:
        verdict = session.replace(name, candidate["bits"], found, abc_timeout=10)
        record["replace"] = {k: verdict.get(k) for k in ("status", "context")}
    record["seconds"] = round(time.monotonic() - started, 2)
    return record


def tool_pass(netlist, output, *, candidate_seconds=10, total_seconds=1200, max_gates=400):
    """Deterministic replacements by the fitters, from inputs toward outputs:
    each frontier candidate is tried once on its block; the frontier is
    recomputed after every replacement."""
    output.mkdir(parents=True)
    started = time.monotonic()
    records, tried, k = [], set(), 0
    with workspace(netlist) as work:
        session = Session(str(work / "netlist.v"))
        total = len(session.base.fanin_cone(session.base.pos)[1])
        candidates = session.frontier(limit=1 << 30, max_gates=max_gates)["candidates"]
        while time.monotonic() - started < total_seconds:
            fresh = [c for c in candidates if (tuple(c["bits"]), tuple(c["inputs"])) not in tried]
            if not fresh:
                break
            tried.add((tuple(fresh[0]["bits"]), tuple(fresh[0]["inputs"])))
            records.append(lift(session, fresh[0], f"t{k}", candidate_seconds))
            if records[-1].get("replace", {}).get("status") == "equiv":
                k += 1
                candidates = session.frontier(limit=1 << 30, max_gates=max_gates)["candidates"]
        spec = {"words": session.entries}
        needed = session._gates_needed()
    (output / "fold.json").write_text(json.dumps(spec, indent=1) + "\n")
    summary = {"netlist": str(netlist), **source_revision(), "candidate_seconds": candidate_seconds,
               "total_seconds": total_seconds, "max_gates": max_gates, "seconds": round(time.monotonic() - started, 1),
               "candidates_tried": len(records), "replacements": k, "gates": total, "gates_needed": needed,
               "stopped": "time" if time.monotonic() - started >= total_seconds else "frontier exhausted"}
    (output / "tool.json").write_text(json.dumps(summary | {"candidates": records}, indent=1) + "\n")
    return summary


def reprove(netlist, spec, seconds=300):
    """R1: replay every entry in order in a fresh session; each replacement
    must be proved again. Stops at the first entry that is not."""
    rows = []
    with workspace(netlist) as work:
        session = Session(str(work / "netlist.v"))
        for name, entry in spec["words"].items():
            try:
                if "group" in entry:
                    session.group(name, entry["group"])
                    rows.append({"word": name, "status": "group"})
                    continue
                verdict = session._replace(name, entry["bits"], entry["expr"], entry.get("signed"), seconds,
                                           entry.get("context", []))
            except OpError as exc:
                verdict = {"status": "rejected", "reason": str(exc)[:300]}
            rows.append({"word": name} | {k: verdict.get(k) for k in ("status", "proof", "context", "reason",
                                                                      "block_gates")})
            if verdict["status"] != "equiv":
                break
    return rows


def compose(session, names=None):
    """The composed design as Verilog `top`: the netlist's gates except the
    drivers of replaced nets, one module per replacement, groups as
    concatenations, all outputs as one word in `base.pos` order. Only the
    replacements in `names` (default: all) are replaced; the others keep
    their gates, and those a replaced module reads are outputs of the rest."""
    base = session.base
    widths = entry_widths(session)
    exprs = {n: parse_expr(e["expr"], widths) for n, e in session.entries.items()
             if "bits" in e and (names is None or n in names)}
    words = [session.words[n] for n in exprs]
    read = set().union(*map(ast.variables, exprs.values()))
    kept = [session.words[n] for n, e in session.entries.items() if "bits" in e and n not in exprs and n in read]
    replaced = {b for w in words for b in w.bits}
    rest = Netlist(name="rest", n_nets=base.n_nets, net_names=dict(base.net_names),
                   gates=[g for g in base.gates if g.out not in replaced], const0=base.const0, const1=base.const1)
    rest.in_words = base.in_words + [Word(w.name, w.bits, True) for w in words]
    rest.out_words = [Word("netx_all", list(base.pos), False)] + [Word(w.name, w.bits, False) for w in kept]
    rest.pis = [b for w in rest.in_words for b in w.bits]
    rest.pos = [b for w in rest.out_words for b in w.bits]
    name = ast.verilog_name
    span = lambda width: f"[{width - 1}:0] " if width > 1 else ""
    modules = [netlist_to_verilog(rest, rest.out_words, "netx_rest")]
    body = [f"  wire {span(w.width)}{name(w.name)};" for w in kept]
    for k, (word, entry) in enumerate(session.entries.items()):
        if "group" in entry:
            body.append(f"  wire {span(len(entry['group']))}{name(word)} = "
                        f"{{{', '.join(name(m) for m in reversed(entry['group']))}}};")
            continue
        if word not in exprs:
            continue
        e = exprs[word]
        inputs = [Word(v, [0] * widths[v], True) for v in sorted(ast.variables(e))]
        modules.append(ast.expr_to_verilog(f"netx_r{k}", inputs, {word: (e, len(entry["bits"]), False)},
                                           set(entry.get("signed", []))))
        links = [f".{name(w.name)}({name(w.name)})" for w in inputs] + [f".{name(word)}({name(word)})"]
        body += [f"  wire {span(len(entry['bits']))}{name(word)};", f"  netx_r{k} r{k}({', '.join(links)});"]
    out = name("netx_all")
    links = [f".{name(w.name)}({name(w.name)})" for w in rest.in_words + rest.out_words[1:]] + [f".{out}({out})"]
    ports = [name(w.name) for w in base.in_words] + [out]
    top = ([f"module top({', '.join(ports)});"] + [f"  input {span(w.width)}{name(w.name)};" for w in base.in_words] +
           [f"  output {span(len(base.pos))}{out};"] + body + [f"  netx_rest rest({', '.join(links)});", "endmodule"])
    return "\n".join(modules + ["\n".join(top)]) + "\n"


def multiplies(e, widths):
    """Whether `e` multiplies two non-constant values wider than one bit: the
    operators that SAT-based equivalence checking (ABC) cannot prove across
    structures. A product with a one-bit factor is a mask (one AND per bit),
    which ABC proves."""
    factor = lambda x: bool(ast.variables(x)) and not one_bit(x, widths)
    if isinstance(e, ast.Mul) and factor(e.a) and factor(e.b):
        return True
    if isinstance(e, ast.Pow) and e.k >= 2 and factor(e.a):
        return True
    return any(multiplies(c, widths) for c in ast.children(e))


def one_bit(e, widths):
    """Whether `e` is one bit wide: a one-bit word, slice or truncation, a
    comparison, 0 or 1, or a product, bitwise combination or choice of such."""
    if isinstance(e, ast.Var):
        return widths[e.name] == 1
    if isinstance(e, ast.Const):
        return e.val in (0, 1)
    if isinstance(e, (ast.Cmp, ast.Eq, ast.Ne)):
        return True
    if isinstance(e, ast.Slice):
        return e.hi == e.lo
    if isinstance(e, ast.Mod2k):
        return e.k == 1
    if isinstance(e, (ast.Mul, ast.BitAnd, ast.BitOr, ast.BitXor)):
        return one_bit(e.a, widths) and one_bit(e.b, widths)
    if isinstance(e, ast.Ite):
        return one_bit(e.t, widths) and one_bit(e.f, widths)
    return False


def emitted(session, name, seconds):
    """The deliverable's module for replacement `name`, as Yosys reads and
    maps it, against the entry's expression, by the replace decision methods.
    With R1 (the netlist block equals the expression) this proves the block
    equal to the module that replaces it."""
    entry, widths = session.entries[name], entry_widths(session)
    e = parse_expr(entry["expr"], widths)
    used = sorted(ast.variables(e))
    rename = {v: ast.Var(ast.verilog_name(v)) for v in used}
    e = ast.substitute(e, rename)
    inputs = [Word(rename[v].name, [0] * widths[v], True) for v in used]
    signed = {rename[v].name for v in entry.get("signed", []) if v in rename}
    out = ast.verilog_name(name)
    rtl = ast.expr_to_verilog("original", inputs, {out: (e, len(entry["bits"]), False)}, signed)
    with tempfile.TemporaryDirectory(prefix="netx-forward-emitted-") as scratch:
        module = Session(str(write_fixture(Path(scratch) / "module", rtl, [(w.name, "input", w.width) for w in inputs] +
                                           [(out, "output", len(entry["bits"]))])))
        word = next(w for w in module.base.out_words if w.name == out)
        result = check_expr(module.base, word, e, signed_inputs=signed, abc_timeout=seconds, workdir=scratch)
    return {"status": "undecided" if result.status == "presumed" else result.status, "proof": result.detail}


def coverage(session, entries=None):
    """Gates the design still needs, overall and per output, when only
    `entries` (default: all) are replaced."""
    base = session.base
    names = set(session.entries if entries is None else entries)
    stop = {b for n in names if "bits" in session.entries[n] for b in session.words[n].bits}
    total = len(base.fanin_cone(base.pos)[1])
    needed = len(base.fanin_cone(base.pos, stop)[1])
    outputs = {}
    for w in base.out_words:
        cone = len(base.fanin_cone(w.bits)[1])
        if cone:
            outputs[w.name] = {"gates": cone, "needed": len(base.fanin_cone(w.bits, stop)[1])}
    return {"gates": total, "needed": needed, "hidden": round(1 - needed / total, 4) if total else 0.0,
            "outputs_fully_replaced": sum(o["needed"] == 0 for o in outputs.values()), "outputs": len(outputs),
            "per_output": outputs}


def _episode_items(directory):
    """The completed MCP calls and shell commands of an episode in order:
    attempt 1 streams to events.jsonl, attempt k to events-k.jsonl."""
    paths = sorted(Path(directory).glob("events*.jsonl"),
                   key=lambda p: int(p.stem.partition("-")[2] or 1))
    for path in paths:
        for line in path.read_text(errors="replace").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            item = event.get("item") or {}
            # Each call is streamed as item.started then item.completed.
            if event.get("type") != "item.completed":
                continue
            if item.get("type") == "mcp_tool_call":
                text = ((item.get("result") or {}).get("content") or [{}])[0].get("text", "{}")
                try:
                    result = json.loads(text)
                except ValueError:
                    result = {"error": text[:200]}
                yield {"tool": item.get("tool"), "arguments": item.get("arguments") or {},
                       "result": result if isinstance(result, dict) else {"error": str(result)[:200]}}
            elif item.get("type") == "command_execution":
                yield {"command": item.get("command") or ""}


def replace_calls(directory):
    """Every NetX replace call of an episode, from its event streams."""
    calls = []
    for item in _episode_items(directory):
        if item.get("tool") == "replace":
            result = item["result"]
            # `in_context` is what protocol v1 and v2 replace reported.
            calls.append({"word": item["arguments"].get("name"), "arguments": item["arguments"],
                          "status": result.get("status") or "error", "inputs": result.get("inputs"),
                          "in_context": result.get("in_context"), "context": result.get("context")} |
                         ({"error": str(result["error"])[:200]} if "error" in result else {}))
    return calls


def verify(netlist, fold, *, tool_fold=None, episode=None, seconds=600, replay_seconds=300):
    """R1, R2 and the non-vacuity condition for a fold.json, with the
    descriptive measures. Only a counterexample or a refused entry makes a
    fold `not robust`; a check that ends without proof or counterexample
    leaves it `undecided`."""
    netlist, spec = Path(netlist), json.loads(Path(fold).read_text())
    tool_words = json.loads(Path(tool_fold).read_text())["words"] if tool_fold else {}
    started = time.monotonic()
    r1 = reprove(netlist, spec, replay_seconds)
    r1_ok = len(r1) == len(spec["words"]) and all(r["status"] in ("equiv", "group") for r in r1)
    r1_refuted = any(r["status"] in ("cex", "rejected") for r in r1)
    with workspace(netlist, spec) as work:
        session = Session(str(work / "netlist.v"))
        widths = entry_widths(session)
        # R2 compares the composed design with the netlist in which the
        # multiplying replacements, which ABC cannot prove, are also replaced:
        # it checks all other logic end to end, and each substituted module
        # is checked against its expression, which R1 proved equal to its block.
        substituted = [n for n, e in session.entries.items() if "bits" in e and multiplies(parse_expr(e["expr"], widths), widths)]
        with tempfile.TemporaryDirectory(prefix="netx-forward-r2-") as scratch:
            cec, _ = miter_texts(compose(session, substituted), compose(session), session.base.in_words,
                                 Word("netx_all", list(session.base.pos), False), {}, seconds, scratch)
        modules = {n: emitted(session, n, replay_seconds) for n in substituted} if r1_ok else {}
        statuses = {cec} | {m["status"] for m in modules.values()}
        r2 = ("cex" if "cex" in statuses else "equiv" if statuses == {"equiv"} else
              next(x for x in (cec, *(m["status"] for m in modules.values())) if x != "equiv"))
        tool = [n for n, e in session.entries.items() if tool_words.get(n) == e]
        operators = [n for n, e in session.entries.items()
                     if "bits" in e and operator_word(parse_expr(e["expr"], widths), widths)]
        result = {"netlist": str(netlist), "fold": str(fold), **source_revision(),
                  "entries": len(spec["words"]), "groups": sum("group" in e for e in spec["words"].values()),
                  "replacements": sum("bits" in e for e in spec["words"].values()),
                  "r1": r1_ok, "r2": r2, "r2_cec": cec, "r2_substituted": substituted, "r2_modules": modules,
                  "operator_words": operators,
                  "proofs": {m: sum(r.get("proof") == m for r in r1) for m in sorted({r.get("proof") for r in r1} - {None})},
                  "robust": r1_ok and r2 == "equiv" and bool(operators),
                  "verdict": ("robust" if r1_ok and r2 == "equiv" and operators else
                              "inconclusive" if r1_ok and r2 == "equiv" else
                              "not robust" if r1_refuted or r2 == "cex" else "undecided"),
                  "coverage": coverage(session), "tool_entries": len(tool),
                  "coverage_tool_only": coverage(session, tool) if tool_fold else None,
                  "replay": r1, "seconds": round(time.monotonic() - started, 1)}
    if episode:
        calls = replace_calls(episode)
        equiv = [c["word"] for c in calls if c["status"] == "equiv"]
        result["replace_calls"] = {"total": len(calls), "equiv": len(equiv),
                                   "cex": sum(c["status"] == "cex" for c in calls),
                                   "cex_in_context_equiv": sum(c["status"] == "cex" and c["in_context"] == "equiv"
                                                               for c in calls),
                                   "equiv_with_context": sum(c["status"] == "equiv" and bool(c["context"]) for c in calls),
                                   "refused": sum(c["status"] == "error" for c in calls),
                                   "refused_by_boundary": sum("do not bound" in c.get("error", "") for c in calls),
                                   "other": sum(c["status"] not in ("equiv", "cex", "error") for c in calls),
                                   # proved, then removed from fold.json by the model
                                   "equiv_not_in_fold": [w for w in equiv if w not in spec["words"]],
                                   "calls": [{k: v for k, v in c.items() if k != "arguments"} for c in calls]}
    return result


# A shell command that may write fold.json; the episode state after it is unknown.
FOLD_WRITE = re.compile(r"fold\.json.*(json\.dump|write_text|open\([^)]*['\"]w)|>\s*fold\.json|(cp|mv) .*fold\.json", re.S)


def recheck(netlist, start, episode):
    """replace as it is now on the replace calls an episode refused with a
    counterexample, each in the fold state of its call: the start fold with
    the episode's groups, proved replacements and retractions before it
    (from their recorded results). A call after a shell command that may
    have written fold.json is skipped; `same_block` says whether the block
    has the bounding words it had then."""
    words, edited, rows = dict(json.loads(Path(start).read_text())["words"]), None, []
    for item in _episode_items(episode):
        if "command" in item:
            if FOLD_WRITE.search(item["command"]):
                edited = item["command"][:200]
            continue
        tool, arguments, result = item["tool"], item["arguments"], item["result"]
        if tool == "group" and "error" not in result:
            words[arguments["name"]] = {"group": list(arguments["words"])}
        elif tool == "retract" and "error" not in result:
            for name in result.get("removed", []):
                words.pop(name, None)
        elif tool == "replace" and result.get("status") == "equiv":
            words[arguments["name"]] = {"bits": list(arguments["bits"]), "expr": arguments["expr"]} | \
                ({"signed": sorted(set(arguments["signed"]) & set(result["inputs"]))} if arguments.get("signed") else {})
        elif tool == "replace" and result.get("status") == "cex":
            row = {"word": arguments.get("name"), "then": {k: result.get(k) for k in ("status", "in_context", "inputs")}}
            if edited:
                rows.append(row | {"skipped": "after a shell command that may write fold.json: " + edited})
                continue
            with workspace(netlist, {"words": words}) as work:
                session = Session(str(work / "netlist.v"))
                started = time.monotonic()
                try:
                    verdict = session.replace(arguments["name"], arguments["bits"], arguments["expr"],
                                              arguments.get("signed"))
                except OpError as exc:
                    verdict = {"status": "refused", "reason": str(exc)[:300]}
            rows.append(row | {k: verdict[k] for k in ("status", "context", "proof", "cex", "reason") if k in verdict} |
                        {"same_block": verdict.get("inputs") == result.get("inputs"),
                         "seconds": round(time.monotonic() - started, 2)})
    return {"netlist": str(netlist), "start": str(start), "episode": str(episode), **source_revision(), "calls": rows}


def _bits(net, width):
    return [f"{net}[{i}]" for i in range(width)] if width > 1 else [net]


# The fixture's replacements in forward order: word -> (nets, width, expr).
FIXTURE_FOLD = {"x": ("x", 8, "s ? a : c"), "sum": ("sum", 8, "x + b"), "o1w": ("o1", 8, "s ? sum : 8'd0"),
                "o2w": ("o2", 1, "sum < c"), "o3w": ("o3", 8, "s ? x ^ a : 8'd0")}


def controls(output):
    """The checks every robustness claim rests on, on the fixture; no model."""
    output = Path(output)
    output.mkdir(parents=True)
    netlist = write_fixture(output / "fixture")
    rows = {}

    def control(name, expected, observed, passed):
        rows[name] = {"expected": expected, "observed": observed, "passed": bool(passed)}

    with workspace(netlist) as work:
        session = Session(str(work / "netlist.v"))
        first = [{k: c[k] for k in ("bits", "inputs")} for c in session.frontier()["candidates"]]
        session.replace("x", _bits("x", 8), "s ? a : c")
        second = [{k: c[k] for k in ("bits", "inputs")} for c in session.frontier()["candidates"]]
    control("frontier", "a candidate x[0..7] bounded by [a, c, s]; after x, a candidate sum[0..7] bounded by [b, x]",
            {"first": first, "after_x": second},
            {"bits": _bits("x", 8), "inputs": ["a", "c", "s"]} in first and
            {"bits": _bits("sum", 8), "inputs": ["b", "x"]} in second)

    with workspace(netlist) as work:
        session = Session(str(work / "netlist.v"))
        statuses = {w: session.replace(w, _bits(n, k), e)["status"] for w, (n, k, e) in FIXTURE_FOLD.items()}
        shutil.copyfile(work / "fold.json", output / "positive-fold.json")
    good = verify(netlist, output / "positive-fold.json")
    control("positive", "every forward replacement equiv; R1, R2 equiv, hidden 1.0, non-vacuous",
            {"replace": statuses} | {k: good[k] for k in ("r1", "r2", "verdict", "operator_words")} |
            {"hidden": good["coverage"]["hidden"]},
            set(statuses.values()) == {"equiv"} and good["verdict"] == "robust" and good["coverage"]["hidden"] == 1.0)

    with workspace(netlist) as work:
        session = Session(str(work / "netlist.v"))
        at_output = session.check("o1", "s ? a + b : 8'd0")["status"]
        local = session.replace("sum", _bits("sum", 8), "a + b")
        control("care_set", "s ? a + b : 0 is equiv at o1, but sum = a + b is a cex and not replaced",
                {"check_o1": at_output, "replace_sum": local["status"], "cex": local.get("cex"),
                 "entries": list(session.entries)},
                at_output == "equiv" and local["status"] == "cex" and not session.entries)

    with workspace(netlist) as work:
        session = Session(str(work / "netlist.v"))
        session.replace("x", _bits("x", 8), "s ? a : c")
        local = session._replace("o3w", _bits("o3", 8), "8'd0", None, 60, [])
        wrong = session.replace("o3w", _bits("o3", 8), "8'd1")
        widened = session.replace("o3w", _bits("o3", 8), "8'd0")
        shutil.copyfile(work / "fold.json", output / "context-fold.json")
    context_check = verify(netlist, output / "context-fold.json")
    control("context", "after x, o3 = 0 has a local cex (x free) but holds through x's logic: it is accepted with "
            "context [x], R1 replays it and R2 is equiv; o3 = 1 stays a cex",
            {"local": local["status"], "wrong": wrong["status"], "wrong_cex": wrong.get("cex"),
             "widened": {k: widened.get(k) for k in ("status", "context", "proof")}} |
            {k: context_check[k] for k in ("r1", "r2", "verdict")},
            local["status"] == "cex" and wrong["status"] == "cex" and widened["status"] == "equiv" and
            widened.get("context") == ["x"] and context_check["r1"] and context_check["r2"] == "equiv")

    with workspace(netlist) as work:
        session = Session(str(work / "netlist.v"))
        backward = session.replace("sum", _bits("sum", 8), "(s ? a : c) + b")["status"]
        before = (work / "fold.json").read_text()
        try:
            session.replace("x", _bits("x", 8), "sum - b")
            refused = None
        except OpError as exc:
            refused = str(exc)[:300]
        control("forward_order", "sum from inputs is equiv; x = sum - b is refused and fold.json is unchanged",
                {"replace_sum": backward, "replace_x": refused},
                backward == "equiv" and refused is not None and (work / "fold.json").read_text() == before)

    with workspace(netlist) as work:
        session = Session(str(work / "netlist.v"))
        direct, inverted, absent = (session.locate(e, 8) for e in ("s ? a : c", "~(s ? a : c)", "a + c"))
    control("locate", "s ? a : c is found at x[0..7], its complement at x[0..7] inverted, a + c at no bit",
            {"direct": direct["direct"], "complement": inverted["complement"], "a_plus_c_missing": absent["missing"]},
            direct["direct"] == _bits("x", 8) and inverted["complement"] == _bits("x", 8) and len(absent["missing"]) == 8)

    with workspace(netlist) as work:
        session = Session(str(work / "netlist.v"))
        for word in ("x", "sum", "o1w", "o3w"):
            net, width, expr = FIXTURE_FOLD[word]
            session.replace(word, _bits(net, width), expr)
        retracted = session.retract(["x"])
        kept = json.loads((work / "fold.json").read_text())["words"]
        named = session.group("sel", ["s"])
        renamed = {w: session.replace(w, _bits(n, k), e)["status"] for w, (n, k, e) in
                   {"x": ("x", 8, "sel ? a : c"), "sum": ("sum", 8, "x + b"), "o1w": ("o1", 8, "sel ? sum : 8'd0")}.items()}
        shutil.copyfile(work / "fold.json", output / "renamed-fold.json")
    control("retract", "retract(x) also removes sum, o1w and o3w, which use it; fold.json is left empty",
            {"removed": retracted["removed"], "fold_words": list(kept)},
            retracted["removed"] == ["x", "sum", "o1w", "o3w"] and kept == {})
    named_check = verify(netlist, output / "renamed-fold.json")
    control("single_bit_group", "group(sel, [s]) names s; replacements over sel are equiv and the fold is robust",
            {"group": named, "replace": renamed} | {k: named_check[k] for k in ("r1", "r2", "verdict")},
            set(renamed.values()) == {"equiv"} and named_check["verdict"] == "robust")

    spec = json.loads((output / "positive-fold.json").read_text())
    spec["words"]["sum"]["expr"] = "x - b"
    (output / "tampered-fold.json").write_text(json.dumps(spec, indent=1) + "\n")
    bad = verify(netlist, output / "tampered-fold.json")
    control("tamper", "sum = x - b fails R1 at sum and R2 is a cex",
            {k: bad[k] for k in ("r1", "r2", "verdict")} | {"failed_at": bad["replay"][-1]},
            not bad["r1"] and bad["replay"][-1]["word"] == "sum" and bad["r2"] == "cex")

    with workspace(netlist) as work:
        session = Session(str(work / "netlist.v"))
        x = session.replace("x", _bits("x", 8), "s ? a : c")
        view = session._block(Word("sum", [session._net(b) for b in _bits("sum", 8)], False))
        # Wrong at one input only, which corner simulation does not try.
        wrong = parse_expr("x + b + ((x == 8'd77 && b == 8'd201) ? 8'd1 : 8'd0)", {"x": 8, "b": 8})
        point = check_expr(view, view.out_words[0], wrong, sim_patterns=0)
    control("exhaustive", "x (17 bounding bits) is proved by enumeration; x + b, wrong only at x = 77, b = 201, "
            "is refuted by enumeration at that input",
            {"x": x.get("proof"), "point": {"status": point.status, "method": point.detail, "cex": point.cex}},
            x.get("proof") == "exhaustive" and point.status == "cex" and point.detail == "exhaustive" and
            point.cex == {"x": 77, "b": 201})

    mac = write_fixture(output / "mac", MAC_RTL, MAC_PORTS)
    with workspace(mac) as work:
        session = Session(str(work / "netlist.v"))
        view = session._block(Word("y", [session._net(b) for b in _bits("y", 28)], False))
        widths = {w.name: w.width for w in view.in_words}
        off_by_two = sca.prove(view, view.out_words[0], parse_expr("a * b + c + 2", widths), set(), 60)
        proved = session.replace("mac", _bits("y", 28), "a * b + c")
    control("sca", "a * b + c over 48 input bits is proved by Arisca; the SCA tools alone do not prove a * b + c + 2",
            {"replace": proved["status"], "proof": proved.get("proof"), "off_by_two": off_by_two},
            proved["status"] == "equiv" and proved.get("proof") == "arisca" and off_by_two is None)

    multiplier = write_fixture(output / "multiplier", MUL_RTL, MUL_PORTS)
    with workspace(multiplier) as work:
        session = Session(str(work / "netlist.v"))
        open_block = session.replace("product", _bits("y", 32), "a * b", abc_timeout=5)
        entries = list(session.entries)
    (output / "undecided-fold.json").write_text(
        json.dumps({"words": {"product": {"bits": _bits("y", 32), "expr": "a * b"}}}, indent=1) + "\n")
    open_check = verify(multiplier, output / "undecided-fold.json", seconds=10, replay_seconds=5)
    control("undecided", "no method decides the plain 16 x 16 multiplier in 5 s: replace is undecided and replaces "
            "nothing, and a fold holding it is undecided, not refuted",
            {"replace": open_block["status"], "entries": entries} | {k: open_check[k] for k in ("r1", "r2", "verdict")},
            open_block["status"] == "undecided" and not entries and open_check["verdict"] == "undecided")

    tools = tool_pass(netlist, output / "tools", total_seconds=300)
    found = verify(netlist, output / "tools/fold.json", tool_fold=output / "tools/fold.json")
    replaced = {tuple(e["bits"]) for e in json.loads((output / "tools/fold.json").read_text())["words"].values()
                if "bits" in e}
    control("tool_pass", "the tools replace at least x and sum, and the result is robust",
            {k: tools[k] for k in ("replacements", "candidates_tried", "seconds")} |
            {k: found[k] for k in ("r1", "r2", "verdict")} | {"hidden": found["coverage"]["hidden"]},
            {tuple(_bits("x", 8)), tuple(_bits("sum", 8))} <= replaced and found["verdict"] == "robust")

    result = {**source_revision(), "controls": rows, "passed": all(r["passed"] for r in rows.values()),
              "verify": {"positive": good, "tampered": bad, "tool_pass": found, "single_bit_group": named_check,
                         "undecided": open_check, "context": context_check}}
    (output / "controls.json").write_text(json.dumps(result, indent=1) + "\n")
    return {name: row["passed"] for name, row in rows.items()} | {"passed": result["passed"]}


def forward_input(sample):
    """A recovery input for forward replacement: a built sample, or one that
    `netlist-input` prepared, proved equal to its source and left unchanged.
    No reference RTL is needed, since only the netlist judges replacements."""
    if (sample / "evaluator/build.json").is_file():
        return recovery_input(sample)
    source = json.loads((sample / "evaluator/source.json").read_text())
    if source["cec"]["status"] != "equiv" or any(
            source["agent_sha256"][name] != hashlib.sha256((sample / "agent" / name).read_bytes()).hexdigest()
            for name in ("netlist.v", "cells.v", "contract.json")):
        raise DatasetError(f"not a proved, unchanged recovery input: {sample}")
    return source


def recover(sample, start, output, *, seconds=1800, model=MODEL):
    """The LLM continues the replacements from the tool pass's fold.json with
    NetX MCP. The host only records the run; fold.json in the retained work
    directory is the result, verified afterwards."""
    sample, output = Path(sample), Path(output)
    output.mkdir(parents=True)
    if not isolation_preflight(output / "isolation.json", netx=True)["ok"]:
        raise ValueError("isolation or NetX MCP preflight failed; no model requests sent")
    # A provider overload outlasts seconds-long retries; waits of 30 s
    # doubling, up to five attempts, stay on the same clock.
    row = episode(sample, output / "episode", model=model, seconds=seconds, netx=True, prompt=FORWARD_PROMPT,
                  evaluate=lambda candidate, destination, **_: {"success": False, "status": "recorded"},
                  protocol=PROTOCOL, seed_files={"fold.json": Path(start)}, service_attempts=5, retry_seconds=30,
                  input_check=forward_input)
    publish(output)
    return row


def tampered(spec, word):
    """Negative control: `spec` with `word`'s expression complemented."""
    spec = json.loads(json.dumps(spec))
    spec["words"][word]["expr"] = f"~({spec['words'][word]['expr']})"
    return spec


def usage(directory):
    """Token use summed over the model calls of an episode (`input` includes
    `cached`; `output` includes `reasoning`)."""
    totals = dict.fromkeys(("calls", "calls_without_usage", "input", "cached", "cache_write", "output", "reasoning"), 0)
    for path in sorted(Path(directory).glob("requests*.jsonl")):
        for line in path.read_text(errors="replace").splitlines():
            try:
                used = json.loads(line).get("usage")
            except ValueError:
                continue
            totals["calls"] += 1
            if not used:
                totals["calls_without_usage"] += 1
                continue
            totals["input"] += used.get("input_tokens", 0)
            totals["cached"] += (used.get("input_tokens_details") or {}).get("cached_tokens", 0)
            totals["cache_write"] += (used.get("input_tokens_details") or {}).get("cache_write_tokens", 0)
            totals["output"] += used.get("output_tokens", 0)
            totals["reasoning"] += (used.get("output_tokens_details") or {}).get("reasoning_tokens", 0)
    return totals


def _parallel(commands, logs):
    """Run maintained CLI steps side by side; each log keeps its step's output."""
    processes = []
    for command, log in zip(commands, logs):
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("wb") as stream:
            processes.append(subprocess.Popen([sys.executable, "-m", "exp", *map(str, command)],
                                              cwd=Path(__file__).resolve().parents[1], stdout=stream,
                                              stderr=subprocess.STDOUT))
    return [p.wait() for p in processes]


def run(samples, output, *, seconds=1800, tool_seconds=600):
    """The forward test of several samples: their tool passes in parallel,
    then their LLM runs side by side, then verification and a tamper control
    of each, each step through this CLI."""
    samples, output = [Path(s) for s in samples], Path(output)
    output.mkdir(parents=True)
    _parallel([["forward-tools", s, "--output", output / s.name / "tools", "--seconds", tool_seconds] for s in samples],
              [output / s.name / "tools.log" for s in samples])
    _parallel([["forward-recover", s, "--start", output / s.name / "tools/fold.json", "--output", output / s.name / "llm",
                "--seconds", seconds] for s in samples], [output / s.name / "llm.log" for s in samples])
    fold = lambda s: output / s.name / "llm/episode/work/fold.json"
    _parallel([["forward-verify", s / "agent/netlist.v", fold(s), "--tool", output / s.name / "tools/fold.json",
                "--episode", output / s.name / "llm/episode", "--output", output / s.name / "verify"] for s in samples],
              [output / s.name / "verify.log" for s in samples])
    targets = [(s, json.loads((output / s.name / "verify/verify.json").read_text())["operator_words"]) for s in samples
               if (output / s.name / "verify/verify.json").is_file()]
    targets = [(s, words[0]) for s, words in targets if words]
    _parallel([["forward-verify", s / "agent/netlist.v", fold(s), "--tamper", word, "--output", output / s.name / "tamper"]
               for s, word in targets], [output / s.name / "tamper.log" for s, _ in targets])
    return results(output)


def results(output):
    """results.json and results.md of a forward test from its retained outputs."""
    output = Path(output)
    rows = []
    for case in sorted(p for p in output.iterdir() if (p / "llm/episode/episode.json").is_file()):
        tools = json.loads((case / "tools/tool.json").read_text())
        episode_row = json.loads((case / "llm/episode/episode.json").read_text())
        found = case / "verify/verify.json"
        checked = json.loads(found.read_text()) if found.is_file() else {}
        bad = case / "tamper/verify.json"
        tamper = json.loads(bad.read_text()) if bad.is_file() else {}
        coverage = checked.get("coverage", {})
        rows.append({"case": case.name, "verdict": checked.get("verdict"), "r1": checked.get("r1"), "r2": checked.get("r2"),
                     "operator_words": len(checked.get("operator_words", [])), "groups": checked.get("groups"),
                     "replacements": checked.get("replacements"), "tool_replacements": tools["replacements"],
                     "hidden": coverage.get("hidden"), "gates": coverage.get("gates"),
                     "outputs_fully_replaced": coverage.get("outputs_fully_replaced"), "outputs": coverage.get("outputs"),
                     "replace_calls": {k: v for k, v in checked.get("replace_calls", {}).items() if k != "calls"},
                     "tamper": {k: tamper.get(k) for k in ("r1", "r2", "verdict")} if tamper else None,
                     "tool_seconds": tools["seconds"], "model_seconds": round(episode_row.get("recovery_seconds") or 0, 1),
                     "termination": episode_row.get("termination"), "verify_seconds": checked.get("seconds"),
                     "tokens": usage(case / "llm/episode"),
                     "codex": [r["link"] for r in sessions(case / "llm")]})
    (output / "results.json").write_text(json.dumps(rows, indent=1) + "\n")
    lines = ["| case | verdict | R1 | R2 | operator words | groups / replacements (tools) | hidden | outputs fully replaced | "
             "tamper R1 / R2 | tools s | model s | termination | verify s | input tok (cached) | output tok (reasoning) | calls |",
             "|---" * 16 + "|"]
    for r in rows:
        t = r["tokens"]
        lines.append(f"| {r['case']} | {r['verdict']} | {r['r1']} | {r['r2']} | {r['operator_words']} | "
                     f"{r['groups']} / {r['replacements']} ({r['tool_replacements']}) | {r['hidden']} | "
                     f"{r['outputs_fully_replaced']}/{r['outputs']} | "
                     f"{(r['tamper'] or {}).get('r1')} / {(r['tamper'] or {}).get('r2')} | {r['tool_seconds']} | "
                     f"{r['model_seconds']} | {r['termination']} | {r['verify_seconds']} | {t['input']:,} ({t['cached']:,}) | "
                     f"{t['output']:,} ({t['reasoning']:,}) | {t['calls']} ({t['calls_without_usage']} without usage) |")
    lines += ["", "Codex sessions:"] + [f"- {r['case']}: {link}" for r in rows for link in r["codex"]]
    (output / "results.md").write_text("\n".join(lines) + "\n")
    return rows
