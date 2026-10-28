"""Run the NetX ECO flow on the ICCAD-2017 resource-aware patch benchmarks.

    python scripts/eco_2017.py <dir-with-unit*/>   # e.g. a hdl-benchmarks/iccad-2017 clone

For each single-target unit: solve(target) = rectify -> min-weight support ->
CEGIS-validate against golden (abc CEC). Reports the resource cost (weight
sum of the used base signals — the contest metric), CEC status, and time.
Multi-target units are listed but need joint multi-net rectification (TODO).
"""
import sys, os, re, time, signal
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from netx.eco import EcoSession


class _TO(Exception):
    pass


def _h(s, f):
    raise _TO()


def main(root, per_unit=90):
    signal.signal(signal.SIGALRM, _h)
    units = [u for u in sorted(os.listdir(root), key=lambda x: (len(x), x))
             if u.startswith("unit") and os.path.isdir(os.path.join(root, u))]
    print(f"{'unit':8} {'#tgt':>4} {'exh':>5} {'result':>9} {'rcost':>6} "
          f"{'|S|':>4} {'iters':>5} {'time':>6}")
    solved = 0
    for u in units:
        d = os.path.join(root, u)
        F, G = os.path.join(d, "F.v"), os.path.join(d, "G.v")
        ntg = len(set(re.findall(r"t_\d+", open(F).read())))
        if ntg != 1:
            print(f"{u:8} {ntg:>4} {'-':>5} {'multi-tgt':>9}")
            continue
        t = time.time()
        try:
            signal.alarm(per_unit)
            s = EcoSession(F, G)
            r = s.solve(s.targets[0], abc_timeout=30)
            signal.alarm(0)
            ok = "VERIFIED" if r["ok"] else "unsolved"
            solved += r["ok"]
            print(f"{u:8} {ntg:>4} {str(s.exhaustive):>5} {ok:>9} "
                  f"{str(r.get('resource_cost', '-')):>6} "
                  f"{len(r.get('support', [])):>4} {r['iters']:>5} "
                  f"{time.time() - t:>5.0f}s")
        except _TO:
            signal.alarm(0)
            print(f"{u:8} {ntg:>4} {'?':>5} {'timeout':>9} {'-':>6} "
                  f"{'-':>4} {'-':>5} {'>' + str(per_unit):>6}")
        except Exception as e:                   # noqa: BLE001
            signal.alarm(0)
            print(f"{u:8} {ntg:>4} {'?':>5} {'ERROR':>9}  {str(e)[:40]}")
    print(f"\nverified: {solved} single-target units")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1
         else "benchmarks/eco/iccad2017")
