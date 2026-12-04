"""Multi-threaded C++17 OpenMP SIMD exhaustive AIG miter prover (1..32 active PIs).

Complements in-process `NativeCircuit` EPS (`<= 24` PIs) by proving combinational
equivalence across up to `2^32` (4,294,967,296) assignments using a compiled,
content-hashed C++17 OpenMP binary operating on 512-pattern (`uint64_t[8]`) SIMD
blocks per thread.

Soundness invariants:
  1. Both AIGs are serialized with identical aligned PI/PO word orders and validated
     in C++ for combinationality (`L == 0`), matching `I`/`O`, valid topological
     delta encoding, and exact block-coverage accounting (`blocks_done == n_blocks`).
  2. Any candidate counterexample pattern returned by the C++ binary is independently
     replayed on Python `orig` and `cand` Netlists before reporting `refuted`.
  3. Compilation is content-hashed and atomic (temp file + `os.replace`) and degrades
     cleanly to `status="unknown"` if `g++` or OpenMP is unavailable.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from netx.circuit.netlist import Netlist
from netx.circuit.sim import simulate
from . import sca
from .cache import cache_root
from .elaborate import run_cancellable_cmd

OMP_EPS_MAX_BITS = 32

_CPP_SOURCE = r"""
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iostream>
#include <mutex>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

typedef uint64_t v8u64 __attribute__((vector_size(64)));

struct Gate {
    uint32_t lit0;
    uint32_t lit1;
};

struct Op {
    uint32_t dst;
    uint32_t l0;
    uint32_t l1;
};

struct OutPair {
    uint32_t lo;
    uint32_t lc;
    uint32_t po_idx;
};

struct Aig {
    uint32_t M = 0, I = 0, L = 0, O = 0, A = 0;
    std::vector<uint32_t> pos;
    std::vector<Gate> gates;
};

static bool read_uleb128(std::istream& in, uint32_t& out) {
    uint32_t x = 0;
    unsigned shift = 0;
    while (true) {
        int ch = in.get();
        if (ch == EOF) return false;
        uint32_t b = static_cast<uint32_t>(ch);
        if (shift >= 32) return false;
        x |= (b & 0x7Fu) << shift;
        if ((b & 0x80u) == 0u) {
            out = x;
            return true;
        }
        shift += 7;
    }
}

static bool load_aig(const char* path, Aig& aig) {
    std::ifstream in(path, std::ios::binary);
    if (!in) return false;
    std::string line;
    if (!std::getline(in, line)) return false;
    std::istringstream hdr(line);
    std::string magic;
    if (!(hdr >> magic >> aig.M >> aig.I >> aig.L >> aig.O >> aig.A)) return false;
    if (magic != "aig" || aig.L != 0 || aig.I == 0 || aig.I > 32 || aig.O == 0) return false;
    if (static_cast<uint64_t>(aig.I) + static_cast<uint64_t>(aig.A) > aig.M) return false;
    aig.pos.resize(aig.O);
    for (uint32_t i = 0; i < aig.O; ++i) {
        if (!std::getline(in, line)) return false;
        char* endp = nullptr;
        unsigned long long v = std::strtoull(line.c_str(), &endp, 10);
        if (endp == line.c_str() || (v >> 1) > aig.I + aig.A) return false;
        aig.pos[i] = static_cast<uint32_t>(v);
    }
    aig.gates.resize(aig.A);
    for (uint32_t i = 0; i < aig.A; ++i) {
        uint32_t d0 = 0, d1 = 0;
        if (!read_uleb128(in, d0) || !read_uleb128(in, d1)) return false;
        uint32_t lhs = 2u * (aig.I + 1u + i);
        if (d0 > lhs) return false;
        uint32_t rhs0 = lhs - d0;
        if (d1 > rhs0) return false;
        uint32_t rhs1 = rhs0 - d1;
        aig.gates[i] = Gate{rhs0, rhs1};
    }
    return true;
}

static inline v8u64 make_splat(uint64_t v) {
    v8u64 r = {v, v, v, v, v, v, v, v};
    return r;
}

int main(int argc, char** argv) {
    if (argc < 4) {
        std::cout << "{\"status\":\"error\",\"reason\":\"usage\"}\n";
        return 2;
    }
    const char* orig_path = argv[1];
    const char* cand_path = argv[2];
    double timeout_s = std::atof(argv[3]);
    int req_threads = (argc >= 5) ? std::atoi(argv[4]) : 0;

    auto t_start = std::chrono::steady_clock::now();
    auto t_deadline = t_start + std::chrono::duration<double>(timeout_s > 0.05 ? timeout_s : 0.05);

    Aig orig, cand;
    if (!load_aig(orig_path, orig) || !load_aig(cand_path, cand)) {
        std::cout << "{\"status\":\"error\",\"reason\":\"aig_load_failed\"}\n";
        return 1;
    }
    if (orig.I != cand.I || orig.O != cand.O) {
        std::cout << "{\"status\":\"error\",\"reason\":\"interface_mismatch\"}\n";
        return 1;
    }

    const uint32_t n_pi = orig.I;
    const uint32_t n_po = orig.O;
    const uint32_t total_and = orig.A + cand.A;
    const uint32_t total_nodes = 1u + n_pi + total_and;
    const uint32_t cand_off = 2u * orig.A;

    // Build unified combined DAG sharing PIs 1..n_pi
    std::vector<Gate> all_gates(total_and);
    for (uint32_t i = 0; i < orig.A; ++i) {
        all_gates[i] = orig.gates[i];
    }
    auto map_cand_lit = [&](uint32_t lit) -> uint32_t {
        return ((lit >> 1) <= n_pi) ? lit : (lit + cand_off);
    };
    for (uint32_t i = 0; i < cand.A; ++i) {
        all_gates[orig.A + i] = Gate{map_cand_lit(cand.gates[i].lit0), map_cand_lit(cand.gates[i].lit1)};
    }
    std::vector<uint32_t> o_pos(n_po), c_pos(n_po);
    for (uint32_t o = 0; o < n_po; ++o) {
        o_pos[o] = orig.pos[o];
        c_pos[o] = map_cand_lit(cand.pos[o]);
    }

    const uint64_t total_patterns = 1ULL << n_pi;
    uint32_t low_bits = n_pi;
    if (n_pi > 22u) {
        low_bits = std::min<uint32_t>(19u, std::max<uint32_t>(13u, n_pi - 10u));
    } else if (n_pi > 16u) {
        low_bits = std::max<uint32_t>(9u, n_pi - 7u);
    }
    const uint32_t high_bits = n_pi - low_bits;
    const uint64_t n_parts = 1ULL << high_bits;
    const uint64_t part_patterns = 1ULL << low_bits;
    const uint64_t blocks_per_part = (part_patterns + 511ULL) >> 9;

    static const uint64_t BIT_MASK[6] = {
        0xAAAAAAAAAAAAAAAAULL,
        0xCCCCCCCCCCCCCCCCULL,
        0xF0F0F0F0F0F0F0F0ULL,
        0xFF00FF00FF00FF00ULL,
        0xFFFF0000FFFF0000ULL,
        0xFFFFFFFF00000000ULL,
    };

    int hw_threads = static_cast<int>(std::thread::hardware_concurrency());
    if (hw_threads <= 0) hw_threads = 4;
    int actual_threads = (n_parts == 1ULL) ? 1 : (req_threads > 0 ? req_threads : hw_threads);
    if (actual_threads < 1) actual_threads = 1;
    if (static_cast<uint64_t>(actual_threads) > n_parts) {
        actual_threads = static_cast<int>(n_parts);
    }

    std::atomic<bool> stop_flag{false};
    std::atomic<bool> found_cex{false};
    std::atomic<bool> timed_out{false};
    std::atomic<uint64_t> parts_done{0};
    std::atomic<uint64_t> next_part{0};
    std::mutex cex_mu;
    uint64_t best_cex_pat = ~0ULL;
    std::vector<uint32_t> best_cex_outs;

    const v8u64 all_zero = make_splat(0ULL);
    const v8u64 all_ones = make_splat(~0ULL);
    const v8u64 inv_tbl[2] = {all_zero, all_ones};

    auto worker = [&]() {
        std::vector<uint32_t> lit_map(total_nodes, 0u);
        std::vector<uint32_t> simp_l0(total_nodes, 0u);
        std::vector<uint32_t> simp_l1(total_nodes, 0u);
        std::vector<uint8_t> live(total_nodes, 0u);
        std::vector<uint32_t> refcnt(total_nodes, 0u);
        std::vector<uint32_t> slot_of(total_nodes, 0u);
        std::vector<uint32_t> live_ids;
        live_ids.reserve(std::min<size_t>(total_and, 65536u));
        std::vector<uint32_t> free_slots;
        free_slots.reserve(4096u);
        std::vector<Op> ops;
        ops.reserve(std::min<size_t>(total_and, 65536u));
        std::vector<OutPair> active_pos;
        active_pos.reserve(n_po);
        std::vector<v8u64> regs(std::max<uint32_t>(low_bits + 64u, 512u));

        // Pre-fill constant slot 0 and lower PI slots 1..min(low_bits, 9)
        regs[0] = all_zero;
        for (uint32_t j = 0; j < low_bits && j < 6u; ++j) {
            regs[j + 1u] = make_splat(BIT_MASK[j]);
        }
        for (uint32_t j = 6u; j < low_bits && j < 9u; ++j) {
            const uint32_t bit = j - 6u;
            v8u64 v = {
                ((0u >> bit) & 1u) ? ~0ULL : 0ULL,
                ((1u >> bit) & 1u) ? ~0ULL : 0ULL,
                ((2u >> bit) & 1u) ? ~0ULL : 0ULL,
                ((3u >> bit) & 1u) ? ~0ULL : 0ULL,
                ((4u >> bit) & 1u) ? ~0ULL : 0ULL,
                ((5u >> bit) & 1u) ? ~0ULL : 0ULL,
                ((6u >> bit) & 1u) ? ~0ULL : 0ULL,
                ((7u >> bit) & 1u) ? ~0ULL : 0ULL,
            };
            regs[j + 1u] = v;
        }
        for (uint32_t j = 0; j <= low_bits; ++j) {
            slot_of[j] = j;
        }

        uint64_t local_parts_done = 0;

        while (true) {
            if (stop_flag.load(std::memory_order_relaxed)) break;
            const uint64_t p_begin = next_part.fetch_add(uint64_t{4}, std::memory_order_relaxed);
            if (p_begin >= n_parts) break;
            const uint64_t p_end = std::min<uint64_t>(p_begin + uint64_t{4}, n_parts);
            for (uint64_t part = p_begin; part < p_end; ++part) {
                if (stop_flag.load(std::memory_order_relaxed)) break;
                if (std::chrono::steady_clock::now() >= t_deadline) {
                    timed_out.store(true, std::memory_order_relaxed);
                    stop_flag.store(true, std::memory_order_relaxed);
                    break;
                }

            // 1. Forward constant propagation & local AND identities for this partition
            lit_map[0] = 0u;
            for (uint32_t j = 0; j < low_bits; ++j) {
                lit_map[j + 1u] = 2u * (j + 1u);
            }
            for (uint32_t j = low_bits; j < n_pi; ++j) {
                lit_map[j + 1u] = static_cast<uint32_t>((part >> (j - low_bits)) & 1ULL);
            }

            for (uint32_t i = 0; i < total_and; ++i) {
                const uint32_t gid = n_pi + 1u + i;
                const uint32_t gl0 = all_gates[i].lit0;
                const uint32_t gl1 = all_gates[i].lit1;
                const uint32_t a = lit_map[gl0 >> 1] ^ (gl0 & 1u);
                const uint32_t b = lit_map[gl1 >> 1] ^ (gl1 & 1u);
                uint32_t res;
                if (a == 0u || b == 0u || a == (b ^ 1u)) {
                    res = 0u;
                } else if (a == 1u) {
                    res = b;
                } else if (b == 1u || a == b) {
                    res = a;
                } else {
                    res = 2u * gid;
                    simp_l0[gid] = a;
                    simp_l1[gid] = b;
                }
                lit_map[gid] = res;
            }

            // 2. Check outputs & mark live cone backwards
            active_pos.clear();
            bool instant_cex = false;
            std::vector<uint32_t> instant_failing;
            for (uint32_t o = 0; o < n_po; ++o) {
                const uint32_t lo = lit_map[o_pos[o] >> 1] ^ (o_pos[o] & 1u);
                const uint32_t lc = lit_map[c_pos[o] >> 1] ^ (c_pos[o] & 1u);
                if (lo == lc) continue;
                if (lo == (lc ^ 1u)) {
                    instant_cex = true;
                    instant_failing.push_back(o);
                } else {
                    active_pos.push_back(OutPair{lo, lc, o});
                }
            }
            if (instant_cex) {
                uint64_t pat = part << low_bits;
                {
                    std::lock_guard<std::mutex> lk(cex_mu);
                    if (!found_cex.load() || pat < best_cex_pat) {
                        best_cex_pat = pat;
                        best_cex_outs = std::move(instant_failing);
                    }
                    found_cex.store(true, std::memory_order_release);
                    stop_flag.store(true, std::memory_order_release);
                }
                break;
            }
            if (active_pos.empty()) {
                ++local_parts_done;
                continue;
            }

            std::fill(live.begin() + n_pi + 1u, live.end(), 0u);
            for (const auto& ap : active_pos) {
                const uint32_t no = ap.lo >> 1;
                const uint32_t nc = ap.lc >> 1;
                if (no > n_pi) live[no] = 1u;
                if (nc > n_pi) live[nc] = 1u;
            }
            live_ids.clear();
            for (uint32_t gid = total_nodes - 1u; gid > n_pi; --gid) {
                if (!live[gid]) continue;
                live_ids.push_back(gid);
                const uint32_t na = simp_l0[gid] >> 1;
                const uint32_t nb = simp_l1[gid] >> 1;
                if (na > n_pi) live[na] = 1u;
                if (nb > n_pi) live[nb] = 1u;
            }
            std::reverse(live_ids.begin(), live_ids.end());

            // 3. Reference counts + L1-cache register slot reuse
            for (uint32_t gid : live_ids) refcnt[gid] = 0u;
            for (const auto& ap : active_pos) {
                const uint32_t no = ap.lo >> 1;
                const uint32_t nc = ap.lc >> 1;
                if (no > n_pi) ++refcnt[no];
                if (nc > n_pi) ++refcnt[nc];
            }
            for (uint32_t gid : live_ids) {
                const uint32_t na = simp_l0[gid] >> 1;
                const uint32_t nb = simp_l1[gid] >> 1;
                if (na > n_pi) ++refcnt[na];
                if (nb > n_pi) ++refcnt[nb];
            }

            free_slots.clear();
            ops.clear();
            uint32_t next_slot = low_bits + 1u;
            for (uint32_t gid : live_ids) {
                const uint32_t a = simp_l0[gid];
                const uint32_t b = simp_l1[gid];
                const uint32_t na = a >> 1;
                const uint32_t nb = b >> 1;
                const uint32_t sa = slot_of[na];
                const uint32_t sb = slot_of[nb];
                uint32_t sd;
                if (!free_slots.empty()) {
                    sd = free_slots.back();
                    free_slots.pop_back();
                } else {
                    sd = next_slot++;
                }
                slot_of[gid] = sd;
                ops.push_back(Op{sd, (sa << 1) | (a & 1u), (sb << 1) | (b & 1u)});
                if (na > n_pi && --refcnt[na] == 0u) {
                    free_slots.push_back(sa);
                }
                if (nb > n_pi && nb != na && --refcnt[nb] == 0u) {
                    free_slots.push_back(sb);
                }
            }
            if (next_slot > regs.size()) {
                regs.resize(next_slot + 64u);
            }
            // Remap active_pos to slot literals
            for (auto& ap : active_pos) {
                ap.lo = (slot_of[ap.lo >> 1] << 1) | (ap.lo & 1u);
                ap.lc = (slot_of[ap.lc >> 1] << 1) | (ap.lc & 1u);
            }

            // 4. Tight L1-resident SIMD evaluation across all low blocks of this partition
            v8u64* r = regs.data();
            const Op* __restrict__ op_ptr = ops.data();
            const size_t n_ops = ops.size();
            const OutPair* __restrict__ po_ptr = active_pos.data();
            const size_t n_act_po = active_pos.size();
            bool part_failed = false;

            for (uint64_t b = 0; b < blocks_per_part; ++b) {
                if ((b & 127ULL) == 0ULL) {
                    if (stop_flag.load(std::memory_order_relaxed)) {
                        part_failed = true;
                        break;
                    }
                    if (b > 0ULL && std::chrono::steady_clock::now() >= t_deadline) {
                        timed_out.store(true, std::memory_order_relaxed);
                        stop_flag.store(true, std::memory_order_relaxed);
                        part_failed = true;
                        break;
                    }
                }
                const uint64_t lo_base = b << 9;
                const uint64_t cnt = (lo_base + 512ULL <= part_patterns) ? 512ULL : (part_patterns - lo_base);
                for (uint32_t j = 9u; j < low_bits; ++j) {
                    r[j + 1u] = inv_tbl[(lo_base >> j) & 1ULL];
                }

                for (size_t i = 0; i < n_ops; ++i) {
                    const uint32_t l0 = op_ptr[i].l0;
                    const uint32_t l1 = op_ptr[i].l1;
                    const v8u64 va = r[l0 >> 1] ^ inv_tbl[l0 & 1u];
                    const v8u64 vb = r[l1 >> 1] ^ inv_tbl[l1 & 1u];
                    r[op_ptr[i].dst] = va & vb;
                }

                v8u64 diff_v = all_zero;
                for (size_t k = 0; k < n_act_po; ++k) {
                    const uint32_t lo = po_ptr[k].lo;
                    const uint32_t lc = po_ptr[k].lc;
                    const v8u64 vo = r[lo >> 1] ^ inv_tbl[lo & 1u];
                    const v8u64 vc = r[lc >> 1] ^ inv_tbl[lc & 1u];
                    diff_v |= (vo ^ vc);
                }

                uint64_t diff[8];
                std::memcpy(diff, &diff_v, sizeof(diff));
                if (cnt < 512ULL) {
                    for (int k = 0; k < 8; ++k) {
                        uint64_t lane_start = static_cast<uint64_t>(k) * 64ULL;
                        if (lane_start >= cnt) {
                            diff[k] = 0ULL;
                        } else if (lane_start + 64ULL > cnt) {
                            diff[k] &= (1ULL << (cnt - lane_start)) - 1ULL;
                        }
                    }
                }

                uint64_t any_diff = diff[0] | diff[1] | diff[2] | diff[3] | diff[4] | diff[5] | diff[6] | diff[7];
                if (any_diff != 0ULL) {
                    int hit_lane = 0;
                    while (diff[hit_lane] == 0ULL) ++hit_lane;
                    int hit_bit = __builtin_ctzll(diff[hit_lane]);
                    uint64_t pat = (part << low_bits) | (lo_base + static_cast<uint64_t>(hit_lane) * 64ULL + static_cast<uint64_t>(hit_bit));
                    std::vector<uint32_t> failing;
                    for (size_t k = 0; k < n_act_po; ++k) {
                        const uint32_t lo = po_ptr[k].lo;
                        const uint32_t lc = po_ptr[k].lc;
                        uint64_t tmp_o[8], tmp_c[8];
                        std::memcpy(tmp_o, &r[lo >> 1], sizeof(tmp_o));
                        std::memcpy(tmp_c, &r[lc >> 1], sizeof(tmp_c));
                        uint64_t vo_b = ((tmp_o[hit_lane] >> hit_bit) & 1ULL) ^ (lo & 1u);
                        uint64_t vc_b = ((tmp_c[hit_lane] >> hit_bit) & 1ULL) ^ (lc & 1u);
                        if (vo_b != vc_b) failing.push_back(po_ptr[k].po_idx);
                    }
                    {
                        std::lock_guard<std::mutex> lk(cex_mu);
                        if (!found_cex.load() || pat < best_cex_pat) {
                            best_cex_pat = pat;
                            best_cex_outs = std::move(failing);
                        }
                        found_cex.store(true, std::memory_order_release);
                        stop_flag.store(true, std::memory_order_release);
                    }
                    part_failed = true;
                    break;
                }
            }
            if (!part_failed) {
                ++local_parts_done;
            }
            }
        }
        parts_done.fetch_add(local_parts_done, std::memory_order_relaxed);
    };

    if (actual_threads == 1) {
        worker();
    } else {
        std::vector<std::thread> pool;
        pool.reserve(static_cast<size_t>(actual_threads));
        for (int t = 0; t < actual_threads; ++t) {
            pool.emplace_back(worker);
        }
        for (auto& th : pool) {
            th.join();
        }
    }

    double elapsed = std::chrono::duration<double>(std::chrono::steady_clock::now() - t_start).count();
    if (found_cex.load()) {
        std::cout << "{\"status\":\"refuted\",\"pattern\":" << best_cex_pat
                  << ",\"failing_outputs\":[";
        for (size_t i = 0; i < best_cex_outs.size(); ++i) {
            if (i) std::cout << ",";
            std::cout << best_cex_outs[i];
        }
        std::cout << "],\"threads\":" << actual_threads << ",\"seconds\":" << elapsed << "}\n";
        return 0;
    }
    if (!found_cex.load() && !timed_out.load() && parts_done.load() == n_parts) {
        std::cout << "{\"status\":\"proved\",\"patterns\":" << total_patterns
                  << ",\"partitions\":" << n_parts << ",\"threads\":" << actual_threads
                  << ",\"seconds\":" << elapsed << "}\n";
        return 0;
    }
    uint64_t covered = parts_done.load() << low_bits;
    if (covered > total_patterns) covered = total_patterns;
    std::cout << "{\"status\":\"timeout\",\"covered\":" << covered
              << ",\"patterns\":" << total_patterns << ",\"threads\":" << actual_threads
              << ",\"seconds\":" << elapsed << "}\n";
    return 0;
}
"""

_BIN_CACHE: Path | None = None
_BIN_CACHE_BY_CXX: dict[str, Path] = {}
_FAILED_COMPILERS: dict[str, str] = {}
_LAST_COMPILE_ERROR: str | None = None


def _is_executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _resolve_cxx_compiler() -> tuple[str | None, str | None, str | None]:
    """Resolve a C++17 compiler (portable across Linux GCC/Clang and macOS Apple Clang).

    Returns `(resolved_path, source, error)`. Explicit `NETX_CXX` overrides fail closed
    when missing or non-executable rather than reporting `available=True` or silently
    falling back to another compiler.
    """
    netx_cxx = os.environ.get("NETX_CXX", "").strip()
    if netx_cxx:
        if os.sep in netx_cxx or (os.altsep and os.altsep in netx_cxx):
            p = Path(netx_cxx).expanduser()
            if _is_executable_file(p):
                return str(p.resolve()), "NETX_CXX", None
            if p.exists():
                return None, "NETX_CXX", f"configured NETX_CXX path is not executable: {netx_cxx}"
            return None, "NETX_CXX", f"configured NETX_CXX path does not exist: {netx_cxx}"
        found = shutil.which(netx_cxx)
        if found and _is_executable_file(Path(found)):
            return str(Path(found).resolve()), "NETX_CXX", None
        return None, "NETX_CXX", f"configured NETX_CXX command not found or not executable: {netx_cxx}"

    cxx_env = os.environ.get("CXX", "").strip()
    if cxx_env:
        if os.sep in cxx_env or (os.altsep and os.altsep in cxx_env):
            p = Path(cxx_env).expanduser()
            if _is_executable_file(p):
                return str(p.resolve()), "CXX", None
        else:
            found = shutil.which(cxx_env)
            if found and _is_executable_file(Path(found)):
                return str(Path(found).resolve()), "CXX", None

    for cand in ("c++", "g++", "clang++", "/usr/bin/c++", "/usr/bin/clang++", "/usr/bin/g++"):
        if os.sep in cand:
            p = Path(cand)
            if _is_executable_file(p):
                return str(p.resolve()), "PATH", None
        else:
            found = shutil.which(cand)
            if found and _is_executable_file(Path(found)):
                return str(Path(found).resolve()), "PATH", None
    return None, None, "no executable C++17 compiler (c++/g++/clang++) found on PATH"


def _find_cxx_compiler() -> str | None:
    """Find an executable C++17 compiler."""
    cxx, _source, _err = _resolve_cxx_compiler()
    return cxx


def last_compile_error() -> str | None:
    return _LAST_COMPILE_ERROR


def diagnose_omp_eps_toolchain() -> dict:
    """Inspect C++17 compiler availability for the multi-threaded SIMD EPS prover."""
    cxx, source, error = _resolve_cxx_compiler()
    out = {
        "available": bool(cxx),
        "compiler": cxx,
        "source": source,
        "cached_binary": str(_BIN_CACHE) if (_BIN_CACHE and _BIN_CACHE.is_file()) else None,
        "last_compile_error": _LAST_COMPILE_ERROR,
    }
    if error:
        out["error"] = error
    return out


def _default_threads() -> int:
    env_val = os.environ.get("NETX_OMP_EPS_THREADS")
    if env_val:
        try:
            v = int(env_val)
            if v >= 1:
                return min(v, 96)
        except ValueError:
            pass
    ncpu = os.cpu_count() or 4
    return min(64, max(4, ncpu // 4))


def _ensure_binary(timeout: float = 20.0) -> Path | None:
    """Compile and content-hash cache the multi-threaded C++17 SIMD EPS binary on demand."""
    global _BIN_CACHE, _LAST_COMPILE_ERROR
    cxx, source, resolve_err = _resolve_cxx_compiler()
    if not cxx:
        _LAST_COMPILE_ERROR = resolve_err or "no executable C++17 compiler (c++/g++/clang++) found on PATH"
        return None
    cached_for_cxx = _BIN_CACHE_BY_CXX.get(cxx)
    if cached_for_cxx is not None and cached_for_cxx.is_file():
        _BIN_CACHE = cached_for_cxx
        return cached_for_cxx
    if cxx in _FAILED_COMPILERS:
        _LAST_COMPILE_ERROR = _FAILED_COMPILERS[cxx]
        return None
    src_sha = hashlib.sha256(_CPP_SOURCE.encode()).hexdigest()[:16]
    base_dir = (cache_root() or (Path(tempfile.gettempdir()) / "netx-omp-eps")) / "bin"
    try:
        base_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _LAST_COMPILE_ERROR = f"cannot create cache dir {base_dir}: {exc}"
        return None
    if source == "NETX_CXX":
        cxx_tag = hashlib.sha256(cxx.encode()).hexdigest()[:8]
        bin_path = base_dir / f"aig_omp_eps_{src_sha}_{cxx_tag}"
    else:
        bin_path = base_dir / f"aig_omp_eps_{src_sha}"
    if bin_path.is_file() and os.access(bin_path, os.X_OK):
        _BIN_CACHE_BY_CXX[cxx] = bin_path
        _BIN_CACHE = bin_path
        _LAST_COMPILE_ERROR = None
        return bin_path

    tmp_cpp = base_dir / f".aig_omp_eps_{src_sha}_{uuid.uuid4().hex}.cpp"
    tmp_bin = base_dir / f".aig_omp_eps_{src_sha}_{uuid.uuid4().hex}.bin"
    try:
        tmp_cpp.write_text(_CPP_SOURCE)
        attempts = [
            [cxx, "-O3", "-std=c++17", "-pthread", "-march=native", str(tmp_cpp), "-o", str(tmp_bin)],
            [cxx, "-O3", "-std=c++17", "-pthread", str(tmp_cpp), "-o", str(tmp_bin)],
        ]
        last_err = ""
        built = False
        for cmd in attempts:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=max(5.0, timeout))
            if res.returncode == 0 and tmp_bin.is_file():
                built = True
                break
            err_tail = (res.stderr or res.stdout).strip().replace("\n", " | ")[-300:]
            last_err = f"{' '.join(cmd[:5])} failed (rc={res.returncode}): {err_tail}"
        if not built:
            err_msg = last_err or f"{cxx} failed to compile SIMD EPS binary"
            _FAILED_COMPILERS[cxx] = err_msg
            _LAST_COMPILE_ERROR = err_msg
            return None
        os.chmod(tmp_bin, 0o755)
        os.replace(tmp_bin, bin_path)
        _BIN_CACHE_BY_CXX[cxx] = bin_path
        _BIN_CACHE = bin_path
        _LAST_COMPILE_ERROR = None
        return bin_path
    except (OSError, subprocess.SubprocessError) as exc:
        err_msg = f"{cxx} compilation error: {exc}"
        _FAILED_COMPILERS[cxx] = err_msg
        _LAST_COMPILE_ERROR = err_msg
        return None
    finally:
        tmp_cpp.unlink(missing_ok=True)
        if tmp_bin.exists():
            tmp_bin.unlink(missing_ok=True)


def _decode_and_confirm_cex(orig: Netlist, cand: Netlist, pattern: int) -> tuple[dict[str, int], list[str]] | None:
    """Decode bit-packed pattern index into PI word dict and independently confirm mismatch."""
    cex: dict[str, int] = {}
    pos = 0
    for w in orig.in_words:
        cex[w.name] = (pattern >> pos) & ((1 << w.width) - 1)
        pos += w.width
    o_vals: dict[int, int] = {}
    c_vals: dict[int, int] = {}
    cand_in = {w.name: w for w in cand.in_words}
    for w in orig.in_words:
        v = cex[w.name]
        cw = cand_in[w.name]
        for i, (ob, cb) in enumerate(zip(w.bits, cw.bits)):
            bit = (v >> i) & 1
            o_vals[ob] = bit
            c_vals[cb] = bit
    import numpy as np

    o_sim = simulate(orig, {b: np.array([v], dtype=np.uint64) for b, v in o_vals.items()}, 1)
    c_sim = simulate(cand, {b: np.array([v], dtype=np.uint64) for b, v in c_vals.items()}, 1)
    cand_out = {w.name: w for w in cand.out_words}
    failing: list[str] = []
    for w in orig.out_words:
        cw = cand_out[w.name]
        for bo, bc in zip(w.bits, cw.bits):
            if (int(o_sim[bo][0]) & 1) != (int(c_sim[bc][0]) & 1):
                failing.append(w.name)
                break
    if not failing:
        return None
    return cex, failing


def omp_eps_prove_pair(
    orig: Netlist,
    cand: Netlist,
    timeout: float,
    *,
    max_bits: int = OMP_EPS_MAX_BITS,
    threads: int | None = None,
    workdir: Path | None = None,
    cancel_event=None,
) -> dict:
    """Exhaustively prove/refute `orig == cand` over all `2^I` inputs (`1 <= I <= max_bits <= 32`)."""
    started = time.monotonic()
    n_pi = sum(w.width for w in orig.in_words)
    eff_max = min(int(max_bits), OMP_EPS_MAX_BITS)
    if n_pi <= 0 or n_pi > eff_max:
        return {
            "status": "unknown",
            "method": "omp-simd-exhaustive-aig-miter",
            "reason": f"PI bit count {n_pi} outside supported 1..{eff_max}",
            "seconds": time.monotonic() - started,
        }
    if timeout <= 0.5:
        return {
            "status": "unknown",
            "method": "omp-simd-exhaustive-aig-miter",
            "reason": "insufficient budget for OMP EPS",
            "seconds": time.monotonic() - started,
        }
    cand_in = {w.name: w for w in cand.in_words}
    cand_out = {w.name: w for w in cand.out_words}
    if any(w.name not in cand_in or cand_in[w.name].width != w.width for w in orig.in_words):
        return {
            "status": "unknown",
            "method": "omp-simd-exhaustive-aig-miter",
            "reason": "PI interface mismatch",
            "seconds": time.monotonic() - started,
        }
    if any(w.name not in cand_out or cand_out[w.name].width != w.width for w in orig.out_words):
        return {
            "status": "unknown",
            "method": "omp-simd-exhaustive-aig-miter",
            "reason": "PO interface mismatch",
            "seconds": time.monotonic() - started,
        }
    if cancel_event is not None and cancel_event.is_set():
        return {"status": "unknown", "method": "omp-simd-exhaustive-aig-miter", "reason": "cancelled", "seconds": 0.0}

    bin_path = _ensure_binary(timeout=min(timeout * 0.4, 20.0))
    if bin_path is None:
        detail = _LAST_COMPILE_ERROR or "C++17 compiler unavailable"
        return {
            "status": "unknown",
            "method": "omp-simd-exhaustive-aig-miter",
            "reason": f"C++17 SIMD EPS toolchain unavailable: {detail}",
            "seconds": time.monotonic() - started,
        }

    rem_after_build = timeout - (time.monotonic() - started)
    if rem_after_build <= 0.25:
        return {
            "status": "unknown",
            "method": "omp-simd-exhaustive-aig-miter",
            "reason": "OMP EPS deadline after build",
            "seconds": time.monotonic() - started,
        }

    n_threads = int(threads) if threads and threads > 0 else _default_threads()
    if n_pi <= 16:
        n_threads = min(n_threads, 4)
    aligned_c_ins = [cand_in[w.name] for w in orig.in_words]
    aligned_c_outs = [cand_out[w.name] for w in orig.out_words]

    with tempfile.TemporaryDirectory(prefix="netx-ompeps-", dir=str(workdir) if workdir else None) as td:
        root = Path(td)
        oa = root / "orig.aig"
        ca = root / "cand.aig"
        try:
            sca.write_named_aig(orig, orig.in_words, orig.out_words, oa)
            sca.write_named_aig(cand, aligned_c_ins, aligned_c_outs, ca)
        except (OSError, ValueError) as exc:
            return {
                "status": "unknown",
                "method": "omp-simd-exhaustive-aig-miter",
                "reason": f"AIG write failed: {exc}",
                "seconds": time.monotonic() - started,
            }

        run_rem = max(0.2, timeout - (time.monotonic() - started))
        inner_to = max(0.1, run_rem - 0.15)
        try:
            outcome, rc, out, err = run_cancellable_cmd(
                [str(bin_path), str(oa), str(ca), f"{inner_to:.3f}", str(n_threads)],
                timeout=run_rem + 0.5,
                cancel_event=cancel_event,
            )
        except OSError as exc:
            return {
                "status": "unknown",
                "method": "omp-simd-exhaustive-aig-miter",
                "reason": f"OMP EPS launch failed: {exc}",
                "seconds": time.monotonic() - started,
            }

    elapsed = time.monotonic() - started
    if outcome != "ok" or rc != 0:
        return {
            "status": "unknown",
            "method": "omp-simd-exhaustive-aig-miter",
            "reason": "cancelled" if outcome == "cancelled" else f"OMP EPS {outcome} (rc={rc}): {(err or out)[-200:]}",
            "seconds": elapsed,
        }
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not lines:
        return {
            "status": "unknown",
            "method": "omp-simd-exhaustive-aig-miter",
            "reason": "empty OMP EPS output",
            "seconds": elapsed,
        }
    try:
        data = json.loads(lines[-1])
    except ValueError:
        return {
            "status": "unknown",
            "method": "omp-simd-exhaustive-aig-miter",
            "reason": f"malformed OMP EPS output: {lines[-1][:120]}",
            "seconds": elapsed,
        }

    st = data.get("status")
    if st == "proved" and int(data.get("patterns", 0)) == (1 << n_pi):
        return {
            "status": "proved",
            "method": f"omp-simd-exhaustive-aig-miter({n_pi}b,{data.get('threads', n_threads)}t)",
            "planned_patterns": 1 << n_pi,
            "covered_patterns": 1 << n_pi,
            "threads": data.get("threads", n_threads),
            "seconds": elapsed,
        }
    if st == "refuted" and isinstance(data.get("pattern"), int):
        confirmed = _decode_and_confirm_cex(orig, cand, int(data["pattern"]))
        if confirmed is not None:
            cex, failing = confirmed
            return {
                "status": "refuted",
                "method": f"omp-simd-exhaustive-aig-miter({n_pi}b,{data.get('threads', n_threads)}t)",
                "counterexample": cex,
                "failing_outputs": failing,
                "seconds": elapsed,
            }
        return {
            "status": "unknown",
            "method": "omp-simd-exhaustive-aig-miter",
            "reason": "OMP EPS counterexample failed independent Python replay",
            "seconds": elapsed,
        }
    return {
        "status": "unknown",
        "method": "omp-simd-exhaustive-aig-miter",
        "covered_patterns": int(data.get("covered", 0)),
        "planned_patterns": 1 << n_pi,
        "reason": str(data.get("reason") or st or "OMP EPS undecided"),
        "seconds": elapsed,
    }
