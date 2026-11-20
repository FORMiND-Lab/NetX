# ICCAD-2021 CAD Contest Problem A — Functional ECO with Behavioral Change Guidance

Source: iccad-contest.org/2021 (Cadence). Each `testNN/` has:
- `g1.v` — implementation netlist (synthesized+optimized from R1, so G1 ≡ R1)
- `r1.v` — old spec (behavioral-change guidance; G1 == R1)
- `r2.v` — new spec; goal: patch G1 so patched-G1 ≡ R2, minimising patch size.

Patch output is `top_eco` (see problem PDF §2.1/§4.4): rectify some wires of G1
(disconnect their drivers, drive them from a support of existing wires).

NetX flow: `netx/eco/iccad21.py` (adapter onto the ECO kernel — a rectification
target = an existing wire whose driver is removed, reusing the undriven-target
pipeline), driver `scripts/eco21_run.py`. The contest grades wires, primitive
fanin contributions, and distinct literal constants in the emitted patch.
[Organizer specification, section 5](https://drive.google.com/file/d/1TnLgtNXpMiZfAbxwWvJv3TIiP-d6PZho/view?usp=sharing)
