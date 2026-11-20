"""Exact modular weighted moment DAGs, with precision-aware edge factors.

An edge (c,n) in precision p denotes c*F_n modulo2**p. Nonzero node n has
precision p-v2(c), and its first minimum-valuation coefficient is normalized
to1. A node denotes lo+x*hi. Dividing powers of two lowers precision; only odd
units are inverted. This is an independently implemented finite-ring extension
of the moment/weighted-edge idea, not the integer *BMD implementation in DAC95.
"""

from collections import OrderedDict
from .poly import Poly

ZERO = (0, 0)


class WeightedLimit(ValueError):
    pass


class _AllocatedNodeLimit(WeightedLimit):
    pass


class WeightedManager:
    def __init__(self, variables, width, budget, max_nodes=500000, max_work=500000000):
        if (
            type(width) is not int
            or not 1 <= width <= 4096
            or len(set(variables)) != len(variables)
        ):
            raise ValueError("invalid weighted moment domain")
        if any(type(v) is not int or v < 2 for v in [max_nodes, max_work]):
            raise ValueError("invalid weighted moment bounds")
        self.variables = list(variables)
        self.rank = {v: i for i, v in enumerate(variables)}
        self.end = len(variables)
        self.width = width
        self.budget = budget
        self.max_nodes = max_nodes
        self.max_work = max_work
        self.nodes = [None]
        self.counts = [0]
        self.ones = {}
        self.unique = {}
        self.plus = OrderedDict()
        self.times = OrderedDict()
        self.truncated = OrderedDict()
        self.cache_cap = 250000
        self.work = 0
        self.stage_start = 0
        self.stage_limit = 10000000
        self.collections = 0
        self.cumulative = 1
        self.peak_store = 1
        budget.check()

    def tick(self):
        self.work += 1
        if self.work > self.max_work:
            raise WeightedLimit("weighted total-work bound")
        if self.work - self.stage_start > self.stage_limit:
            raise WeightedLimit("weighted stage-work bound")
        if self.work % 128 == 0:
            self.budget.check()

    @staticmethod
    def valuation(c, p):
        return (c & -c).bit_length() - 1 if c else p

    def check(self, e, p):
        if e == ZERO:
            return
        c, n = e
        if not 0 < c < (1 << p) or self.nodes[n][0] != p - self.valuation(c, p):
            raise ValueError("weighted edge precision mismatch")

    def allocate(self, node, count):
        if len(self.nodes) >= self.max_nodes:
            raise _AllocatedNodeLimit("weighted allocated-node bound")
        n = len(self.nodes)
        self.nodes.append(node)
        self.counts.append(count)
        self.cumulative += 1
        self.peak_store = max(self.peak_store, len(self.nodes))
        return n

    def one(self, p):
        if p not in self.ones:
            self.ones[p] = self.allocate((p, self.end, None, None), 1)
        return self.ones[p]

    def constant(self, c, p=None):
        p = self.width if p is None else p
        c %= 1 << p
        return ZERO if not c else (c, self.one(p - self.valuation(c, p)))

    def rank_of(self, e):
        return self.end if e == ZERO else self.nodes[e[1]][1]

    def node(self, p, var, lo, hi):
        self.check(lo, p)
        self.check(hi, p)
        if hi == ZERO:
            return lo
        if not 0 <= var < self.end or min(self.rank_of(lo), self.rank_of(hi)) <= var:
            raise ValueError("unordered weighted node")
        low_valuation = self.valuation(lo[0], p)
        high_valuation = self.valuation(hi[0], p)
        low_leads = low_valuation <= high_valuation
        k = low_valuation if low_leads else high_valuation
        q = p - k
        leading, other = (lo, hi) if low_leads else (hi, lo)
        c = leading[0]
        unit = (1, leading[1])
        if other == ZERO:
            normalized = ZERO
        elif other[0] == c:
            normalized = (1, other[1])
        else:
            odd = c >> k
            weight = other[0] >> k
            if odd != 1:
                modulus = 1 << q
                weight = weight * pow(odd, -1, modulus) % modulus
            normalized = (weight, other[1])
        low, high = (unit, normalized) if low_leads else (normalized, unit)
        self.check(low, q)
        self.check(high, q)
        key = (q, var, low, high)
        if key not in self.unique:
            self.unique[key] = self.allocate(key, self.counts[low[1]] + self.counts[high[1]])
        return (c, self.unique[key])

    def remember(self, cache, key, value):
        cache[key] = value
        cache.move_to_end(key)
        if len(cache) > self.cache_cap:
            cache.popitem(last=False)
        return value

    def cached(self, cache, key):
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        return None

    def project(self, e, p):
        if e == ZERO:
            return ZERO
        c = e[0] % (1 << p)
        if not c:
            return ZERO
        return (c, self.truncate(e[1], p - self.valuation(c, p)))

    def truncate(self, n, p):
        if p == self.nodes[n][0]:
            return n
        # Rebuild a node after projecting its two children in low-to-high order.
        pending = [(n, p)]
        values = []
        while pending:
            frame = pending.pop()
            if len(frame) == 4:
                key, var, low_weight, high_weight = frame
                high = (high_weight, values.pop())
                low = (low_weight, values.pop())
                edge = self.node(key[1], var, low, high)
                if edge[0] != 1:
                    raise ValueError("primitive coefficient projection lost normalization")
                values.append(self.remember(self.truncated, key, edge[1]))
                continue

            n, p = frame
            if not n:
                values.append(0)
                continue
            old, var, lo, hi = self.nodes[n]
            if p == old:
                values.append(n)
                continue
            if not 1 <= p < old:
                raise ValueError("invalid weighted precision projection")
            self.tick()
            cached = self.cached(self.truncated, frame)
            if cached is not None:
                values.append(cached)
            elif var == self.end:
                values.append(self.remember(self.truncated, frame, self.one(p)))
            else:
                mask = (1 << p) - 1
                low_weight, high_weight = lo[0] & mask, hi[0] & mask
                low_child = (lo[1], p - self.valuation(low_weight, p)) if low_weight else ZERO
                high_child = (hi[1], p - self.valuation(high_weight, p)) if high_weight else ZERO
                pending.extend(((frame, var, low_weight, high_weight), high_child, low_child))
        return values.pop()

    def scale(self, e, c, p):
        self.check(e, p)
        if e == ZERO:
            return ZERO
        weight = e[0] * c % (1 << p)
        if not weight:
            return ZERO
        return (weight, self.truncate(e[1], p - self.valuation(weight, p)))

    def cofactors(self, e, p):
        self.check(e, p)
        c, n = e
        _, var, lo, hi = self.nodes[n]
        if var == self.end:
            raise ValueError("constant has no node cofactors")
        lift = lambda a: ZERO if a == ZERO else (c * a[0] % (1 << p), a[1])
        return lift(lo), lift(hi)

    def add(self, a, b, p=None):
        p = self.width if p is None else p
        # Evaluate subproblems in low-then-high order. Rebuild frames keep an
        # unchanged high edge, or pop its sum when both highs require work.
        pending = [(a, b)]
        values = []
        while pending:
            frame = pending.pop()
            if len(frame) == 3:
                key, var, high = frame
                if high is None:
                    high = values.pop()
                low = values.pop()
                values.append(self.remember(self.plus, key, self.node(p, var, low, high)))
                continue

            a, b = frame
            self.tick()
            self.check(a, p)
            self.check(b, p)
            if a == ZERO or b == ZERO:
                values.append(b if a == ZERO else a)
                continue
            if a[1] == b[1]:
                # The shared primitive polynomial only needs one projection,
                # to the precision implied by the new coefficient.
                factor = a[0] + b[0]
                if self.nodes[a[1]][1] == self.end:
                    values.append(self.constant(factor, p))
                else:
                    values.append(self.project((factor, a[1]), p))
                continue
            key = (p, min(a, b), max(a, b))
            cached = self.cached(self.plus, key)
            if cached is not None:
                values.append(cached)
                continue
            av, bv = self.rank_of(a), self.rank_of(b)
            if av == bv == self.end:
                values.append(self.remember(self.plus, key, self.constant(a[0] + b[0], p)))
            elif av == bv:
                al, ah = self.cofactors(a, p)
                bl, bh = self.cofactors(b, p)
                pending.extend(((key, av, None), (ah, bh), (al, bl)))
            elif av < bv:
                al, ah = self.cofactors(a, p)
                pending.extend(((key, av, ah), (al, b)))
            else:
                bl, bh = self.cofactors(b, p)
                pending.extend(((key, bv, bh), (a, bl)))
        return values.pop()

    def multiply(self, a, b, p=None):
        p = self.width if p is None else p
        self.tick()
        self.check(a, p)
        self.check(b, p)
        if a == ZERO or b == ZERO:
            return ZERO
        key = (p, min(a, b), max(a, b))
        out = self.cached(self.times, key)
        if out is not None:
            return out
        av, bv = self.rank_of(a), self.rank_of(b)
        if av == self.end:
            out = self.scale(b, a[0], p)
        elif bv == self.end:
            out = self.scale(a, b[0], p)
        elif a[0] != 1 or b[0] != 1:
            c = a[0] * b[0] % (1 << p)
            if not c:
                out = ZERO
            else:
                q = p - self.valuation(c, p)
                core = self.multiply((1, self.truncate(a[1], q)), (1, self.truncate(b[1], q)), q)
                out = ZERO if core == ZERO else (c * core[0] % (1 << p), core[1])
        elif av == bv:
            al, ah = self.cofactors(a, p)
            bl, bh = self.cofactors(b, p)
            lo = self.multiply(al, bl, p)
            hi = self.add(
                self.add(self.multiply(al, bh, p), self.multiply(ah, bl, p), p),
                self.multiply(ah, bh, p),
                p,
            )
            out = self.node(p, av, lo, hi)
        elif av < bv:
            al, ah = self.cofactors(a, p)
            out = self.node(p, av, self.multiply(al, b, p), self.multiply(ah, b, p))
        else:
            bl, bh = self.cofactors(b, p)
            out = self.node(p, bv, self.multiply(a, bl, p), self.multiply(a, bh, p))
        self.check(out, p)
        return self.remember(self.times, key, out)

    def encode(self, poly):
        if poly.mod_bits != self.width:
            raise ValueError("weighted modulus mismatch")
        out = ZERO
        for monomial, c in sorted(
            poly.t.items(), key=lambda kv: (tuple(sorted(self.rank[v] for v in kv[0])), kv[1])
        ):
            term = self.constant(c)
            for v in sorted((self.rank[n] for n in monomial), reverse=True):
                term = self.node(self.width, v, ZERO, term)
            out = self.add(out, term)
        return out

    def decode(self, root, cap):
        if self.counts[root[1]] > cap:
            raise WeightedLimit("weighted final explicit-term bound")
        pending = [(root, frozenset(), 1)]
        terms = {}
        mask = (1 << self.width) - 1
        while pending:
            self.tick()
            edge, key, weight = pending.pop()
            if edge == ZERO:
                continue
            c, n = edge
            weight = weight * c & mask
            _, var, lo, hi = self.nodes[n]
            if var == self.end:
                terms[key] = weight
            else:
                pending.append((lo, key, weight))
                pending.append((hi, key | {self.variables[var]}, weight))
        return Poly(terms, self.width)._norm()

    def collect(self, root):
        old = self.nodes
        mapping = {0: 0}
        nodes = [None]
        counts = [0]
        ones = {}
        unique = {}
        pending = [(root[1], False)]
        while pending:
            self.tick()
            n, ready = pending.pop()
            if n in mapping:
                continue
            p, var, lo, hi = old[n]
            if var == self.end:
                mapping[n] = len(nodes)
                ones[p] = len(nodes)
                nodes.append((p, var, None, None))
                counts.append(1)
                continue
            if not ready:
                pending.extend([(n, True), (lo[1], False), (hi[1], False)])
                continue
            low = (lo[0], mapping[lo[1]])
            high = (hi[0], mapping[hi[1]])
            key = (p, var, low, high)
            mapping[n] = len(nodes)
            unique[key] = len(nodes)
            nodes.append(key)
            counts.append(self.counts[n])
        result = (root[0], mapping[root[1]])
        self.nodes, self.counts, self.ones, self.unique = nodes, counts, ones, unique
        self.plus.clear()
        self.times.clear()
        self.truncated.clear()
        self.collections += 1
        return result


class WeightedPolynomial:
    def __init__(self, initial, variables, budget):
        self.manager = WeightedManager(variables, initial.mod_bits, budget)
        self.root = self.manager.encode(initial)
        self.maximum_terms = self.manager.counts[self.root[1]]
        self.nodes_after_collection = len(self.manager.nodes)

    def has_var(self, var):
        m = self.manager
        rank = m.rank[var]
        root = m.rank_of(self.root)
        if root < rank:
            raise ValueError("weighted elimination skipped earlier root")
        return root == rank

    def substitute(self, var, replacement):
        m = self.manager
        if any(m.rank[v] <= m.rank[var] for v in replacement.variables()):
            raise ValueError("weighted replacement violates DAG")
        if not self.has_var(var):
            return
        m.stage_start = m.work

        def substituted():
            lo, hi = m.cofactors(self.root, m.width)
            return m.add(lo, m.multiply(m.encode(replacement), hi))

        try:
            result = substituted()
        except _AllocatedNodeLimit:
            # The previous root is still valid. Reclaim dead nodes, then
            # retry within this substitution's original work allowance.
            self.root = m.collect(self.root)
            self.nodes_after_collection = len(m.nodes)
            result = substituted()
        self.root = result
        self.maximum_terms = max(self.maximum_terms, m.counts[self.root[1]])
        # Keep useful arithmetic caches across more substitutions while still
        # compacting before the allocation cap forces a mid-stage retry.
        threshold = min(m.max_nodes // 2, max(16384, 3 * self.nodes_after_collection))
        if len(m.nodes) >= threshold:
            self.root = m.collect(self.root)
            self.nodes_after_collection = len(m.nodes)

    def to_poly(self, cap):
        m = self.manager
        m.stage_start = m.work
        return m.decode(self.root, cap)

    def statistics(self):
        m = self.manager
        return {
            "representation": "precision-aware modular weighted moment DAG",
            "allocated_nodes": len(m.nodes),
            "implicit_terms": m.counts[self.root[1]],
            "max_implicit_terms": self.maximum_terms,
            "work": m.work,
            "max_work": m.max_work,
            "max_nodes": m.max_nodes,
            "per_stage_work_limit": m.stage_limit,
            "collections": m.collections,
            "cumulative_allocations": m.cumulative,
            "peak_store_nodes": m.peak_store,
            "addition_cache": len(m.plus),
            "multiplication_cache": len(m.times),
            "projection_cache": len(m.truncated),
        }
