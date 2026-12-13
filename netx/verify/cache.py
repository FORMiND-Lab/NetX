"""Content-addressed immutable verification cache (original AIG, cost, proved certs, CEX bank).

Soundness invariants:
1. Every cache key binds exact content SHA-256 digests + implementation + toolchain fingerprint.
2. Certificate cache stores ONLY `proved` equivalences — never `unknown`, `timeout`, or `refuted`.
3. CEX regression bank entries are untrusted seeds replayed directly on exact graphs; a replay
   mismatch refutes only when confirmed on the actual graphs.
4. All disk writes are atomic (write temp + os.replace) so concurrent/killed workers cannot
   corrupt cached artifacts.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import uuid
from pathlib import Path

from netx.domain.identity import digest, implementation_id


def _tool_stamp() -> str:
    """Compact fingerprint of configured Yosys/ABC/Arisca binaries (Layer-2 safe)."""
    from .cec import ABC, YOSYS
    from .arith import binary

    items = {}
    for name, configured in (("yosys", YOSYS), ("abc", ABC)):
        found = shutil.which(configured) or (configured if Path(configured).is_file() else None)
        if found and Path(found).is_file():
            st = Path(found).stat()
            items[name] = [str(Path(found).resolve()), st.st_size, int(st.st_mtime_ns)]
        else:
            items[name] = None
    for name in ("arisca", "amulet"):
        found = binary(name)
        if found and found.is_file():
            st = found.stat()
            items[name] = [str(found.resolve()), st.st_size, int(st.st_mtime_ns)]
        else:
            items[name] = None
    return digest({"impl": implementation_id(), "tools": items})


def cache_root() -> Path | None:
    raw = os.environ.get("NETX_VERIFY_CACHE_DIR")
    if not raw:
        return None
    root = Path(raw)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return root


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _aig_cache_key(namespace: str, key_payload: dict) -> str:
    return digest({
        "namespace": namespace,
        "payload": key_payload,
        "stamp": _tool_stamp(),
    })


def load_cached_aig(namespace: str, key_payload: dict, dest: Path, *, cache_dir: Path | None = None) -> bool:
    """Copy a tool-stamped, SHA-256-verified cached binary AIG into `dest`."""
    root = Path(cache_dir) if cache_dir is not None else cache_root()
    if root is None:
        return False
    key = _aig_cache_key(namespace, key_payload)
    aig_file = root / namespace / f"{key}.aig"
    meta_file = root / namespace / f"{key}.json"
    if not (aig_file.is_file() and meta_file.is_file()):
        return False
    try:
        meta = json.loads(meta_file.read_text())
        data = aig_file.read_bytes()
        if hashlib.sha256(data).hexdigest() != meta.get("aig_sha256"):
            return False
        dest.write_bytes(data)
        return True
    except (OSError, ValueError, KeyError):
        return False


def store_cached_aig(
    namespace: str,
    key_payload: dict,
    data: bytes,
    extra_meta: dict | None = None,
    *,
    cache_dir: Path | None = None,
) -> None:
    """Atomically store a tool-stamped binary AIG and its SHA-256 metadata sidecar."""
    root = Path(cache_dir) if cache_dir is not None else cache_root()
    if root is None or not data:
        return
    try:
        key = _aig_cache_key(namespace, key_payload)
        aig_sha = hashlib.sha256(data).hexdigest()
        meta = {"aig_sha256": aig_sha}
        if extra_meta:
            meta.update(extra_meta)
        _atomic_write(root / namespace / f"{key}.aig", data)
        _atomic_write(
            root / namespace / f"{key}.json",
            json.dumps(meta, sort_keys=True).encode(),
        )
    except OSError:
        pass


def _orig_aig_payload(source_sha256: str, top: str, normalized_sha: str) -> dict:
    return {
        "kind": "lowered-original-aig.v2",
        "source_sha256": source_sha256,
        "top": top,
        "normalized_sha": normalized_sha,
    }


def load_cached_original_aig(
    source_sha256: str,
    top: str,
    normalized_sha: str,
    dest: Path,
    *,
    cache_dir: Path | None = None,
) -> bool:
    """Copy a previously validated lowered original AIG into `dest` if hash-intact."""
    return load_cached_aig(
        "orig_aig",
        _orig_aig_payload(source_sha256, top, normalized_sha),
        dest,
        cache_dir=cache_dir,
    )


def store_cached_original_aig(
    source_sha256: str,
    top: str,
    normalized_sha: str,
    src: Path,
    *,
    cache_dir: Path | None = None,
) -> None:
    if not src.is_file():
        return
    try:
        data = src.read_bytes()
    except OSError:
        return
    store_cached_aig(
        "orig_aig",
        _orig_aig_payload(source_sha256, top, normalized_sha),
        data,
        {"source_sha256": source_sha256, "top": top},
        cache_dir=cache_dir,
    )


def load_cached_word_json(
    rtl_sha256: str,
    top: str,
    *,
    cache_dir: Path | None = None,
) -> dict | None:
    """Load a tool-stamped, SHA-256-verified validated Stage-1 word-level module JSON."""
    root = Path(cache_dir) if cache_dir is not None else cache_root()
    if root is None or not rtl_sha256:
        return None
    key = digest({
        "kind": "closed-word-json.v1",
        "rtl_sha256": rtl_sha256,
        "top": top,
        "stamp": _tool_stamp(),
    })
    gz_file = root / "word_json" / f"{key}.json.gz"
    meta_file = root / "word_json" / f"{key}.meta.json"
    if not (gz_file.is_file() and meta_file.is_file()):
        return None
    try:
        meta = json.loads(meta_file.read_text())
        if meta.get("rtl_sha256") != rtl_sha256 or meta.get("top") != top:
            return None
        raw_gz = gz_file.read_bytes()
        if hashlib.sha256(raw_gz).hexdigest() != meta.get("gz_sha256"):
            return None
        mod = json.loads(gzip.decompress(raw_gz))
        return mod if isinstance(mod, dict) else None
    except (OSError, ValueError, KeyError, EOFError):
        return None


def store_cached_word_json(
    rtl_sha256: str,
    top: str,
    mod: dict,
    *,
    cache_dir: Path | None = None,
) -> None:
    """Atomically store a validated Stage-1 word-level module JSON with SHA-256 metadata."""
    root = Path(cache_dir) if cache_dir is not None else cache_root()
    if root is None or not rtl_sha256 or not isinstance(mod, dict):
        return
    try:
        key = digest({
            "kind": "closed-word-json.v1",
            "rtl_sha256": rtl_sha256,
            "top": top,
            "stamp": _tool_stamp(),
        })
        raw_gz = gzip.compress(json.dumps(mod, separators=(",", ":")).encode("utf-8"), compresslevel=1)
        meta = {
            "rtl_sha256": rtl_sha256,
            "top": top,
            "gz_sha256": hashlib.sha256(raw_gz).hexdigest(),
        }
        _atomic_write(root / "word_json" / f"{key}.json.gz", raw_gz)
        _atomic_write(
            root / "word_json" / f"{key}.meta.json",
            json.dumps(meta, sort_keys=True).encode("utf-8"),
        )
    except (OSError, TypeError, ValueError):
        pass


def load_cached_source_cost(source_sha256: str, parser_version: str) -> dict | None:
    root = cache_root()
    if root is None:
        return None
    key = digest({"kind": "source-cost.v1", "sha": source_sha256, "parser": parser_version})
    path = root / "source_cost" / f"{key}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
        if data.get("source_sha256") == source_sha256 and isinstance(data.get("audit"), dict):
            return data["audit"]
    except (OSError, ValueError):
        pass
    return None


def store_cached_source_cost(source_sha256: str, parser_version: str, audit: dict) -> None:
    root = cache_root()
    if root is None:
        return
    try:
        key = digest({"kind": "source-cost.v1", "sha": source_sha256, "parser": parser_version})
        # Omit huge per-operation lists from cached original cost audit (gate_reduction needs modules + cost_by_operator + cost + top)
        compact = {k: v for k, v in audit.items() if k != "operations"}
        _atomic_write(
            root / "source_cost" / f"{key}.json",
            json.dumps({"source_sha256": source_sha256, "audit": compact}).encode(),
        )
    except OSError:
        pass


def _orig_telemetry_key(orig_fingerprint: str, n_patterns: int, seed: int, legal: dict | None) -> str:
    return digest({
        "kind": "orig-telemetry.v2",
        "orig": orig_fingerprint,
        "n_patterns": int(n_patterns),
        "seed": int(seed),
        "legal": legal or {},
        "stamp": _tool_stamp(),
    })


def load_cached_orig_telemetry(orig_fingerprint: str, n_patterns: int, seed: int, legal: dict | None = None):
    """Load persisted `(orig_depths_int32, orig_sim_uint64)` arrays for fast large-netlist telemetry."""
    root = cache_root()
    if root is None or not orig_fingerprint:
        return None
    key = _orig_telemetry_key(orig_fingerprint, n_patterns, seed, legal)
    path = root / "orig_telemetry" / f"{key}.npz"
    if not path.is_file():
        return None
    try:
        import numpy as np
        with np.load(str(path), allow_pickle=False) as z:
            depths = z["depths"].copy()
            sim_mat = z["sim_mat"].copy()
            n_pat = int(z["n_pat"][0])
        return depths, sim_mat, n_pat
    except (OSError, ValueError, KeyError):
        return None


def store_cached_orig_telemetry(
    orig_fingerprint: str, n_patterns: int, seed: int, legal: dict | None,
    depths, sim_mat, n_pat: int,
) -> None:
    """Atomically persist `(orig_depths_int32, orig_sim_uint64)` to cache_root()/orig_telemetry/."""
    root = cache_root()
    if root is None or not orig_fingerprint:
        return
    try:
        import io
        import numpy as np
        key = _orig_telemetry_key(orig_fingerprint, n_patterns, seed, legal)
        buf = io.BytesIO()
        np.savez(
            buf,
            depths=np.asarray(depths, dtype=np.int32),
            sim_mat=np.asarray(sim_mat, dtype=np.uint64),
            n_pat=np.asarray([int(n_pat)], dtype=np.int64),
        )
        _atomic_write(root / "orig_telemetry" / f"{key}.npz", buf.getvalue())
    except (OSError, ValueError):
        pass


def canonical_cone_digest(nl, out_bits: list[int], *, out_labels: list[str] | None = None) -> str:
    """Canonical SHA-256 of the exact Boolean function subgraph rooted at `out_bits`.

    Invariant to arbitrary net ID renumbering in independent lowerings while
    strictly binding PI word names/bit positions, gate kinds, fanin order,
    output bit order, and optional explicit output `(word_name, bit_idx)` labels.
    Used ONLY for proved-certificate caching.
    """
    pi_tag = {}
    for w in nl.in_words:
        for i, b in enumerate(w.bits):
            pi_tag[b] = f"I:{w.name}[{i}]"
    if nl.const0 is not None:
        pi_tag[nl.const0] = "C:0"
    if nl.const1 is not None:
        pi_tag[nl.const1] = "C:1"

    _, cone = nl.fanin_cone(out_bits)
    h = hashlib.sha256()
    node_id: dict[int, int] = {}
    next_id = 1
    # Canonicalize PI tags encountered in deterministic traversal
    for g in cone:
        ins_enc = []
        for b in g.ins:
            if b in pi_tag:
                ins_enc.append(pi_tag[b])
            else:
                ins_enc.append(f"N:{node_id[b]}")
        nid = next_id
        next_id += 1
        node_id[g.out] = nid
        h.update(f"{nid}={g.kind}({','.join(ins_enc)})\n".encode())
    out_enc = [pi_tag[b] if b in pi_tag else f"N:{node_id[b]}" for b in out_bits]
    if out_labels is not None:
        if len(out_labels) != len(out_bits):
            raise ValueError("out_labels length must match out_bits")
        labeled = [f"{lbl}={enc}" for lbl, enc in zip(out_labels, out_enc)]
        h.update(("OUT_LABELED:" + ",".join(labeled)).encode())
    else:
        h.update(("OUT:" + ",".join(out_enc)).encode())
    return h.hexdigest()


def canonical_outputs_digest(nl, ordered_out_words: list) -> str:
    """Canonical SHA-256 binding every `(output_word_name, bit_index)` in explicit order."""
    bits: list[int] = []
    labels: list[str] = []
    for w in ordered_out_words:
        for i, b in enumerate(w.bits):
            bits.append(b)
            labels.append(f"{w.name}[{i}]")
    return canonical_cone_digest(nl, bits, out_labels=labels)


class VerifyStore:
    """SQLite-backed sound cache for proved cone certificates and session CEX bank."""

    def __init__(self, root: Path | None = None):
        self.root = root if root is not None else cache_root()
        self.stamp = _tool_stamp()
        self._db_path = (self.root / "verify_store.sqlite") if self.root is not None else None
        if self._db_path is not None:
            self._init_db()

    def _connect(self):
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        try:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS proved_certs ("
                    "  cert_key TEXT PRIMARY KEY,"
                    "  method TEXT NOT NULL,"
                    "  meta_json TEXT NOT NULL"
                    ")"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS cex_bank ("
                    "  bank_key TEXT NOT NULL,"
                    "  cex_sha TEXT NOT NULL,"
                    "  cex_json TEXT NOT NULL,"
                    "  PRIMARY KEY (bank_key, cex_sha)"
                    ")"
                )
        except sqlite3.Error:
            self._db_path = None

    def cert_key(self, orig_cone_sha: str, cand_cone_sha: str, legal: dict | None = None, scope: str = "po") -> str:
        return digest({
            "kind": "proved-cone-cert.v2",
            "scope": scope,
            "orig": orig_cone_sha,
            "cand": cand_cone_sha,
            "legal": legal or {},
            "stamp": self.stamp,
        })

    def sca_cert_key(
        self,
        cone_sha: str,
        expr_repr: str,
        out_width: int,
        in_widths: dict[str, int],
        signed: list[str] | set[str],
    ) -> str:
        """Content-addressed key for a proved single-side SCA theorem `cone == expr (mod 2^W)`."""
        return digest({
            "kind": "proved-sca-cert.v1",
            "cone": cone_sha,
            "expr": expr_repr,
            "out_width": int(out_width),
            "in_widths": {str(k): int(v) for k, v in sorted(in_widths.items())},
            "signed": sorted({str(s) for s in signed}),
            "stamp": self.stamp,
        })

    def get_proved_cert(self, cert_key: str) -> dict | None:
        if self._db_path is None:
            return None
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT method, meta_json FROM proved_certs WHERE cert_key = ?", (cert_key,)
                ).fetchone()
            if row is None:
                return None
            return {"status": "proved", "method": row[0], "cached": True, **json.loads(row[1])}
        except (sqlite3.Error, ValueError):
            return None

    def put_proved_cert(self, cert_key: str, method: str, meta: dict | None = None) -> None:
        """Store ONLY independently verified `proved` equivalences."""
        if self._db_path is None:
            return
        try:
            payload = json.dumps(meta or {}, sort_keys=True)
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO proved_certs(cert_key, method, meta_json) VALUES (?, ?, ?)",
                    (cert_key, str(method), payload),
                )
        except sqlite3.Error:
            pass

    def _bank_key(self, source_sha256: str, legal: dict | None = None) -> str:
        return digest({"kind": "cex-bank.v1", "source": source_sha256, "legal": legal or {}})

    def load_cex_bank(self, source_sha256: str, legal: dict | None = None, limit: int = 64) -> list[dict[str, int]]:
        if self._db_path is None:
            return []
        bk = self._bank_key(source_sha256, legal)
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT cex_json FROM cex_bank WHERE bank_key = ? LIMIT ?", (bk, limit)
                ).fetchall()
            out = []
            for (raw,) in rows:
                d = json.loads(raw)
                if isinstance(d, dict) and all(isinstance(k, str) and isinstance(v, int) for k, v in d.items()):
                    out.append(d)
            return out
        except (sqlite3.Error, ValueError):
            return []

    def add_cex(self, source_sha256: str, cex: dict[str, int], legal: dict | None = None) -> None:
        if self._db_path is None or not isinstance(cex, dict) or not cex:
            return
        bk = self._bank_key(source_sha256, legal)
        raw = json.dumps({k: int(v) for k, v in sorted(cex.items())}, separators=(",", ":"))
        csha = hashlib.sha256(raw.encode()).hexdigest()
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO cex_bank(bank_key, cex_sha, cex_json) VALUES (?, ?, ?)",
                    (bk, csha, raw),
                )
        except sqlite3.Error:
            pass
