"""Independent transaction oracles and reproducible reachability witnesses."""

from pathlib import Path
import random

from .builder import PACKAGE_DIR, write_json
from netx.verify.sequential import EDA, execute


def exercise(family: str, variant: int, output: Path, *, seed=97173, cycles=768):
    """Compare real simulated outputs with arithmetic/list-based Python oracles.

    These are functional tests and finite reachability witnesses, not an
    equivalence proof. The separate reset-based proof remains mandatory.
    """
    output.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    events = {"reset": 0, "cancel_active": 0, "backpressure": 0}
    if family == "accumulator":
        inputs = {"rst": 1, "start": 1, "pause": 1, "cancel": 1, "out_ready": 1,
                  "initial_value": 16, "step": 16, "limit": 16, "count": 5}
        outputs = {"ready": 1, "busy": 1, "out_valid": 1, "result": 16, "iterations": 5}
        parameter = "EARLY_EXIT"
        events.update(pause_active=0, saturation=0, threshold_exit=0, finish=0)
    elif family == "packet":
        inputs = {"rst": 1, "start": 1, "cancel": 1, "retry": 1, "length": 3,
                  "in_data": 8, "in_valid": 1, "out_ready": 1}
        outputs = {"ready": 1, "in_ready": 1, "out_valid": 1, "out_last": 1,
                   "out_data": 8, "checksum": 16}
        parameter = "RETRY"
        events.update(replay=0, four_byte_packet=0, finish=0)
    else:
        raise ValueError("unknown constructed family")
    declarations = ["module tb; reg clk = 0;"]
    declarations += [f"reg [{w-1}:0] {n};" for n, w in inputs.items()]
    declarations += [f"wire [{w-1}:0] {n};" for n, w in outputs.items()]
    declarations += [f"{family} #(.{parameter}({variant})) dut(.clk(clk)," +
                     ",".join(f".{n}({n})" for n in [*inputs, *outputs]) + ");", "initial begin"]
    expected, witnesses = [], {}
    planned, index, valid, result, iterations = [], 0, 0, 0, 0
    shortened = False
    phase, packet, cursor, size, checksum = "idle", [], 0, 0, 0
    for cycle in range(cycles):
        values = {n: rng.getrandbits(w) for n, w in inputs.items()}
        values.update(rst=int(cycle % 257 == 0), start=int(rng.random() < .2),
                      cancel=int(rng.random() < .025), out_ready=int(rng.random() < .65))
        before = dict(events)
        if family == "accumulator":
            values["count"] = rng.randrange(1, 12)
            values["step"] = rng.choice((0, 1, 32767, 65535, rng.randrange(65536)))
            active = bool(planned)
            ready = not active and not valid
            if values["rst"]:
                planned, index, valid, result, iterations = [], 0, 0, 0, 0
                events["reset"] += 1
            elif values["cancel"]:
                events["cancel_active"] += active
                planned, valid = [], 0
            else:
                events["backpressure"] += bool(valid and not values["out_ready"])
                if valid and values["out_ready"]:
                    valid = 0
                if values["start"] and ready:
                    # Closed-form prefix sums are independent of the RTL's
                    # accumulator, carry bit and decrementing loop counter.
                    planned = [min(65535, values["initial_value"] + k * values["step"])
                               for k in range(1, values["count"] + 1)]
                    shortened = False
                    if variant:
                        stop = next((i+1 for i, x in enumerate(planned) if x >= values["limit"]), len(planned))
                        shortened = stop < len(planned)
                        planned = planned[:stop]
                    index, iterations = 0, 0
                elif active and values["pause"]:
                    events["pause_active"] += 1
                elif active:
                    index += 1; iterations = index
                    if index == len(planned):
                        result, planned, valid = planned[-1], [], 1
                        # A cancelled/planned transaction is not a witness of
                        # the data-dependent completion branch.
                        events["threshold_exit"] += shortened
                        events["saturation"] += result == 65535
                        events["finish"] += 1
            row = [int(not planned and not valid), int(bool(planned)), valid, result, iterations]
        else:
            if values["rst"]:
                phase, packet, cursor, size, checksum = "idle", [], 0, 0, 0
                events["reset"] += 1
            elif values["cancel"]:
                events["cancel_active"] += phase != "idle"
                phase = "idle"
            elif values["start"] and phase == "idle":
                phase, packet, cursor, checksum = "collect", [], 0, 0
                size = max(1, min(4, values["length"]))
            elif phase == "collect" and values["in_valid"]:
                packet.append(values["in_data"])
                checksum = sum(packet)
                if len(packet) == size:
                    phase = "send"
                    events["four_byte_packet"] += size == 4
            elif phase == "send":
                events["backpressure"] += not values["out_ready"]
                if variant and values["retry"]:
                    events["replay"] += cursor > 0
                    cursor = 0
                elif values["out_ready"]:
                    cursor += 1
                    if cursor == size:
                        phase = "idle"; events["finish"] += 1
            row = [int(phase == "idle"), int(phase == "collect"), int(phase == "send"),
                   int(phase == "send" and cursor + 1 == size), packet[cursor] if phase == "send" else 0, checksum]
        for event, count in events.items():
            if count > before[event]:
                witnesses.setdefault(event, cycle)
        expected.append(row)
        declarations += [f"{n} = {inputs[n]}'d{v};" for n, v in values.items()]
        declarations += ["#5; clk = 1; #1;", '$display("' + " ".join(["%h"] * len(outputs)) + '", ' + ",".join(outputs) + ");", "#4; clk = 0;"]
    declarations += ["$finish; end endmodule"]
    tb = output / "stimulus.sv"
    tb.write_text("\n".join(declarations) + "\n")
    compiled = execute([str(EDA / "iverilog"), "-g2012", "-s", "tb", "-o", "sim.vvp",
                        str(PACKAGE_DIR / "hard" / (family + ".sv")), str(tb)], output, 30)
    if compiled.returncode:
        raise RuntimeError(compiled.stdout)
    simulation = execute([str(EDA / "vvp"), "sim.vvp"], output, 30)
    (output / "simulation.log").write_text(simulation.stdout)
    observed = []
    for line in simulation.stdout.splitlines():
        tokens = line.split()
        if len(tokens) == len(outputs) and all(all(c in "0123456789abcdefABCDEFxz" for c in t) for t in tokens):
            observed.append([int(t, 16) if not any(c in t for c in "xz") else None for t in tokens])
    differences = [i for i, (a, b) in enumerate(zip(observed, expected)) if a != b]
    required = set(events) - ({"threshold_exit"} if family == "accumulator" and not variant else
                              {"replay"} if family == "packet" and not variant else set())
    report = {"family": family, "variant": variant, "seed": seed, "cycles": cycles,
              "status": "PASS" if simulation.returncode == 0 and len(observed) == cycles and not differences and all(events[k] for k in required) else "FAIL",
              "mismatched_cycles": differences[:20], "observed_cycles": len(observed),
              "events": events, "first_witness_cycle": witnesses,
              "scope": "Independent functional simulation and finite reachability witnesses; not equivalence proof."}
    (output / "sim.vvp").unlink()
    write_json(output / "result.json", report)
    return report
