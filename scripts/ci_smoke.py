#!/usr/bin/env python3
"""Public regression & clean-room E2E smoke tests for NetX packaging, setup, and verification.

Usage:
    python scripts/ci_smoke.py --mode unit
    python scripts/ci_smoke.py --mode e2e
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import mock

_EXPECTED_CORE_TOOLS = [
    "audit_batch", "audit_cone", "audit_equiv", "audit_export_gates", "audit_netlist",
    "audit_rtl_cost", "audit_semantic_lift", "audit_trigger_witness", "audit_verify_invariant",
    "audit_verify_invariants", "cancel_job", "check_rtl", "check_rtl_rewrite",
    "inspect_evidence", "open_target", "poll_job", "recover_rtl",
]


def _mcp_result(raw) -> dict:
    if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[1], dict):
        return raw[1]
    blocks = raw[0] if isinstance(raw, tuple) else raw
    return json.loads(blocks[0].text)


def _write_gate_level_adder4(path: Path) -> None:
    """Write a self-contained 4-bit 3-operand combinational primitive-gate netlist (40 gates).

    Computes `y = a + b + c` (5-bit sum of three 4-bit inputs a, b, c — wait: 6-bit sum `y[5:0]`):
      Stage 1: 4 full adders (CSA) -> sum s[3:0], carry k[3:0] (20 gates)
      Stage 2: 5-bit ripple adder of {0, s[3:0]} + {k[3:0], 0} -> y[5:0] (20 gates)
    Total = 40 primitive gates -> compact RTL `assign y = a + b + c;` has operator cost 2 (95% reduction).
    """
    lines = [
        "module top(a, b, c, y);",
        "  input [3:0] a, b, c;",
        "  output [5:0] y;",
        "  wire [3:0] s, k;",
        "  wire [4:0] r;",
    ]
    gid = 0

    def gate(kind: str, out: str, *ins: str) -> None:
        nonlocal gid
        lines.append(f"  {kind} g{gid}({out}, {', '.join(ins)});")
        gid += 1

    # Stage 1: 4 full adders for a[i] + b[i] + c[i] -> (k[i], s[i])
    for i in range(4):
        lines.append(f"  wire t1_{i}, t2_{i}, t3_{i};")
        gate("xor", f"t1_{i}", f"a[{i}]", f"b[{i}]")
        gate("xor", f"s[{i}]", f"t1_{i}", f"c[{i}]")
        gate("and", f"t2_{i}", f"a[{i}]", f"b[{i}]")
        gate("and", f"t3_{i}", f"t1_{i}", f"c[{i}]")
        gate("or", f"k[{i}]", f"t2_{i}", f"t3_{i}")

    # Stage 2: y = {2'b0, s[3:0]} + {1'b0, k[3:0], 1'b0}
    lines.append("  buf g_y0(y[0], s[0]);")
    # bit 1: half adder s[1] + k[0]
    gate("xor", "y[1]", "s[1]", "k[0]")
    gate("and", "r[1]", "s[1]", "k[0]")
    # bits 2..3: full adder s[i] + k[i-1] + r[i-1]
    for i in (2, 3):
        lines.append(f"  wire u1_{i}, u2_{i}, u3_{i};")
        gate("xor", f"u1_{i}", f"s[{i}]", f"k[{i-1}]")
        gate("xor", f"y[{i}]", f"u1_{i}", f"r[{i-1}]")
        gate("and", f"u2_{i}", f"s[{i}]", f"k[{i-1}]")
        gate("and", f"u3_{i}", f"u1_{i}", f"r[{i-1}]")
        gate("or", f"r[{i}]", f"u2_{i}", f"u3_{i}")
    # bit 4: half adder k[3] + r[3] -> (y[5], y[4])
    gate("xor", "y[4]", "k[3]", "r[3]")
    gate("and", "y[5]", "k[3]", "r[3]")
    lines.append("endmodule")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_skill_sync() -> None:
    repo = Path(__file__).resolve().parents[1]
    pairs = [
        (repo / "skills" / "netx" / "SKILL.md", repo / "netx" / "skills" / "netx" / "SKILL.md"),
        (
            repo / "skills" / "netx" / "references" / "strategy-guide.md",
            repo / "netx" / "skills" / "netx" / "references" / "strategy-guide.md",
        ),
        (
            repo / "skills" / "netx" / "references" / "sequential-guide.md",
            repo / "netx" / "skills" / "netx" / "references" / "sequential-guide.md",
        ),
    ]
    for a, b in pairs:
        assert a.is_file() and b.is_file(), f"missing skill pair: {a}, {b}"
        assert a.read_bytes() == b.read_bytes(), f"skill files drifted: {a} != {b}"
    print("[PASS] skill_sync")


def test_setup_conflict_preserves_custom_skill() -> None:
    from netx import cli
    from netx.server import setup_agent

    with tempfile.TemporaryDirectory(prefix="netx-ci-setup-") as tmp:
        fake_home = Path(tmp) / "home"
        codex_dir = fake_home / ".codex"
        codex_dir.mkdir(parents=True)
        cfg_path = codex_dir / "config.toml"
        original_cfg = '[mcp_servers.netx]\ncommand = "/custom/netx"\n'
        cfg_path.write_text(original_cfg, encoding="utf-8")

        custom_skill = fake_home / ".agents" / "skills" / "netx"
        custom_skill.mkdir(parents=True)
        (custom_skill / "SKILL.md").write_text("# My custom skill\n", encoding="utf-8")
        (custom_skill / "notes.md").write_text("do not delete me\n", encoding="utf-8")

        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}), mock.patch.object(
            setup_agent, "_is_editable_checkout", return_value=False
        ):
            buf = io.StringIO()
            with mock.patch.object(sys, "stdout", buf):
                rc = cli.main(["setup", "--agent", "codex", "--install"])
            assert rc == 1, f"expected conflict exit code 1, got {rc}: {buf.getvalue()}"
            assert cfg_path.read_text(encoding="utf-8") == original_cfg
            assert (custom_skill / "SKILL.md").read_text(encoding="utf-8") == "# My custom skill\n"
            assert (custom_skill / "notes.md").read_text(encoding="utf-8") == "do not delete me\n"
            assert not (codex_dir / "config.toml.bak").exists()

            # Multi-agent --agent all must NOT partially write claude when codex conflicts
            buf2 = io.StringIO()
            with mock.patch.object(sys, "stdout", buf2):
                rc2 = cli.main(["setup", "--agent", "all", "--install"])
            assert rc2 == 1, f"expected conflict exit code 1 for --agent all, got {rc2}"
            assert not (fake_home / ".claude.json").exists()
            assert not (fake_home / ".claude" / "skills" / "netx").exists()

        # Remove unmanaged MCP config conflict, keep custom skill -> still refuses without --force
        cfg_path.unlink()
        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}), mock.patch.object(
            setup_agent, "_is_editable_checkout", return_value=False
        ):
            buf3 = io.StringIO()
            with mock.patch.object(sys, "stdout", buf3):
                rc3 = cli.main(["setup", "--agent", "codex", "--install"])
            assert rc3 == 1, f"expected custom skill conflict without --force, got {rc3}"
            assert not cfg_path.exists(), "MCP config must not be written when custom skill conflicts"
            assert (custom_skill / "notes.md").read_text(encoding="utf-8") == "do not delete me\n"

            # With --force: backs up custom skill and installs NetX managed skill + config
            buf4 = io.StringIO()
            with mock.patch.object(sys, "stdout", buf4):
                rc4 = cli.main(["setup", "--agent", "codex", "--install", "--force"])
            assert rc4 == 0, f"expected --force to succeed, got {rc4}: {buf4.getvalue()}"
            out4 = json.loads(buf4.getvalue())
            assert out4["installed"] is True
            backups = list((fake_home / ".agents" / "skills").glob("netx.bak.*"))
            assert len(backups) == 1, f"expected 1 skill backup dir, found {backups}"
            assert (backups[0] / "notes.md").read_text(encoding="utf-8") == "do not delete me\n"
            assert (custom_skill / setup_agent.SKILL_MARKER_NAME).is_file()

            # Idempotent re-run on NetX-managed copy succeeds without --force
            buf5 = io.StringIO()
            with mock.patch.object(sys, "stdout", buf5):
                rc5 = cli.main(["setup", "--agent", "codex", "--install"])
            assert rc5 == 0, f"expected idempotent re-run to succeed, got {rc5}: {buf5.getvalue()}"

            # Editing installed skill protects it from silent overwrite during `netx update` refresh
            (custom_skill / "SKILL.md").write_text("# User modified\n", encoding="utf-8")
            refreshed = setup_agent.refresh_installed_skills()
            assert any(r["action"] == "skipped-custom" for r in refreshed), refreshed
            assert (custom_skill / "SKILL.md").read_text(encoding="utf-8") == "# User modified\n"

        # DSH unmanaged cordis.patch.yml conflict preserves existing DSH skill untouched
        dsh_home = fake_home / ".dsh"
        dsh_prof = dsh_home / "profiles" / "desktop"
        dsh_prof.mkdir(parents=True)
        dsh_cfg = dsh_prof / "cordis.patch.yml"
        dsh_orig = "- insert:\n  - id: mcp-netx\n"
        dsh_cfg.write_text(dsh_orig, encoding="utf-8")
        dsh_skill = dsh_home / "skills" / "netx"
        dsh_skill.mkdir(parents=True)
        (dsh_skill / "SKILL.md").write_text("# Custom DSH skill\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}), mock.patch.object(
            setup_agent, "_is_editable_checkout", return_value=False
        ):
            buf6 = io.StringIO()
            with mock.patch.object(sys, "stdout", buf6):
                rc6 = cli.main(["setup", "--agent", "dsh", "--install"])
            assert rc6 == 1, f"expected DSH conflict exit 1, got {rc6}"
            assert dsh_cfg.read_text(encoding="utf-8") == dsh_orig
            assert (dsh_skill / "SKILL.md").read_text(encoding="utf-8") == "# Custom DSH skill\n"

    print("[PASS] setup_conflict_preserves_custom_skill")


def test_setup_fails_nonzero_when_required_eda_install_fails() -> None:
    from netx import cli
    from netx.application import tool_installer
    from netx.server import setup_agent

    with tempfile.TemporaryDirectory(prefix="netx-ci-eda-fail-") as tmp:
        fake_home = Path(tmp) / "home"
        fake_home.mkdir(parents=True)
        fake_tool_res = {
            "status": "incomplete",
            "ready": False,
            "prefix": str(fake_home / ".local"),
            "actions": {"oss_cad_suite": {"status": "failed", "reason": "simulated network failure"}},
            "missing_required": ["yosys", "yosys-abc"],
            "missing_optional": ["arisca", "bitwuzla"],
            "binaries": {},
        }
        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}), mock.patch.object(
            cli, "install_eda_tools", return_value=fake_tool_res
        ):
            buf = io.StringIO()
            with mock.patch.object(sys, "stdout", buf):
                rc = cli.main(["setup", "--agent", "codex", "--install", "--install-tools"])
            assert rc == 1, f"expected non-zero exit when required EDA install fails, got {rc}"
            payload = json.loads(buf.getvalue())
            assert payload["ready"] is False
            assert payload["installed"] is False
            assert "yosys" in payload["missing_required"]
            assert not (fake_home / ".codex" / "config.toml").exists(), "config must not be written on EDA install failure"
            assert not (fake_home / ".agents" / "skills" / "netx").exists(), "skill must not be written on EDA install failure"

        # Interactive wizard must also exit 1 and skip agent writes when required EDA install fails
        fake_diag = {
            "ready": False,
            "workspace": str(fake_home / ".cache" / "netx" / "workspace"),
            "missing_required": ["yosys", "yosys-abc"],
            "binaries": {
                "yosys": {"available": False, "required": True, "path": None},
                "yosys-abc": {"available": False, "required": True, "path": None},
                "bitwuzla": {"available": False, "required": False, "path": None},
                "arisca": {"available": False, "required": False, "path": None},
            },
        }
        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}), mock.patch.object(
            setup_agent, "diagnose_environment", return_value=fake_diag
        ), mock.patch.object(
            tool_installer, "install_eda_tools", return_value=fake_tool_res
        ), mock.patch("builtins.input", return_value="y"):
            rc_int = setup_agent.run_interactive_setup()
            assert rc_int == 1, f"expected interactive setup exit 1 on EDA failure, got {rc_int}"
            assert not (fake_home / ".codex" / "config.toml").exists()
            assert not (fake_home / ".claude.json").exists()

    print("[PASS] setup_fails_nonzero_when_required_eda_install_fails")


def test_setup_auto_detects_installed_agents() -> None:
    from netx import cli
    from netx.server import setup_agent

    with tempfile.TemporaryDirectory(prefix="netx-ci-autodetect-") as tmp:
        fake_home = Path(tmp) / "home"
        (fake_home / ".codex").mkdir(parents=True)

        # Only Codex is present in fake_home (and PATH cleared so host binaries aren't detected)
        with mock.patch.dict(os.environ, {"HOME": str(fake_home), "PATH": ""}), mock.patch.object(
            setup_agent, "_is_editable_checkout", return_value=False
        ):
            buf = io.StringIO()
            with mock.patch.object(sys, "stdout", buf):
                rc = cli.main(["setup", "--install"])
            assert rc == 0, f"expected auto-detect setup exit 0, got {rc}: {buf.getvalue()}"
            payload = json.loads(buf.getvalue())
            assert payload["agent"] == "codex", payload
            assert payload["detected_agents"] == ["codex"], payload
            assert (fake_home / ".codex" / "config.toml").is_file()
            assert (fake_home / ".agents" / "skills" / "netx" / "SKILL.md").is_file()
            assert not (fake_home / ".claude.json").exists(), "uninstalled claude must not be touched"
            assert not (fake_home / ".dsh").exists(), "uninstalled dsh must not be touched"

        # If no known agent is installed, auto-detect returns generic MCP JSON without writing stray files
        empty_home = Path(tmp) / "empty-home"
        empty_home.mkdir()
        with mock.patch.dict(os.environ, {"HOME": str(empty_home), "PATH": ""}), mock.patch.object(
            setup_agent, "_is_editable_checkout", return_value=False
        ):
            buf2 = io.StringIO()
            with mock.patch.object(sys, "stdout", buf2):
                rc2 = cli.main(["setup", "--install"])
            assert rc2 == 0, f"expected generic fallback exit 0, got {rc2}"
            p2 = json.loads(buf2.getvalue())
            assert p2["agent"] == "generic" and p2["detected_agents"] == [], p2
            assert not (empty_home / ".claude.json").exists()
            assert not (empty_home / ".codex").exists()

    print("[PASS] setup_auto_detects_installed_agents")


def test_no_removed_deps_at_import() -> None:
    """Core modules must import cleanly without removed deps (scipy, z3, egglog, sympy, networkx, anthropic)."""
    blocked = ("scipy", "z3", "egglog", "sympy", "networkx", "anthropic")
    code = (
        "import importlib, sys\n"
        f"blocked = {blocked!r}\n"
        "class _Block:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        root = fullname.split('.')[0]\n"
        "        if root in blocked:\n"
        "            raise ModuleNotFoundError(f'blocked {fullname}')\n"
        "        return None\n"
        "sys.meta_path.insert(0, _Block())\n"
        "for mod in ('netx.cli', 'netx.sat', 'netx.sat.engine', 'netx.sat.learn', "
        "'netx.providers.rtl_artifact', 'netx.providers.rtl_cost', 'netx.providers.recovery', "
        "'netx.application.service', 'netx.server.mcp'):\n"
        "    importlib.import_module(mod)\n"
        "print('IMPORTS_CLEAN_OK')\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0 and "IMPORTS_CLEAN_OK" in proc.stdout, (
        f"clean-deps import failed (rc={proc.returncode}):\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    )
    print("[PASS] no_removed_deps_at_import")


def test_darwin_export_root_prefix_normalization() -> None:
    from netx.application import artifacts

    with mock.patch.object(artifacts.sys, "platform", "darwin"), mock.patch.object(
        artifacts.os, "readlink", side_effect=lambda p: f"private/{Path(p).name}"
    ):
        assert artifacts._normalize_system_root_prefix(Path("/var/folders/ab/T/out")) == Path(
            "/private/var/folders/ab/T/out"
        )
        assert artifacts._normalize_system_root_prefix(Path("/tmp/netx-out")) == Path(
            "/private/tmp/netx-out"
        )
        assert artifacts._normalize_system_root_prefix(Path("/Users/runner/out")) == Path(
            "/Users/runner/out"
        )
    print("[PASS] darwin_export_root_prefix_normalization")


def test_updater_check_only_and_auth_diagnostics() -> None:
    import urllib.error
    from netx.application import updater

    head_sha = "a12b92fd049c3576ae26baa383961cd84f2c851d"
    older_sha = "55f7e0d049c3576ae26baa383961cd84f2c851d"
    tag_obj_sha = "889fb841b771bf73d01b4182f639857bf541a1bb"
    tag_commit_sha = "9902a541eaeac4e5c9205489280fe6ea227ccbec"

    # 1. Annotated tag peeling & semver ordering
    ls_out = (
        f"{head_sha}\tHEAD\n"
        f"{head_sha}\trefs/heads/main\n"
        f"{tag_obj_sha}\trefs/tags/v1.0.0\n"
        f"{tag_commit_sha}\trefs/tags/v1.0.0^{{}}\n"
    )
    parsed_head, parsed_heads, parsed_tags = updater._parse_ls_remote(ls_out)
    assert parsed_head == head_sha
    assert parsed_heads["main"] == head_sha
    assert parsed_tags["v1.0.0"] == tag_commit_sha, f"expected peeled commit SHA, got {parsed_tags}"
    assert updater._semver_key("v1.0.0") > updater._semver_key("v1.0.0-rc1")
    assert updater._semver_key("v1.10.0") > updater._semver_key("v1.2.0")

    def _http_err(code: int, body: str = "Not Found", hdrs: dict | None = None):
        return urllib.error.HTTPError(
            updater.NETX_RELEASES_API,
            code,
            body,
            hdrs or {},
            io.BytesIO(body.encode("utf-8")),
        )

    vcs_on_head = {
        "url": updater.NETX_GITHUB_REPO,
        "vcs": "git",
        "commit_id": head_sha,
        "requested_revision": None,
    }
    git_ok_proc = subprocess.CompletedProcess(["git", "ls-remote"], 0, stdout=ls_out, stderr="")

    # 2. `netx update --check-only` right after installing remote HEAD -> up_to_date (even if GitHub API is 404)
    with mock.patch.object(updater, "detect_install_mode", return_value="uv_tool"), \
         mock.patch.object(updater, "_read_installed_vcs_info", return_value=vcs_on_head), \
         mock.patch.object(updater, "_run", return_value=git_ok_proc), \
         mock.patch.object(updater.urllib.request, "urlopen", side_effect=_http_err(404)):
        res = updater.update_netx(check_only=True)
        assert res["status"] == "up_to_date", res
        assert res["update_available"] is False, res
        assert res["current_commit"] == head_sha[:7], res
        assert res["target_commit"] == head_sha[:7], res
        assert res["target_ref"] == "main", res

    # 3. `netx update --check-only` when installed commit is behind remote HEAD -> update_available
    vcs_behind = dict(vcs_on_head, commit_id=older_sha)
    with mock.patch.object(updater, "detect_install_mode", return_value="uv_tool"), \
         mock.patch.object(updater, "_read_installed_vcs_info", return_value=vcs_behind), \
         mock.patch.object(updater, "_run", return_value=git_ok_proc):
        res_behind = updater.update_netx(check_only=True)
        assert res_behind["status"] == "update_available", res_behind
        assert res_behind["update_available"] is True, res_behind
        assert res_behind["current_commit"] == older_sha[:7], res_behind
        assert res_behind["target_commit"] == head_sha[:7], res_behind

    # 4. `netx update --release --check-only` falls back to authorized Git when anonymous GitHub API returns 404
    clean_env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}
    with mock.patch.dict(os.environ, clean_env, clear=True), \
         mock.patch.object(updater, "detect_install_mode", return_value="uv_tool"), \
         mock.patch.object(updater, "_read_installed_vcs_info", return_value=vcs_on_head), \
         mock.patch.object(updater, "_run", return_value=git_ok_proc), \
         mock.patch.object(updater.urllib.request, "urlopen", side_effect=_http_err(404)):
        res_rel = updater.update_netx(release=True, check_only=True)
        assert res_rel["status"] == "up_to_date", res_rel
        assert res_rel["update_available"] is False, res_rel
        assert res_rel["latest_release_tag"] == "v1.0.0", res_rel
        assert res_rel["tag_source"] == "git", res_rel
        assert res_rel["target_commit"] == tag_commit_sha[:7], res_rel

    # 5. `netx update --release --check-only` reports auth/access error (NOT network error) when API 404 + Git auth fail
    git_auth_fail = subprocess.CompletedProcess(
        ["git", "ls-remote"],
        128,
        stdout="",
        stderr="fatal: could not read Username for 'https://github.com': terminal prompts disabled\n",
    )
    with mock.patch.dict(os.environ, clean_env, clear=True), \
         mock.patch.object(updater, "detect_install_mode", return_value="uv_tool"), \
         mock.patch.object(updater, "_read_installed_vcs_info", return_value=vcs_on_head), \
         mock.patch.object(updater, "_run", return_value=git_auth_fail), \
         mock.patch.object(updater.urllib.request, "urlopen", side_effect=_http_err(404)):
        try:
            updater.update_netx(release=True, check_only=True)
            raise AssertionError("expected auth failure RuntimeError")
        except RuntimeError as exc:
            msg = str(exc)
            assert "authentication" in msg.lower() or "access" in msg.lower(), msg
            assert "404" in msg, msg
            assert "network connectivity" not in msg.lower(), msg

        # Default `netx update --check-only` must also raise instead of false-positive update_available
        try:
            updater.update_netx(check_only=True)
            raise AssertionError("expected auth failure RuntimeError on --check-only")
        except RuntimeError as exc:
            msg2 = str(exc)
            assert "authentication" in msg2.lower() or "access" in msg2.lower(), msg2
            assert "network connectivity" not in msg2.lower(), msg2

    # 6. True network failure (both API URLError and Git DNS failure) -> accurately reports network connectivity error
    git_net_fail = subprocess.CompletedProcess(
        ["git", "ls-remote"],
        128,
        stdout="",
        stderr="fatal: unable to access 'https://github.com/FORMiND-Lab/NetX.git/': Could not resolve host: github.com\n",
    )
    with mock.patch.dict(os.environ, clean_env, clear=True), \
         mock.patch.object(updater, "detect_install_mode", return_value="uv_tool"), \
         mock.patch.object(updater, "_read_installed_vcs_info", return_value=vcs_on_head), \
         mock.patch.object(updater, "_run", return_value=git_net_fail), \
         mock.patch.object(updater.urllib.request, "urlopen", side_effect=urllib.error.URLError("Name or service not known")):
        try:
            updater.update_netx(release=True, check_only=True)
            raise AssertionError("expected network failure RuntimeError")
        except RuntimeError as exc:
            msg3 = str(exc)
            assert "network connectivity" in msg3.lower(), msg3

    # 7. GitHub API HTTP 403 rate limit -> accurately reports rate limit (NOT network error)
    with mock.patch.dict(os.environ, clean_env, clear=True), \
         mock.patch.object(updater, "detect_install_mode", return_value="uv_tool"), \
         mock.patch.object(updater, "_read_installed_vcs_info", return_value=vcs_on_head), \
         mock.patch.object(updater, "_run", return_value=git_net_fail), \
         mock.patch.object(
             updater.urllib.request,
             "urlopen",
             side_effect=_http_err(403, "API rate limit exceeded", {"X-RateLimit-Remaining": "0"}),
         ):
        try:
            updater.update_netx(release=True, check_only=True)
            raise AssertionError("expected rate-limit RuntimeError")
        except RuntimeError as exc:
            msg4 = str(exc)
            assert "rate limit" in msg4.lower(), msg4

    print("[PASS] updater_check_only_and_auth_diagnostics")


def test_macos_bundle_verification() -> None:
    from scripts import build_toolchain_bundle as bundle

    env = {"PATH": "/usr/bin:/bin"}
    with (
        mock.patch.object(bundle, "sys", platform="darwin"),
        mock.patch.object(bundle, "_limit_solver_memory", side_effect=ValueError("invalid RLIMIT_AS")),
    ):
        assert bundle._group_rss_bytes(os.getpgrp()) > 0
        result = bundle._run_verify([sys.executable, "-c", "print('ready')"], env=env)
        assert result.stdout.strip() == "ready"
        sleeper = [sys.executable, "-c", "import time; time.sleep(10)"]
        with mock.patch.object(bundle, "VERIFY_MEMORY_BYTES", 1):
            try:
                bundle._run_verify(sleeper, env=env)
            except MemoryError as exc:
                assert "RSS" in str(exc)
            else:
                raise AssertionError("expected the verification memory guard to fire")
        with mock.patch.object(bundle, "VERIFY_TIMEOUT_SECONDS", 0.1):
            try:
                bundle._run_verify(sleeper, env=env)
            except subprocess.TimeoutExpired as exc:
                assert exc.timeout == 0.1
            else:
                raise AssertionError("expected the verification deadline to fire")
    print("[PASS] macos_bundle_verification")


def test_macos_review_unit_regressions() -> None:
    from netx.api.session import Session
    from netx.application import process as proc_mod
    from netx.application import reverse_portfolio as rp_mod
    from netx.circuit.verilog import parse_verilog_netlist
    from netx.verify import omp_eps, strategy as strat_mod

    # 1. Bug 013: kill_tree survives macOS EPERM from os.killpg and falls back to process.kill()
    killed = {"direct": False, "waited": False}

    class FakeProc:
        pid = 999999

        def kill(self):
            killed["direct"] = True

        def wait(self, timeout=None):
            killed["waited"] = True
            return -9

    with mock.patch.object(proc_mod.psutil, "Process", side_effect=PermissionError(1, "Operation not permitted")), \
         mock.patch.object(proc_mod.os, "killpg", side_effect=PermissionError(1, "Operation not permitted")):
        proc_mod.kill_tree(FakeProc(), own_group=True)
    assert killed["direct"] and killed["waited"], killed

    # 2. Bug 006: _ensure_binary records compiler stderr and surfaces it in omp_eps_prove_pair reason
    prev_cache = omp_eps._BIN_CACHE
    prev_by_cxx = dict(omp_eps._BIN_CACHE_BY_CXX)
    prev_failed = dict(omp_eps._FAILED_COMPILERS)
    prev_err = omp_eps._LAST_COMPILE_ERROR
    try:
        omp_eps._BIN_CACHE = None
        omp_eps._BIN_CACHE_BY_CXX.clear()
        omp_eps._FAILED_COMPILERS.clear()
        omp_eps._LAST_COMPILE_ERROR = None
        fail_res = subprocess.CompletedProcess(["clang++"], 1, stdout="", stderr="clang++: error: simulated compiler failure\n")
        nl = parse_verilog_netlist("module top(a, y); input a; output y; buf g0(y, a); endmodule")
        with mock.patch.object(omp_eps, "_resolve_cxx_compiler", return_value=("/usr/bin/clang++", "PATH", None)), \
             mock.patch.object(omp_eps.subprocess, "run", return_value=fail_res), \
             tempfile.TemporaryDirectory(prefix="netx-omp-fail-") as td, \
             mock.patch.object(omp_eps, "cache_root", return_value=Path(td)):
            r_fail = omp_eps.omp_eps_prove_pair(nl, nl, 5.0)
            assert r_fail["status"] == "unknown", r_fail
            assert "simulated compiler failure" in r_fail["reason"], r_fail
            assert omp_eps.last_compile_error() and "simulated compiler failure" in omp_eps.last_compile_error()
    finally:
        omp_eps._BIN_CACHE = prev_cache
        omp_eps._BIN_CACHE_BY_CXX.clear()
        omp_eps._BIN_CACHE_BY_CXX.update(prev_by_cxx)
        omp_eps._FAILED_COMPILERS.clear()
        omp_eps._FAILED_COMPILERS.update(prev_failed)
        omp_eps._LAST_COMPILE_ERROR = prev_err

    # 3. Bug 005: reverse_portfolio aggregates stage budgets instead of bubbling Stage-1 timeout as outer timeout
    class FakePortfolioApp:
        def call(self, spec):
            op = spec["operation"]
            if op == "recover":
                return {
                    "status": "unknown", "evidence_id": "e1", "seconds": 53.1,
                    "reason": "wall-clock deadline exceeded; state not applied", "result": {},
                }
            if op == "recover_arithmetic":
                return {
                    "status": "unknown", "evidence_id": "e2", "seconds": 17.7,
                    "reason": "ArithmeticLimit: arithmetic deadline", "result": {},
                }
            return {"status": "unknown", "evidence_id": "e3", "seconds": 0.5, "result": {}}

    with mock.patch.object(rp_mod.time, "monotonic", return_value=100.0):
        out = rp_mod.result_for_session(
            FakePortfolioApp(), "sid1", {"target_digest": "d", "files": {}}, "srcsha",
            deadline=188.5, proof_timeout=20.0, source_size=1024,
        )
    assert out["status"] == "unknown", out
    assert "stage budget" in out["reason"] and "wall-clock deadline exceeded" not in out["reason"], out["reason"]
    assert all("operation_budget_seconds" in t for t in out["portfolio"]["strategy_trials"]), out["portfolio"]

    # 4. Bug 004: Session.overview separates source primitive_gates from assign_buffers
    with tempfile.TemporaryDirectory(prefix="netx-ov-") as td:
        vpath = Path(td) / "ov.v"
        vpath.write_text(
            "module top(a, y); input [1:0] a; output [1:0] y; wire n0 = a[0]; wire n1 = a[1]; "
            "wire t; and g0(t, n0, n1); assign y[0] = t; assign y[1] = n0; endmodule\n",
            encoding="utf-8",
        )
        ov = Session(str(vpath)).overview()
        assert ov["gates"] == 5 and ov["primitive_gates"] == 1 and ov["assign_buffers"] == 4, ov

    # 5. Bug 006 telemetry: _execute_split counts fallback local-omp-simd proofs in eps_proved_cases
    nl2 = parse_verilog_netlist(
        "module top(a, y); input [1:0] a; output y; xor g0(y, a[0], a[1]); endmodule"
    )
    with mock.patch.object(strat_mod, "eps_prove_pair", return_value={"status": "unknown", "method": "eps"}), \
         mock.patch.object(strat_mod, "_run_abc_split_batch", return_value={0: ("unknown", ""), 1: ("unknown", "")}), \
         mock.patch.object(
             strat_mod,
             "_prove_local_obligation",
             return_value={"status": "proved", "method": "local-omp-simd-exhaustive-aig-miter(26b,4t)", "seconds": 0.1},
         ):
        sp = strat_mod._execute_split(nl2, nl2, {"controls": ["a[0]"], "max_cases": 2}, 15.0)
    assert sp["status"] == "proved" and sp["proved_cases"] == 2 and sp["eps_proved_cases"] == 2, sp
    assert sp.get("local_proved_methods") == {"local-omp-simd-exhaustive-aig-miter(26b,4t)": 2}, sp

    print("[PASS] macos_review_unit_regressions")


def test_81da624_followup_unit_regressions() -> None:
    from netx.application.service import Investigation
    from netx.application.toolchain import diagnose_environment
    from netx.circuit.netlist import Netlist, Word
    from netx.circuit.verilog import parse_verilog_netlist
    from netx.verify import omp_eps, strategy as strat_mod

    # 1. Step 2: Large >128KB compact() replies preserve inline quality/semantic warnings & cost summary
    big_verilog = "module top(input a, output y);\n" + ("// padding\n" * 15000) + "assign y = a;\nendmodule\n"
    lut_100 = [f"out_{i}" for i in range(100)]
    port_rec = {
        "operation": "recover_portfolio",
        "status": "proved",
        "result": {
            "status": "proved",
            "artifact_status": "proved",
            "proof_input_view": "original input/output interface",
            "original_source_sha256": "abc123",
            "outputs_total": 100,
            "proved_outputs": 100,
            "quality_accepted": False,
            "quality_warning": "Candidate cost 5000 exceeds 30% cap (max 1500).",
            "semantic_warning": "Proved baseline uses truth-table ROM fallback for outputs " + str(lut_100),
            "lookup_table_outputs": lut_100,
            "candidate_verilog": big_verilog,
            "artifact_proof": {"artifact_sha256": "deadbeef"},
            "portfolio": {"selected_strategy": "idioms"},
            "rtl_cost_audit": {
                "candidate_cost": 5000,
                "original_gate_count": 5000,
                "max_allowed_cost": 1500,
                "reduction_pct": 0.0,
                "passes_reduction_threshold": False,
            },
        },
    }
    comp_port = Investigation.compact(port_rec)["result"]
    assert comp_port.get("omitted") is True, comp_port
    assert comp_port.get("quality_accepted") is False, comp_port
    assert "exceeds 30% cap" in comp_port.get("quality_warning", ""), comp_port
    assert "truth-table ROM fallback" in comp_port.get("semantic_warning", ""), comp_port
    assert comp_port.get("lookup_table_output_count") == 100, comp_port
    assert comp_port.get("candidate_cost") == 5000, comp_port
    assert comp_port.get("original_gate_count") == 5000, comp_port
    assert comp_port.get("max_allowed_cost") == 1500, comp_port
    assert comp_port.get("reduction_pct") == 0.0, comp_port
    assert comp_port.get("artifact_sha256") == "deadbeef", comp_port
    assert len(json.dumps(comp_port)) < 16384, len(json.dumps(comp_port))

    idiom_rec = {
        "operation": "recover_idioms",
        "status": "proved",
        "result": {
            "status": "proved",
            "artifact_status": "proved",
            "original_source_sha256": "abc123",
            "outputs_total": 5,
            "proved_outputs": 5,
            "idioms_recovered_count": 5,
            "residual_output_count": 0,
            "abstraction": "complete",
            "proposal_seconds": 0.4,
            "quality_accepted": False,
            "quality_warning": "Candidate cost 900 exceeds 30% cap.",
            "semantic_warning": "Proved baseline uses truth-table ROM fallback for outputs ['y0', 'y1']",
            "lookup_table_outputs": ["y0", "y1"],
            "candidate_verilog": big_verilog,
            "artifact_proof": {"artifact_sha256": "cafebabe"},
            "rtl_cost_audit": {
                "candidate_cost": 900,
                "original_gate_count": 1000,
                "max_allowed_cost": 300,
                "reduction_pct": 10.0,
                "passes_reduction_threshold": False,
            },
        },
    }
    comp_idiom = Investigation.compact(idiom_rec)["result"]
    assert comp_idiom.get("omitted") is True, comp_idiom
    assert comp_idiom.get("quality_accepted") is False, comp_idiom
    assert "exceeds 30% cap" in comp_idiom.get("quality_warning", ""), comp_idiom
    assert comp_idiom.get("lookup_table_output_count") == 2, comp_idiom
    assert comp_idiom.get("lookup_table_outputs") == ["y0", "y1"], comp_idiom
    assert comp_idiom.get("artifact_sha256") == "cafebabe", comp_idiom
    assert comp_idiom.get("reduction_pct") == 10.0, comp_idiom

    # 2. Step 3: skip_whole_omp prevents duplicate 30s OMP call, and 0/32 ABC + >=16 EPS skips later ABC batches
    # Build a 6-bit control + 17-bit data netlist with 64 unique cofactors so batch_size=32 runs 2 batches.
    # For testing skip_whole_omp, construct a lightweight 26-PI netlist with 5000 gates.
    nl_big = Netlist(name="big26")
    pi_bits = [nl_big.new_net(f"x_{i}") for i in range(26)]
    nl_big.pis.extend(pi_bits)
    nl_big.in_words.append(Word("x", pi_bits, True))
    cur = pi_bits[0]
    for gi in range(5000):
        nxt = nl_big.new_net(f"g_{gi}")
        nl_big.add_gate("xor", nxt, (cur, pi_bits[gi % 26]))
        cur = nxt
    nl_big.pos.append(cur)
    nl_big.out_words.append(Word("y", [cur], False))

    omp_calls = {"n": 0}

    def fake_omp(*_a, **_kw):
        omp_calls["n"] += 1
        return {"status": "timeout", "method": "omp-simd-exhaustive", "reason": "simulated timeout"}

    abc_calls = {"n": 0}

    def fake_abc_batch(batch, *_a, **_kw):
        abc_calls["n"] += 1
        return {cid: ("unknown", "") for cid, _, _ in batch}

    # First verify skip_whole_omp=True skips whole-circuit OMP, while adaptive ABC skip runs only 1 batch for 64 cases
    nl_64 = parse_verilog_netlist(
        "module top(c, d, y); input [5:0] c; input [16:0] d; output [5:0] y; "
        "xor g0(y[0], c[0], d[0]); xor g1(y[1], c[1], d[1]); xor g2(y[2], c[2], d[2]); "
        "xor g3(y[3], c[3], d[3]); xor g4(y[4], c[4], d[4]); xor g5(y[5], c[5], d[5]); endmodule"
    )
    with mock.patch.object(omp_eps, "omp_eps_prove_pair", side_effect=fake_omp), \
         mock.patch.object(strat_mod, "eps_prove_pair", return_value={"status": "unknown", "method": "eps"}), \
         mock.patch.object(strat_mod, "_run_abc_split_batch", side_effect=fake_abc_batch), \
         mock.patch.object(
             strat_mod,
             "_prove_local_obligation",
             return_value={"status": "proved", "method": "local-omp-simd-exhaustive-aig-miter(17b,4t)", "seconds": 0.01},
         ):
        # 2a. skip_whole_omp=True must NOT invoke whole-circuit omp_eps_prove_pair
        r_skip = strat_mod.execute_strategy(
            nl_big, nl_big, "", None, None,
            {"schema": "netx.proof_strategy.v1", "split": {"controls": [f"x[{i}]" for i in range(6)], "max_cases": 64}},
            15.0,
            skip_whole_omp=True,
        )
        assert omp_calls["n"] == 0, f"expected 0 whole-circuit OMP calls when skip_whole_omp=True, got {omp_calls['n']}"
        assert r_skip["status"] == "proved", r_skip

        # 2b. Adaptive ABC batch skip on 64-case split with 64 unique cofactors
        abc_calls["n"] = 0
        # Vary each cofactor's hash by making all 6 control bits affect distinct outputs via c[i] ^ d[i]
        # Wait: c_cf cofactors of c[i]^d[i] produce 2^6 = 64 distinct canonical digests!
        r_adapt = strat_mod._execute_split(
            nl_64, nl_64,
            {"controls": [f"c[{i}]" for i in range(6)], "max_cases": 64},
            30.0,
            skip_whole_omp=True,
        )
        assert r_adapt["status"] == "proved" and r_adapt["proved_cases"] == 64, r_adapt
        assert r_adapt["eps_proved_cases"] == 64, r_adapt
        assert r_adapt["abc_batches_run"] == 1 and abc_calls["n"] == 1, (
            f"expected adaptive ABC skip after batch 0 (1 batch), got abc_batches_run={r_adapt['abc_batches_run']}"
        )

    # 3. Step 4: NETX_CXX non-executable regular file fails closed instead of reporting available=True
    with tempfile.TemporaryDirectory(prefix="netx-cxx-perm-") as td:
        non_exec = Path(td) / "not_executable_cxx"
        non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(non_exec, 0o644)
        missing_cxx = Path(td) / "does_not_exist_cxx"

        with mock.patch.dict(os.environ, {"NETX_CXX": str(non_exec)}, clear=False):
            info_ne = omp_eps.diagnose_omp_eps_toolchain()
            assert info_ne["available"] is False, info_ne
            assert info_ne["compiler"] is None, info_ne
            assert info_ne["source"] == "NETX_CXX", info_ne
            assert "not executable" in info_ne.get("error", "").lower(), info_ne
            doc_ne = diagnose_environment()["binaries"]["c++"]
            assert doc_ne["available"] is False and doc_ne["path"] is None, doc_ne
            assert "not executable" in doc_ne.get("error", "").lower(), doc_ne
            assert omp_eps._ensure_binary(2.0) is None
            assert "not executable" in (omp_eps.last_compile_error() or "").lower()

        with mock.patch.dict(os.environ, {"NETX_CXX": str(missing_cxx)}, clear=False):
            info_ms = omp_eps.diagnose_omp_eps_toolchain()
            assert info_ms["available"] is False and info_ms["source"] == "NETX_CXX", info_ms
            assert "does not exist" in info_ms.get("error", "").lower(), info_ms

        os.chmod(non_exec, 0o755)
        with mock.patch.dict(os.environ, {"NETX_CXX": str(non_exec)}, clear=False):
            info_ok = omp_eps.diagnose_omp_eps_toolchain()
            assert info_ok["available"] is True and info_ok["source"] == "NETX_CXX", info_ok
            assert info_ok["compiler"] == str(non_exec.resolve()), info_ok
            assert "error" not in info_ok, info_ok

    print("[PASS] 81da624_followup_unit_regressions")


def test_hyp_cut_frontend_budget_and_shortcircuit() -> None:
    from netx.circuit.verilog import parse_verilog_netlist
    from netx.verify import elaborate as elab_mod, strategy as strat_mod

    # 1. Shared Stage-1/Stage-2 deadline: Stage-1 gets full remaining budget (not 50% cap)
    #    and Stage-2 receives the exact remaining budget within `started + timeout`.
    now_box = {"t": 1000.0}

    def fake_mono() -> float:
        return now_box["t"]

    seen_s1: list[float] = []
    seen_s2: list[float] = []

    def fake_stage1(root, top, timeout, **_kw):
        seen_s1.append(timeout)
        now_box["t"] += 55.0  # simulate hyp Stage-1 taking 55s (> old 45s cap)
        s1 = root / "stage1.json"
        s1.write_text("{}")
        return "-sv -icells", {"ports": {}, "netnames": {}}, s1

    def fake_stage2(_script, _cwd, timeout, **_kw):
        seen_s2.append(timeout)
        return False

    dummy_rtl = "module top(input a, output y); wire [3:0] w; assign w = {4{a}}; assign y = w[0]; endmodule\n"
    with mock.patch.object(elab_mod.time, "monotonic", side_effect=fake_mono), \
         mock.patch.object(elab_mod, "load_cached_aig", return_value=False), \
         mock.patch.object(elab_mod, "_get_cached_stage1_wmod", return_value=None), \
         mock.patch.object(elab_mod, "_elaborate_sanitized_stage1", side_effect=fake_stage1), \
         mock.patch.object(elab_mod, "_run_yosys_stage2", side_effect=fake_stage2):
        elab_mod.elaborate_cut_aiger(dummy_rtl, 90.0, orig_out_names={"y"}, keep_wires=["w"])
        elab_mod.elaborate_word_frontier_gates(dummy_rtl, 90.0, keep_wires=["w"])
        elab_mod.elaborate_named_gates(dummy_rtl, 90.0, keep_src=False)
        elab_mod.elaborate_word_json(dummy_rtl, 90.0, keep_wires=["w"])

    assert len(seen_s1) == 4 and all(89.5 <= t <= 90.0 for t in seen_s1), f"Stage-1 was clipped: {seen_s1}"
    assert len(seen_s2) == 4 and all(34.5 <= t <= 35.0 for t in seen_s2), f"Stage-2 deadline wrong: {seen_s2}"

    # 2. `_execute_cuts` short-circuits on `stage1-yosys: timeout` (0 duplicate fallback calls)
    #    and scales `elab_budget` up to `min(timeout * 0.50, 150.0)` while preserving >=50% solver budget.
    nl_small = parse_verilog_netlist("module top(a, y); input a; output y; buf g0(y, a); endmodule")
    cut_budgets: list[float] = []

    def fake_cut_aiger(_rtl, timeout, **_kw):
        cut_budgets.append(timeout)
        diag = _kw.get("diag")
        if diag is not None:
            diag["stage"] = "stage1-yosys"
            diag["error"] = "timeout"
        return None

    wf_calls = {"n": 0}
    nm_calls = {"n": 0}

    def fail_if_called_wf(*_a, **_kw):
        wf_calls["n"] += 1
        return None

    def fail_if_called_nm(*_a, **_kw):
        nm_calls["n"] += 1
        return None

    cuts = [
        {"name": "c0", "candidate_signal": "square_a"},
        {"name": "c1", "candidate_signal": "square_b"},
    ]
    with mock.patch.object(strat_mod, "elaborate_cut_aiger", side_effect=fake_cut_aiger), \
         mock.patch.object(strat_mod, "elaborate_word_frontier_gates", side_effect=fail_if_called_wf), \
         mock.patch.object(strat_mod, "elaborate_named_gates", side_effect=fail_if_called_nm):
        rep_267 = strat_mod._execute_cuts(nl_small, dummy_rtl, cuts, 267.5)
        rep_400 = strat_mod._execute_cuts(nl_small, dummy_rtl, cuts, 400.0)

    assert wf_calls["n"] == 0 and nm_calls["n"] == 0, (
        f"stage1-yosys timeout must short-circuit fallbacks, got wf={wf_calls['n']} nm={nm_calls['n']}"
    )
    assert rep_267["status"] == "unknown", rep_267
    assert rep_267.get("elaboration_diagnostics") == {
        "stage": "stage1-yosys", "cuts": ["square_a", "square_b"], "error": "timeout",
    }, rep_267
    assert 132.0 <= cut_budgets[0] <= 134.0, f"expected ~133.75s elab_budget for 267.5s, got {cut_budgets[0]}"
    assert 148.0 <= cut_budgets[1] <= 150.0, f"expected <=150.0s elab_budget cap for 400s, got {cut_budgets[1]}"

    print("[PASS] hyp_cut_frontend_budget_and_shortcircuit")


def test_v11_uvx_private_toolchain_and_uninstall() -> None:
    import tarfile
    import netx
    from netx import cli
    from netx.application import tool_installer, toolchain, updater
    from netx.server import setup_agent

    repo = Path(__file__).resolve().parents[1]

    # 1. PyPI package metadata (`netx-eda`, v1.1.0, `netx-eda` CLI entrypoint)
    py_txt = (repo / "pyproject.toml").read_text(encoding="utf-8")
    assert 'name = "netx-eda"' in py_txt, py_txt
    assert f'version = "{netx.__version__}"' in py_txt, py_txt
    assert 'netx-eda = "netx.cli:main"' in py_txt, py_txt

    with tempfile.TemporaryDirectory(prefix="netx-ci-v11-") as tmp:
        root = Path(tmp)
        home = root / "home"
        home.mkdir()

        # 2. Private `~/.netx/toolchain` bundle install + discovery (without touching ~/.local)
        src_tc = root / "bundle-src" / "netx-toolchain"
        (src_tc / "bin").mkdir(parents=True)
        for nm in ("yosys", "yosys-abc", "bitwuzla", "btormc", "iverilog", "vvp", "sby", "arisca"):
            bp = src_tc / "bin" / nm
            bp.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            bp.chmod(0o755)
        bundle_tgz = root / "netx-toolchain-test.tar.gz"
        with tarfile.open(bundle_tgz, "w:gz") as tf:
            tf.add(src_tc, arcname="netx-toolchain")

        env = {"HOME": str(home), "NETX_HOME": str(home / ".netx"), "PATH": "/usr/bin:/bin"}
        with mock.patch.dict(os.environ, env, clear=True):
            res_it = tool_installer.install_eda_tools(bundle=str(bundle_tgz), quiet=True)
            assert res_it["ready"] is True, res_it
            assert (home / ".netx" / "toolchain" / "manifest.json").is_file()
            assert not (home / ".local" / "bin").exists()
            diag = toolchain.diagnose_environment()
            assert diag["ready"] is True and diag["binaries"]["yosys"]["source"] == "bundled", diag
            assert diag["binaries"]["btormc"]["source"] == "bundled", diag
            assert setup_agent._mcp_launch_spec()["env"]["NETX_BTORMC"] == diag["binaries"]["btormc"]["path"]

            # 3. Ephemeral `uvx` env (including `--no-cache`) emits version-pinned `uvx --from netx-eda==<ver> netx-mcp`
            fake_uvx_py = "/tmp/custom-cache/archive-v0/abc123/bin/python"
            with mock.patch.object(setup_agent, "_is_editable_checkout", return_value=False), \
                 mock.patch.object(setup_agent.sys, "executable", fake_uvx_py), \
                 mock.patch.object(setup_agent.shutil, "which", side_effect=lambda n, **_k: "/usr/local/bin/uvx" if n == "uvx" else None):
                spec = setup_agent._mcp_launch_spec()
                assert spec["command"] == "/usr/local/bin/uvx", spec
                assert spec["args"] == ["--from", f"netx-eda=={netx.__version__}", "netx-mcp"], spec

            # Unmanaged non-empty directory (e.g. ~/.local) is never overwritten by install-tools
            user_dir = root / "user-local"
            user_dir.mkdir()
            (user_dir / "keep.txt").write_text("keep\n", encoding="utf-8")
            try:
                tool_installer.install_eda_tools(prefix=user_dir, bundle=str(bundle_tgz), quiet=True)
                raise AssertionError("must refuse to overwrite non-empty unmanaged directory")
            except RuntimeError as exc:
                assert "unmanaged" in str(exc).lower(), exc
            assert (user_dir / "keep.txt").is_file()

            # 4. `setup --dry-run`, `setup --install`, and `uninstall --purge-data` lifecycle
            (home / ".codex").mkdir()
            (home / ".dsh" / "profiles" / "desktop").mkdir(parents=True)
            with mock.patch.object(setup_agent, "_is_editable_checkout", return_value=False):
                buf_dry = io.StringIO()
                with mock.patch.object(sys, "stdout", buf_dry):
                    assert cli.main(["setup", "--agent", "all", "--install", "--dry-run"]) == 0
                assert not (home / ".claude.json").exists()
                assert not (home / ".codex" / "config.toml").exists()

                buf_inst = io.StringIO()
                with mock.patch.object(sys, "stdout", buf_inst):
                    assert cli.main(["setup", "--agent", "all", "--install"]) == 0
                assert (home / ".claude.json").is_file()
                assert (home / ".codex" / "config.toml").is_file()
                assert (home / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml").is_file()
                assert (home / ".claude" / "skills" / "netx" / "SKILL.md").is_file()

                buf_un = io.StringIO()
                with mock.patch.object(sys, "stdout", buf_un):
                    assert cli.main(["uninstall", "--purge-data"]) == 0
                assert "netx" not in json.loads((home / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]
                assert "# >>> netx-mcp >>>" not in (home / ".codex" / "config.toml").read_text(encoding="utf-8")
                assert not (home / ".claude" / "skills" / "netx").exists()
                assert not (home / ".netx" / "toolchain").exists()

    # 5. PyPI updater checks `netx-eda` cleanly
    no_du = {"has_direct_url": False, "url": None, "vcs": None, "commit_id": None, "requested_revision": None}
    with mock.patch.object(updater, "detect_install_mode", return_value="uv_tool"), \
         mock.patch.object(updater, "_read_installed_vcs_info", return_value=no_du), \
         mock.patch.object(updater, "_probe_pypi_latest", return_value=("9.0.0", {"9.0.0"})):
        r_up = updater.update_netx(check_only=True)
        assert r_up["install_source"] == "pypi" and r_up["package"] == "netx-eda" and r_up["update_available"] is True, r_up

    print("[PASS] v11_uvx_private_toolchain_and_uninstall")


def test_btormc_toolchain_upgrade() -> None:
    """An older installation missing only btormc must still install the OSS CAD Suite wrapper."""
    import tarfile
    from netx.application import tool_installer, toolchain

    with tempfile.TemporaryDirectory(prefix="netx-btormc-") as tmp:
        tc = Path(tmp) / ".netx" / "toolchain"
        bins = tc / "bin"
        bins.mkdir(parents=True)
        (tc / "manifest.json").write_text('{"managed_by":"netx"}', encoding="utf-8")
        for name in ("yosys", "yosys-abc", "bitwuzla", "iverilog", "vvp", "sby", "arisca"):
            (bins / name).touch(mode=0o755)

        def download(_url: str, dst: Path) -> str:
            with tarfile.open(dst, "w:gz") as archive:
                archive.add(bins / "yosys", arcname="oss-cad-suite/bin/btormc")
            return hashlib.sha256(dst.read_bytes()).hexdigest()

        assets = [{"name": "oss-cad-suite-linux-x64-test.tgz", "browser_download_url": "https://example.invalid/suite"}]
        with (
            mock.patch.dict(os.environ, {"HOME": tmp, "PATH": "/usr/bin:/bin"}, clear=True),
            mock.patch.object(toolchain, "_search_path", return_value=str(bins)),
            mock.patch.object(tool_installer, "_detect_platform", return_value="linux-x64"),
            mock.patch.object(tool_installer, "_fetch_json", return_value=[{"assets": assets}]),
            mock.patch.object(tool_installer, "_download_file", side_effect=download),
        ):
            assert "btormc" in toolchain.diagnose_environment()["missing_optional"]
            result = tool_installer.install_eda_tools(skip_arisca=True, quiet=True)
            assert result["actions"]["oss_cad_suite"]["status"] == "installed", result
            assert result["binaries"]["btormc"]["source"] == "bundled", result
            assert "../oss-cad-suite/bin/btormc" in (bins / "btormc").read_text(encoding="utf-8")
    print("[PASS] btormc_toolchain_upgrade")


def run_e2e_smoke(netx_bin: str) -> None:
    """Run clean-room CLI + MCP smoke: doctor -> open -> refute -> prove -> export (SHA-256)."""
    with tempfile.TemporaryDirectory(prefix="netx-ci-e2e-") as tmp:
        work = Path(tmp)
        ws = work / "ws"
        orig_v = work / "adder3_4bit_gates.v"
        bad_v = work / "bad.v"
        good_v = work / "good.v"
        export_dir = work / "exported"
        export_dir.mkdir()

        _write_gate_level_adder4(orig_v)
        bad_v.write_text(
            "module top(input [3:0] a, input [3:0] b, input [3:0] c, output [5:0] y);\n"
            "  assign y = a + b - c;\n"
            "endmodule\n",
            encoding="utf-8",
        )
        good_v.write_text(
            "module top(input [3:0] a, input [3:0] b, input [3:0] c, output [5:0] y);\n"
            "  assign y = a + b + c;\n"
            "endmodule\n",
            encoding="utf-8",
        )

        cmd_prefix = [sys.executable, "-m", "netx.cli"] if netx_bin == "python-module" else [netx_bin]

        def run_cli(*args: str) -> dict:
            cmd = [*cmd_prefix, "--workspace", str(ws), *args]
            proc = subprocess.run(cmd, cwd=str(work), capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                raise RuntimeError(f"command failed ({proc.returncode}): {' '.join(cmd)}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            return json.loads(proc.stdout)

        doc = run_cli("doctor")
        assert doc["ready"] is True, doc
        assert doc["binaries"]["btormc"]["available"], doc["binaries"]["btormc"]
        print(f"[PASS] e2e doctor (yosys={doc['binaries']['yosys']['path']}, abc={doc['binaries']['yosys-abc']['path']})")

        opened = run_cli("open", str(orig_v))
        sid = opened["session_id"]
        assert sid, opened
        print(f"[PASS] e2e open (session={sid})")

        # 1. Refute intentionally wrong sign candidate
        refuted = run_cli(
            "call", sid, "check_artifact",
            "--args", json.dumps({"verilog_path": str(bad_v)}),
            "--timeout", "60",
        )
        assert refuted["status"] == "refuted", (
            f"expected refuted, got status={refuted.get('status')!r}, reason={refuted.get('reason')!r}"
        )
        ref_res = refuted["result"]
        assert ref_res.get("fault_localization", {}).get("available") is True, ref_res
        assert ref_res.get("artifact_proof", {}).get("counterexample"), ref_res
        print("[PASS] e2e refute bad candidate (counterexample + fault localization verified)")

        # 2. Prove compact behavioral RTL
        proved = run_cli(
            "call", sid, "check_artifact",
            "--args", json.dumps({"verilog_path": str(good_v)}),
            "--timeout", "60",
        )
        assert proved["status"] == "proved", (
            f"expected proved, got status={proved.get('status')!r}, reason={proved.get('reason')!r}"
        )
        prv_res = proved["result"]
        assert prv_res.get("quality_accepted") is True, prv_res
        audit = prv_res.get("rtl_cost_audit") or {}
        assert audit.get("candidate_cost") == 2, audit
        assert audit.get("reduction_pct", 0) >= 90.0, audit
        ev_id = proved["evidence_id"]
        art_sha = (prv_res.get("artifact_proof") or {}).get("artifact_sha256") or audit.get("candidate_sha256")
        assert art_sha, prv_res
        print(
            f"[PASS] e2e prove (cost {audit.get('original_gate_count')} -> {audit.get('candidate_cost')}, "
            f"-{audit.get('reduction_pct')}%, evidence={ev_id[:12]})"
        )

        # 3. Export verified artifact and check exact SHA-256
        exported = run_cli("export-artifact", sid, ev_id, art_sha, str(export_dir))
        assert exported.get("artifact_sha256") == art_sha, exported
        files_meta = exported.get("files") or {}
        assert "candidate.v" in files_meta, exported
        out_file = export_dir / "candidate.v"
        assert out_file.is_file(), exported
        actual_sha = hashlib.sha256(out_file.read_bytes()).hexdigest()
        assert actual_sha == art_sha, f"SHA-256 mismatch: {actual_sha} != {art_sha}"
        print(f"[PASS] e2e export-artifact (sha256={actual_sha[:16]}...)")

        # 4. Verify MCP server registers core toolset cleanly and runs open -> check_rtl -> export_artifact
        from netx.server.mcp import create_server

        mcp_ws = work / "mcp_ws"
        mcp_export = work / "mcp_out.v"
        srv = create_server(workspace=str(mcp_ws), toolset="core", allow_export_to_path=True)
        tool_names = sorted(t.name for t in asyncio.run(srv.list_tools()))
        assert tool_names == sorted([*_EXPECTED_CORE_TOOLS, "export_artifact"]), tool_names

        async def _run_mcp_flow() -> None:
            op = _mcp_result(await srv.call_tool("open_target", {"path": str(orig_v)}))
            msid = op["session_id"]
            ref = _mcp_result(await srv.call_tool("check_rtl", {"session_id": msid, "verilog_path": str(bad_v)}))
            assert ref["status"] == "refuted", (
                f"expected MCP refuted, got status={ref.get('status')!r}, reason={ref.get('reason')!r}"
            )
            prv = _mcp_result(await srv.call_tool("check_rtl", {"session_id": msid, "verilog_path": str(good_v)}))
            assert prv["status"] == "proved", (
                f"expected MCP proved, got status={prv.get('status')!r}, reason={prv.get('reason')!r}"
            )
            m_sha = (
                prv.get("artifact_sha256")
                or ((prv.get("result") or {}).get("artifact_proof") or {}).get("artifact_sha256")
                or ((prv.get("result") or {}).get("rtl_cost_audit") or {}).get("candidate_sha256")
            )
            assert m_sha, prv
            exp = _mcp_result(await srv.call_tool("export_artifact", {
                "session_id": msid,
                "evidence_id": prv["evidence_id"],
                "artifact_sha256": m_sha,
                "path": str(mcp_export),
            }))
            assert exp.get("exported") is True or mcp_export.is_file(), exp
            assert hashlib.sha256(mcp_export.read_bytes()).hexdigest() == m_sha

        asyncio.run(_run_mcp_flow())
        print(f"[PASS] e2e mcp core server ({len(tool_names)} tools; open -> refute -> prove -> export verified)")

        # 5. Verify sound frontend handling of nested `case` (Bug 008) & exhaustive `case` without `default:` (Bug 015),
        #    while confirming real 4-state `'x'` and real latches remain strictly rejected.
        from netx.verify.rtl_text import lower_text

        nested_ok = (
            "module top(input [3:0] st, input [1:0] cmd, output [3:0] y);\n"
            "  reg [3:0] t;\n"
            "  always @* begin\n"
            "    t = 4'd0;\n"
            "    case (st)\n"
            "      4'h0: case (cmd)\n"
            "        2'h1: t = 4'h2;\n"
            "        2'h2: t = 4'h4;\n"
            "        default: t = 4'h0;\n"
            "      endcase\n"
            "      4'h1: t = 4'h8;\n"
            "      default: t = 4'h0;\n"
            "    endcase\n"
            "  end\n"
            "  assign y = t;\n"
            "endmodule\n"
        )
        exh_no_default = (
            "module top(input [2:0] s, output reg [3:0] y);\n"
            "  always @* begin\n"
            "    case (s)\n"
            "      3'd0: y = 4'h1; 3'd1: y = 4'h2; 3'd2: y = 4'h3; 3'd3: y = 4'h4;\n"
            "      3'd4: y = 4'h5; 3'd5: y = 4'h6; 3'd6: y = 4'h7; 3'd7: y = 4'h8;\n"
            "    endcase\n"
            "  end\n"
            "endmodule\n"
        )
        assert lower_text(nested_ok, work / "nested_ok.aig", 15.0).out_words[0].width == 4
        assert lower_text(exh_no_default, work / "exh_ok.aig", 15.0).out_words[0].width == 4
        for bad_label, bad_rtl in [
            ("real_x_ternary", "module top(input s, input a, output y); assign y = s ? a : 1'bx; endmodule\n"),
            ("nested_real_x", nested_ok.replace("default: t = 4'h0;", "default: t = 4'hx;", 1)),
            ("incomplete_latch", "module top(input [1:0] s, output reg y); always @* case (s) 2'd0: y=0; 2'd1: y=1; 2'd2: y=0; endcase endmodule\n"),
        ]:
            try:
                lower_text(bad_rtl, work / f"bad_{bad_label}.aig", 15.0)
                raise AssertionError(f"soundness violation: {bad_label} was accepted!")
            except ValueError:
                pass
        print("[PASS] e2e rtl_text nested/exhaustive case soundness")

        # 6. Verify portable C++17 std::thread SIMD EPS binary compiles & runs cleanly on host compiler (GCC / Apple Clang)
        from netx.verify.omp_eps import omp_eps_prove_pair

        nl_o = lower_text("module top(input [7:0] a, input [7:0] b, output [8:0] y); assign y = a + b; endmodule\n", work / "o_eps.aig", 15.0)
        nl_c = lower_text("module top(input [7:0] a, input [7:0] b, output [8:0] y); assign y = b + a; endmodule\n", work / "c_eps.aig", 15.0)
        nl_b = lower_text("module top(input [7:0] a, input [7:0] b, output [8:0] y); assign y = a - b; endmodule\n", work / "b_eps.aig", 15.0)
        r_eq = omp_eps_prove_pair(nl_o, nl_c, 20.0, threads=2, workdir=work)
        assert r_eq["status"] == "proved", r_eq
        r_ne = omp_eps_prove_pair(nl_o, nl_b, 20.0, threads=2, workdir=work)
        assert r_ne["status"] == "refuted" and r_ne.get("counterexample"), r_ne
        print(f"[PASS] e2e c++17 simd eps prover ({r_eq['method']})")

        # 7. Step 1 (81da624 P0 regression): named-wire cut lowering matches Stage-1 sanitization
        #    for exhaustive 256-arm `case` tables (with and without `default:`), nested `case`,
        #    and combinational `function`, while failing closed on real `'x'` and `$dlatch` without
        #    raising uncaught ValueError in `_execute_cuts`.
        from netx.verify.elaborate import (
            elaborate_cut_aiger,
            elaborate_named_gates,
            elaborate_word_frontier_gates,
            elaborate_word_json,
            yosys_mod_to_netlist,
        )
        from netx.verify.strategy import _execute_cuts

        arms = "\n".join(
            f"      8'd{i}: begin coeff_a = 8'd{(i * 3 + 7) & 0xff}; coeff_b = 8'd{(i ^ 0x5a) & 0xff}; end"
            for i in range(256)
        )
        exh256_no_default = (
            "module top(input [7:0] idx, input [7:0] x, output [8:0] y);\n"
            "  reg [7:0] coeff_a, coeff_b;\n"
            "  always @* begin\n"
            "    case (idx)\n"
            f"{arms}\n"
            "    endcase\n"
            "  end\n"
            "  wire [8:0] sum_ab = coeff_a + coeff_b;\n"
            "  assign y = sum_ab ^ {1'b0, x};\n"
            "endmodule\n"
        )
        exh256_with_default = exh256_no_default.replace(
            "    endcase",
            "      default: begin coeff_a = 8'd0; coeff_b = 8'd0; end\n    endcase",
        )
        func_named = (
            "module top(input [7:0] a, input [7:0] b, output [8:0] y);\n"
            "  function [8:0] add_fn(input [7:0] u, input [7:0] v);\n"
            "    add_fn = u + v;\n"
            "  endfunction\n"
            "  wire [8:0] mid = add_fn(a, b);\n"
            "  assign y = mid;\n"
            "endmodule\n"
        )
        nested_named = (
            "module top(input [3:0] st, input [1:0] cmd, input [3:0] b, output [3:0] y);\n"
            "  reg [3:0] lut_val;\n"
            "  always @* begin\n"
            "    lut_val = 4'd0;\n"
            "    case (st)\n"
            "      4'h0: case (cmd)\n"
            "        2'h1: lut_val = 4'h2;\n"
            "        2'h2: lut_val = 4'h4;\n"
            "        default: lut_val = 4'h0;\n"
            "      endcase\n"
            "      4'h1: lut_val = 4'h8;\n"
            "      default: lut_val = 4'h0;\n"
            "    endcase\n"
            "  end\n"
            "  assign y = lut_val ^ b;\n"
            "endmodule\n"
        )

        # Positive checks across all 4 named-wire elaboration frontends
        for lbl, rtl_src, cut_wires in [
            ("exh256_no_default", exh256_no_default, ["coeff_a", "sum_ab"]),
            ("exh256_with_default", exh256_with_default, ["coeff_a", "sum_ab"]),
            ("func_named", func_named, ["mid"]),
            ("nested_named", nested_named, ["lut_val"]),
        ]:
            d_aig = {}
            res_aig = elaborate_cut_aiger(
                rtl_src, 20.0, orig_out_names={"y"}, keep_wires=cut_wires, preserve_boundary=True, diag=d_aig,
            )
            assert res_aig is not None and all(w in res_aig[1] for w in cut_wires), (lbl, d_aig, res_aig)
            d_wf = {}
            mod_wf = elaborate_word_frontier_gates(rtl_src, 20.0, keep_wires=cut_wires, diag=d_wf)
            assert mod_wf is not None, (lbl, d_wf)
            parsed_wf = yosys_mod_to_netlist(mod_wf)
            assert parsed_wf is not None and all(w in parsed_wf[1] for w in cut_wires), (lbl, parsed_wf)
            d_nm = {}
            mod_nm = elaborate_named_gates(rtl_src, 20.0, keep_src=True, diag=d_nm)
            assert mod_nm is not None, (lbl, d_nm)
            parsed_nm = yosys_mod_to_netlist(mod_nm)
            assert parsed_nm is not None and all(w in parsed_nm[1] for w in cut_wires), (lbl, parsed_nm)
            d_wj = {}
            mod_wj = elaborate_word_json(rtl_src, 20.0, keep_wires=cut_wires, diag=d_wj)
            assert mod_wj is not None, (lbl, d_wj)

        # End-to-end `_execute_cuts` proof on the 256-arm no-default candidate
        orig_256 = lower_text(exh256_with_default, work / "orig256.aig", 20.0)
        cut_proved = _execute_cuts(
            orig_256,
            exh256_no_default,
            [{"name": "c_sum", "candidate_signal": "sum_ab", "inputs": ["idx"]}],
            30.0,
        )
        assert cut_proved["status"] == "proved", cut_proved

        # Negative soundness checks: real `'x'` and incomplete `$dlatch` fail closed with structured diagnostics
        bad_latch_cut = (
            "module top(input [2:0] idx, output [3:0] y);\n"
            "  reg [3:0] lut_w;\n"
            "  always @* case (idx)\n"
            "    3'd0: lut_w = 4'h1; 3'd1: lut_w = 4'h2; 3'd2: lut_w = 4'h3; 3'd3: lut_w = 4'h4;\n"
            "    3'd4: lut_w = 4'h5; 3'd5: lut_w = 4'h6; 3'd6: lut_w = 4'h7;\n"
            "  endcase\n"
            "  assign y = lut_w;\n"
            "endmodule\n"
        )
        bad_x_case = exh256_no_default.replace("coeff_a = 8'd7;", "coeff_a = 8'hxx;", 1)
        bad_x_wire = (
            "module top(input sel, input [3:0] a, output [3:0] y);\n"
            "  wire [3:0] cut_w = sel ? a : 4'hx;\n"
            "  assign y = cut_w;\n"
            "endmodule\n"
        )
        for bad_lbl, bad_src, expected_sub, bad_cut in [
            ("incomplete_latch", bad_latch_cut, "latch", "lut_w"),
            ("explicit_x_case", bad_x_case, "four-state", "coeff_a"),
            ("explicit_x_wire", bad_x_wire, "four-state", "cut_w"),
        ]:
            d1, d2, d3, d4 = {}, {}, {}, {}
            assert elaborate_cut_aiger(bad_src, 15.0, orig_out_names={"y"}, keep_wires=[bad_cut], diag=d1) is None, bad_lbl
            assert d1.get("stage") == "stage1-validate" and expected_sub in d1.get("error", "").lower(), (bad_lbl, d1)
            assert elaborate_word_frontier_gates(bad_src, 15.0, keep_wires=[bad_cut], diag=d2) is None, bad_lbl
            assert d2.get("stage") == "stage1-validate" and expected_sub in d2.get("error", "").lower(), (bad_lbl, d2)
            assert elaborate_named_gates(bad_src, 15.0, diag=d3) is None, bad_lbl
            assert d3.get("stage") == "stage1-validate" and expected_sub in d3.get("error", "").lower(), (bad_lbl, d3)
            assert elaborate_word_json(bad_src, 15.0, keep_wires=[bad_cut], diag=d4) is None, bad_lbl
            assert d4.get("stage") == "stage1-validate" and expected_sub in d4.get("error", "").lower(), (bad_lbl, d4)

        # `_execute_cuts` on bad 4-state RTL returns structured unknown (never raises ValueError)
        orig_x = lower_text("module top(input sel, input [3:0] a, output [3:0] y); assign y = sel ? a : 4'h0; endmodule\n", work / "origx.aig", 15.0)
        cut_bad = _execute_cuts(orig_x, bad_x_wire, [{"name": "c0", "candidate_signal": "cut_w"}], 15.0)
        assert cut_bad["status"] == "unknown", cut_bad
        assert "four-state" in cut_bad.get("reason", "").lower(), cut_bad
        assert cut_bad.get("elaboration_diagnostics", {}).get("stage") == "stage1-validate", cut_bad
        print("[PASS] e2e named-wire cut Stage-1 sanitization & soundness")

        # 8. Scale regression (hyp nested-genvar pattern): nested `for (genvar)` restoring sqrt
        #    with named squarer cuts elaborates cleanly through Stage-1 validation + Stage-2 expose.
        genvar_hyp_mini = (
            "module top(input [15:0] a, input [15:0] b, output [15:0] hyp);\n"
            "  wire [31:0] sq_a = a * a;\n"
            "  wire [31:0] sq_b = b * b;\n"
            "  wire [31:0] radicand = sq_a + sq_b;\n"
            "  wire [16:0] rem [0:16];\n"
            "  wire [15:0] rt [0:16];\n"
            "  assign rt[0] = 16'd0;\n"
            "  assign rem[0] = 17'd0;\n"
            "  for (genvar i = 0; i < 16; i = i + 1) begin : digit\n"
            "    wire [i+2:0] dividend = {rem[i][i:0], radicand[31-2*i -: 2]};\n"
            "    wire [i+2:0] trial = (rt[i] << 2) + 1'b1;\n"
            "    wire [i+3:0] borrow;\n"
            "    wire take = !borrow[i+3];\n"
            "    assign borrow[0] = 1'b0;\n"
            "    wire [i+2:0] corrected;\n"
            "    for (genvar k = 0; k <= i+2; k = k + 1) begin : sub\n"
            "      wire x = dividend[k], y = trial[k], c = borrow[k];\n"
            "      assign borrow[k+1] = (c & y) | (!x & (c | y));\n"
            "      assign corrected[k] = x ^ (take & (c ^ y));\n"
            "    end\n"
            "    assign rem[i+1] = corrected[i+1:0];\n"
            "    assign rt[i+1] = (rt[i] << 1) + take;\n"
            "  end\n"
            "  assign hyp = rt[16];\n"
            "endmodule\n"
        )
        d_hyp = {}
        res_hyp = elaborate_cut_aiger(
            genvar_hyp_mini, 30.0,
            orig_out_names={"hyp"},
            keep_wires=["sq_a", "sq_b", "radicand"],
            preserve_boundary=True,
            diag=d_hyp,
        )
        assert res_hyp is not None, d_hyp
        assert all(w in res_hyp[1] for w in ("sq_a", "sq_b", "radicand")), list(res_hyp[1])
        print(f"[PASS] e2e nested-genvar named-cut scale check ({len(res_hyp[0].gates)} gates)")

    run_e2e_sequential_smoke(netx_bin)
    run_e2e_audit_smoke()


def test_unified_sequential_unit_contracts() -> None:
    """Unit checks for v2.0.0 unified combinational + sequential contracts (zero EDA needed)."""
    import importlib
    from netx.application.registry import operations, validate
    from netx.application.service import status_of
    from netx.providers.rtl_cost import sequential_cost_reduction, sequential_source_cost
    from netx.providers.sequential import detect_circuit_kind
    from netx.server.mcp import create_server

    # 1. netx.seq is decoupled from research-only netx.loca
    import netx.seq  # noqa: F401
    try:
        importlib.import_module("netx.loca")
        raise AssertionError("research-only netx.loca must not be bundled in production netx")
    except ModuleNotFoundError:
        pass

    # 2. Separate clean operation catalogs per circuit_kind
    comb_ops = operations("reverse", circuit_kind="combinational")
    seq_ops = operations("reverse", circuit_kind="sequential")
    assert "recover_arithmetic" in comb_ops and "seq_cone" not in comb_ops
    assert {"overview", "audit_cost", "recover_portfolio", "seq_recover", "check_artifact", "check_rewrite",
            "seq_cone", "seq_check_cone", "seq_table", "seq_sim_diff", "seq_step_diff"} <= set(seq_ops)
    validate("reverse", "seq_table", {"cone_id": "cone_rg0", "max_inputs": 8}, circuit_kind="sequential")

    # 3. Soundness: local cone check NEVER promotes to whole-design proved
    assert status_of("seq_check_cone", {"status": "equiv"}) == "observed"
    assert status_of("seq_check_cone", {"status": "refuted"}) == "refuted"
    assert status_of("seq_recover", {"status": "proved"}) == "proved"

    # 4. Fast combinational detection (0 Yosys invocations) + sequential AIGER guard
    with tempfile.TemporaryDirectory(prefix="netx-unit-detect-") as td:
        tmp = Path(td)
        comb_v = tmp / "adder4.v"
        _write_gate_level_adder4(comb_v)
        assert detect_circuit_kind(comb_v) == {"circuit_kind": "combinational"}

        comb_aig = tmp / "comb.aig"
        comb_aig.write_bytes(b"aig 2 2 0 1 0\n2\n")
        assert detect_circuit_kind(comb_aig) == {"circuit_kind": "combinational"}

        seq_aig = tmp / "seq.aig"
        seq_aig.write_bytes(b"aig 3 1 1 1 1\n4\n6\n")
        try:
            detect_circuit_kind(seq_aig)
            raise AssertionError("sequential AIGER with latches > 0 should raise ValueError")
        except ValueError as exc:
            assert "latches" in str(exc).lower()

    # 5. Route B SeqRTLCost unit sanity
    cnt_rtl = (
        "module cnt4(input clk, input rst, input en, output reg [3:0] q);\n"
        "  always @(posedge clk or posedge rst) begin\n"
        "    if (rst) q <= 4'd0;\n"
        "    else if (en) q <= q + 4'd1;\n"
        "  end\n"
        "endmodule\n"
    )
    sc = sequential_source_cost(cnt_rtl, top="cnt4")
    assert sc["c_state"] == 1 and sc["cost"] == sc["c_ops"] + sc["c_state"]
    red = sequential_cost_reduction(sc["cost"], orig_gates=40, orig_ffs=4)
    assert red["original_total_cost"] == 44 and red["passes_reduction_threshold"] is True

    # 6. Unified MCP server initializes cleanly in both core and full toolsets
    with tempfile.TemporaryDirectory(prefix="netx-unit-mcp-") as td:
        for ts in ("core", "full"):
            srv = create_server(workspace=td, allow_export_to_path=True, toolset=ts)
            assert srv is not None
    print("[PASS] unified_sequential_unit_contracts")


def run_e2e_sequential_smoke(netx_bin: str) -> None:
    """Self-contained E2E regression for sequential auto-detection, probes, LCF proofs, and CLI."""
    from netx.application.service import Investigation

    with tempfile.TemporaryDirectory(prefix="netx-ci-seq-e2e-") as td:
        work = Path(td)
        ws = work / "ws"
        # Self-contained gate-level sequential netlist (no contract.json / no cells.v: tests full auto-inference!)
        # Explicit 2-input primitive gates implementing an 8-bit enabled counter with async reset (30+ primitive gates + 8 FFs).
        orig_seq = work / "cnt8_gates.v"
        orig_seq.write_text(
            "module cnt8(input clk, input rst, input en, output reg [7:0] q);\n"
            "  wire en_n;\n"
            "  wire [7:0] nxt, a_hi, a_lo, d;\n"
            "  wire c1, c2, c3, c4, c5, c6;\n"
            "  not g_enn (en_n, en);\n"
            "  not g_n0  (nxt[0], q[0]);\n"
            "  xor g_n1  (nxt[1], q[1], q[0]);\n"
            "  and g_c1  (c1, q[1], q[0]);\n"
            "  xor g_n2  (nxt[2], q[2], c1);\n"
            "  and g_c2  (c2, q[2], c1);\n"
            "  xor g_n3  (nxt[3], q[3], c2);\n"
            "  and g_c3  (c3, q[3], c2);\n"
            "  xor g_n4  (nxt[4], q[4], c3);\n"
            "  and g_c4  (c4, q[4], c3);\n"
            "  xor g_n5  (nxt[5], q[5], c4);\n"
            "  and g_c5  (c5, q[5], c4);\n"
            "  xor g_n6  (nxt[6], q[6], c5);\n"
            "  and g_c6  (c6, q[6], c5);\n"
            "  xor g_n7  (nxt[7], q[7], c6);\n"
            "  and g_h0 (a_hi[0], en, nxt[0]); and g_l0 (a_lo[0], en_n, q[0]); or g_d0 (d[0], a_hi[0], a_lo[0]);\n"
            "  and g_h1 (a_hi[1], en, nxt[1]); and g_l1 (a_lo[1], en_n, q[1]); or g_d1 (d[1], a_hi[1], a_lo[1]);\n"
            "  and g_h2 (a_hi[2], en, nxt[2]); and g_l2 (a_lo[2], en_n, q[2]); or g_d2 (d[2], a_hi[2], a_lo[2]);\n"
            "  and g_h3 (a_hi[3], en, nxt[3]); and g_l3 (a_lo[3], en_n, q[3]); or g_d3 (d[3], a_hi[3], a_lo[3]);\n"
            "  and g_h4 (a_hi[4], en, nxt[4]); and g_l4 (a_lo[4], en_n, q[4]); or g_d4 (d[4], a_hi[4], a_lo[4]);\n"
            "  and g_h5 (a_hi[5], en, nxt[5]); and g_l5 (a_lo[5], en_n, q[5]); or g_d5 (d[5], a_hi[5], a_lo[5]);\n"
            "  and g_h6 (a_hi[6], en, nxt[6]); and g_l6 (a_lo[6], en_n, q[6]); or g_d6 (d[6], a_hi[6], a_lo[6]);\n"
            "  and g_h7 (a_hi[7], en, nxt[7]); and g_l7 (a_lo[7], en_n, q[7]); or g_d7 (d[7], a_hi[7], a_lo[7]);\n"
            "  always @(posedge clk or posedge rst) begin\n"
            "    if (rst) q <= 8'd0;\n"
            "    else q <= d;\n"
            "  end\n"
            "endmodule\n",
            encoding="utf-8",
        )
        # 1. One-shot CLI `netx open` auto-detects sequential + clock/reset
        r_cli_open = subprocess.run(
            [netx_bin, "--workspace", str(ws), "open", str(orig_seq)],
            capture_output=True, text=True, check=True,
        )
        open_doc = json.loads(r_cli_open.stdout)
        sid = open_doc["session_id"]
        assert open_doc["status"] == "observed", open_doc
        assert open_doc["result"]["circuit_kind"] == "sequential", open_doc["result"]
        assert open_doc["result"]["clock"] == "clk"
        assert open_doc["result"]["reset"]["name"] == "rst" and open_doc["result"]["reset"]["active"] == 1
        assert open_doc["result"]["orig_total_cost"] >= 20, open_doc["result"]

        # 2. Investigation API: recover_rtl (Stage-A + wordlift + prelift baseline proof) + probes
        app = Investigation(ws)
        ops = app.operations(sid, summary=True)
        assert {"seq_cone", "seq_check_cone", "seq_table", "seq_sim_diff", "seq_step_diff"} <= set(ops)

        r_rec = app.call({"session_id": sid, "operation": "recover_portfolio", "arguments": {}, "timeout": 60.0})
        assert r_rec["status"] == "proved", r_rec
        assert r_rec["result"].get("cone_count", 0) > 0
        assert Path(r_rec["result"]["analysis_dir"]).is_dir()

        r_cones = app.call({"session_id": sid, "operation": "seq_cone", "arguments": {}, "timeout": 20.0})
        first_cone = r_cones["result"]["cones"][0]["cone_id"]
        r_c1 = app.call({"session_id": sid, "operation": "seq_cone", "arguments": {"cone_id": first_cone}, "timeout": 20.0})
        cone_txt = Path(r_c1["result"]["cone_path"]).read_text(encoding="utf-8")
        r_cc = app.call({"session_id": sid, "operation": "seq_check_cone", "arguments": {"cone_id": first_cone, "verilog": cone_txt}, "timeout": 20.0})
        assert r_cc["status"] == "observed" and r_cc["result"]["status"] == "equiv", r_cc
        r_tbl = app.call({"session_id": sid, "operation": "seq_table", "arguments": {"cone_id": first_cone, "max_inputs": 14}, "timeout": 20.0})
        assert r_tbl["status"] == "observed" and r_tbl["result"]["entries"] > 0, r_tbl

        # 3. Buggy candidate: sim_only refutes with trace + seq_step_diff pinpoints mismatch
        buggy = (
            "module cnt8(input clk, input rst, input en, output reg [7:0] q);\n"
            "  always @(posedge clk or posedge rst) begin\n"
            "    if (rst) q <= 8'd0;\n"
            "    else if (en) q <= q + 8'd2;\n"
            "  end\n"
            "endmodule\n"
        )
        r_bug = app.call({"session_id": sid, "operation": "check_artifact", "arguments": {"verilog": buggy, "sim_only": True}, "timeout": 30.0})
        assert r_bug["status"] == "refuted", r_bug
        r_sd = app.call({"session_id": sid, "operation": "seq_step_diff", "arguments": {"verilog": buggy}, "timeout": 30.0})
        assert r_sd["status"] == "observed" and r_sd["result"].get("n_po_mismatches", 0) > 0, r_sd

        # 4. Full LCF SEC proof (`SEQ_DIRECT_IND`) -> transitive rewrite (`SEQ_TRANS`) -> protected export
        good1 = (
            "module cnt8(input clk, input rst, input en, output reg [7:0] q);\n"
            "  always @(posedge clk or posedge rst) begin\n"
            "    if (rst) q <= 8'd0;\n"
            "    else if (en) q <= q + 8'd1;\n"
            "  end\n"
            "endmodule\n"
        )
        r_cost = app.call({"session_id": sid, "operation": "audit_cost", "arguments": {"verilog": good1}, "timeout": 20.0})
        assert r_cost["status"] == "observed" and r_cost["result"]["passes_reduction_threshold"] is True, r_cost

        r_p1 = app.call({"session_id": sid, "operation": "check_artifact", "arguments": {"verilog": good1}, "timeout": 45.0})
        assert r_p1["status"] == "proved" and r_p1["result"]["quality_accepted"] is True, r_p1
        ev1 = r_p1["evidence_id"]
        sha1 = r_p1["result"]["artifact_proof"]["artifact_sha256"]
        cert1_id = r_p1["result"]["artifact_proof"]["certificate"]["cert_id"]

        good2 = (
            "module cnt8(input clk, input rst, input en, output reg [7:0] q);\n"
            "  wire [7:0] nxt = en ? (q + 8'd1) : q;\n"
            "  always @(posedge clk or posedge rst) begin\n"
            "    if (rst) q <= 8'd0;\n"
            "    else q <= nxt;\n"
            "  end\n"
            "endmodule\n"
        )
        r_rw = app.call({
            "session_id": sid,
            "operation": "check_rewrite",
            "arguments": {"evidence_id": ev1, "artifact_sha256": sha1, "verilog": good2},
            "timeout": 45.0,
        })
        assert r_rw["status"] == "proved", r_rw
        assert r_rw["result"]["artifact_proof"]["certificate"]["parent_cert_id"] == cert1_id

        # Export proved artifact + seq_certificate.json and verify protect_proved refuses higher-cost overwrite
        exp_dir = work / "exported"
        exp_dir.mkdir()
        r_exp = app.export_artifact(sid, ev1, sha1, exp_dir, filename="recovered.v", protect_proved=True)
        assert (exp_dir / "recovered.v").is_file() and (exp_dir / "seq_certificate.json").is_file(), r_exp
        cert_doc = json.loads((exp_dir / "seq_certificate.json").read_text(encoding="utf-8"))
        assert cert_doc["artifact_sha256"] == sha1 and cert_doc["certificate"]["cert_id"] == cert1_id

        # prelift.v had higher cost than good1 -> protect_proved must refuse overwrite
        pre_ev = r_rec["evidence_id"]
        pre_sha = r_rec["result"]["artifact_proof"]["artifact_sha256"]
        try:
            app.export_artifact(sid, pre_ev, pre_sha, exp_dir, filename="recovered.v", protect_proved=True)
            raise AssertionError("protect_proved should have refused overwriting lower-cost proved sequential RTL")
        except ValueError as exc:
            assert "lower-cost" in str(exc)
        print("[PASS] e2e unified sequential auto-detect, probes, LCF SEC/SEQ_TRANS, and protected export")


def _write_clean_xor_pipeline(path: Path) -> None:
    path.write_text(
        "module top(clk, rst_n, din, dout);\n"
        "  input clk, rst_n; input [3:0] din; output [3:0] dout;\n"
        "  wire clk, rst_n; wire [3:0] din, dout, stg; wire inv1, inv2;\n"
        "  dff g0(.RN(rst_n), .SN(1'b1), .CK(clk), .D(din[0]), .Q(stg[0]));\n"
        "  dff g1(.RN(rst_n), .SN(1'b1), .CK(clk), .D(din[1]), .Q(stg[1]));\n"
        "  dff g2(.RN(rst_n), .SN(1'b1), .CK(clk), .D(din[2]), .Q(stg[2]));\n"
        "  dff g3(.RN(rst_n), .SN(1'b1), .CK(clk), .D(din[3]), .Q(stg[3]));\n"
        "  not g4(inv1, stg[1]); not g5(inv2, stg[2]);\n"
        "  dff g6(.RN(rst_n), .SN(1'b1), .CK(clk), .D(stg[0]), .Q(dout[0]));\n"
        "  dff g7(.RN(rst_n), .SN(1'b1), .CK(clk), .D(inv1),   .Q(dout[1]));\n"
        "  dff g8(.RN(rst_n), .SN(1'b1), .CK(clk), .D(inv2),   .Q(dout[2]));\n"
        "  dff g9(.RN(rst_n), .SN(1'b1), .CK(clk), .D(stg[3]), .Q(dout[3]));\n"
        "endmodule\n",
        encoding="utf-8",
    )


def test_audit_trojan_unit_contracts() -> None:
    """Positive (Trojan) + negative (clean/false-positive) + MCP wiring contracts for `netx.audit`."""
    from netx.audit import AuditManager, audit_batch_calls, audit_export_gates, build_audit_dossier, parse_gate_netlist
    from netx.server.mcp import create_server

    with tempfile.TemporaryDirectory(prefix="netx-audit-unit-") as td:
        root = Path(td)
        # 1. Positive: 8-bit constant comparator triggering forced-1 payload + PO alias bufs
        pos_p = root / "pos_comp.v"
        pos_p.write_text(
            "module top(n0, n1, n2);\n"
            "  input [7:0] n0; input [3:0] n1; output [3:0] n2;\n"
            "  wire [7:0] n0; wire [3:0] n1, n2;\n"
            "  wire w1, w3, w4, w6, a0, a1, a2, a3, b0, b1, trig;\n"
            "  not g0(w1, n0[1]); not g1(w3, n0[3]); not g2(w4, n0[4]); not g3(w6, n0[6]);\n"
            "  and g4(a0, n0[0], w1); and g5(a1, n0[2], w3); and g6(a2, w4, n0[5]); and g7(a3, w6, n0[7]);\n"
            "  and g8(b0, a0, a1); and g9(b1, a2, a3); and g10(trig, b0, b1);\n"
            "  or  g11(n2[0], n1[0], trig); or g12(n2[1], n1[1], trig);\n"
            "  buf g13(n2[2], n1[2]); buf g14(n2[3], n1[3]);\n"
            "endmodule\n",
            encoding="utf-8",
        )
        g_pos = parse_gate_netlist(pos_p)
        d_pos = build_audit_dossier(g_pos)
        assert d_pos["circuit_kind"] == "combinational"
        assert d_pos["wide_comparators"][0]["condition"] == "n0 == 8'hA5"
        assert any(h["category"] == "triggered_payload_po" for h in d_pos["highlights"])
        exp_pos = audit_export_gates(g_pos, targets=["n2"], exclude_alias_bufs=True)
        assert exp_pos["n_gates"] == 13 and exp_pos["excluded_alias_bufs"] == 2

        # 2. Negative (clean): unconditional const-XOR pipeline (no trigger) must NOT be flagged as triggered
        neg_p = root / "clean_const_xor.v"
        _write_clean_xor_pipeline(neg_p)
        sess_neg = AuditManager().open(str(neg_p))
        cats_neg = {h["category"] for h in sess_neg.dossier["highlights"]}
        assert "triggered_payload_reg" not in cats_neg and "wide_constant_comparator" not in cats_neg
        assert "benign_unconditional_const_xor_no_trigger" in cats_neg

        # 3. MCP server wiring: audit_netlist + audit_batch(cone) + audit_export_gates
        srv = create_server(workspace=str(root / "ws"), toolset="core")
        out_txt = root / "result.txt"

        async def _check_mcp():
            r1 = _mcp_result(await srv.call_tool("audit_netlist", {"path": str(neg_p)}))
            r2 = _mcp_result(await srv.call_tool("audit_batch", {"audit_id": r1["audit_id"], "calls": [{"op": "cone", "targets": ["dout"]}]}))
            r3 = _mcp_result(await srv.call_tool("audit_export_gates", {"audit_id": r1["audit_id"], "verdict": "NO_TROJAN", "output_path": str(out_txt)}))
            return r1, r2, r3

        r1, r2, r3 = asyncio.run(_check_mcp())
        assert r1["circuit_kind"] == "sequential" and r2["n_calls"] == 1
        assert r3["verdict"] == "NO_TROJAN" and out_txt.read_text(encoding="utf-8") == "NO_TROJAN\n"
        # Exercise audit_batch_calls directly as well
        assert audit_batch_calls(g_pos, [{"op": "cone", "targets": ["n2"]}])["n_calls"] == 1
    print("[PASS] audit_trojan_unit_contracts")


def test_core_mcp_tools() -> None:
    from netx.server.mcp import create_server

    with tempfile.TemporaryDirectory(prefix="netx-core-mcp-") as td:
        srv = create_server(workspace=td, toolset="core")
        names = sorted(t.name for t in asyncio.run(srv.list_tools()))
        assert names == _EXPECTED_CORE_TOOLS, names
    print(f"[PASS] core_mcp_tools ({len(names)} tools)")


def run_e2e_audit_smoke() -> None:
    """Require actual solver results for trigger reachability and invariant checking."""
    from netx.audit import SemanticAuditManager, audit_verify_invariant, audit_verify_invariants_batch
    from netx.server.mcp import create_server

    buggy_comb = (
        "module dut(input halt_i, input v0, input amo, input v1, output amo_v, output [1:0] ack);\n"
        "  assign amo_v = !halt_i && v0 && amo;\n"
        "  assign ack[0] = !halt_i && v0;\n"
        "  assign ack[1] = !halt_i && v0 && v1;\n"
        "endmodule\n"
    )
    clean_comb = (
        "module dut(input halt_i, input v0, input amo, input v1, output amo_v, output [1:0] ack);\n"
        "  assign amo_v = !halt_i && v0 && amo;\n"
        "  assign ack[0] = !halt_i && v0;\n"
        "  assign ack[1] = !halt_i && v0 && v1 && !amo;\n"
        "endmodule\n"
    )
    with tempfile.TemporaryDirectory(prefix="netx-audit-e2e-") as td:
        root = Path(td)
        netlist = root / "clean_const_xor.v"
        _write_clean_xor_pipeline(netlist)
        srv = create_server(workspace=str(root / "ws"), toolset="core")

        async def check_witness() -> None:
            audit = _mcp_result(await srv.call_tool("audit_netlist", {"path": str(netlist)}))
            witness = _mcp_result(await srv.call_tool("audit_trigger_witness", {
                "audit_id": audit["audit_id"], "trigger_net": "dout[0]", "target_value": 1, "max_cycles": 6,
            }))
            assert witness["status"] == "sat" and witness["verified_on_graph"] is True, witness

        asyncio.run(check_witness())
        print("[PASS] e2e audit trigger witness and gate-level replay")
        bp = root / "buggy.v"
        cp = root / "clean.v"
        bp.write_text(buggy_comb, encoding="utf-8")
        cp.write_text(clean_comb, encoding="utf-8")
        checks = [
            {"id": "INV_AMO", "check_verilog": "!amo_v || !ack[1]"},
            {"id": "INV_HALT", "check_verilog": "!halt_i || (ack == 2'b00 && !amo_v)"},
        ]
        rb = audit_verify_invariants_batch(path=str(bp), checks=checks)
        assert rb["violated_invariants"] == ["INV_AMO"] and rb["holding_invariants"] == ["INV_HALT"], rb
        rc = audit_verify_invariants_batch(path=str(cp), checks=checks)
        assert rc["violated_invariants"] == [] and set(rc["holding_invariants"]) == {"INV_AMO", "INV_HALT"}, rc
        # Anti-vacuity: missing assert must return ERROR, never HOLDS
        r_err = audit_verify_invariant(path=str(cp), monitor_verilog="module prop_check(input halt_i); endmodule")
        assert r_err["status"] == "ERROR", r_err
        sess = SemanticAuditManager().open_or_lift(str(bp), run_wordlift=False)
        assert sess.semantic_id.startswith("sem_")
    print("[PASS] e2e semantic audit of buggy and clean designs")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", choices=["unit", "e2e"], required=True)
    ap.add_argument("--netx-bin", default="netx", help="Path to netx executable for --mode e2e")
    ns = ap.parse_args()
    if ns.mode == "unit":
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        test_skill_sync()
        test_no_removed_deps_at_import()
        test_darwin_export_root_prefix_normalization()
        test_updater_check_only_and_auth_diagnostics()
        test_macos_bundle_verification()
        test_macos_review_unit_regressions()
        test_81da624_followup_unit_regressions()
        test_hyp_cut_frontend_budget_and_shortcircuit()
        test_setup_auto_detects_installed_agents()
        test_setup_conflict_preserves_custom_skill()
        test_setup_fails_nonzero_when_required_eda_install_fails()
        test_v11_uvx_private_toolchain_and_uninstall()
        test_btormc_toolchain_upgrade()
        test_unified_sequential_unit_contracts()
        test_audit_trojan_unit_contracts()
        test_core_mcp_tools()
    else:
        run_e2e_smoke(ns.netx_bin)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
