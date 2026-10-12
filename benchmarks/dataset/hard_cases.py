"""The six-family pilot; source pins and semantic checks are frozen in code."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
import urllib.request
import subprocess
import sys

from .builder import DatasetError, PACKAGE_DIR
from .recovery import build_recovery

SOURCES = {
    "litedram": ("enjoy-digital/litedram", "13fe2423f9c4ecfbcc53b96de3a54ab59c258869"),
    "vortex": ("vortexgpgpu/vortex", "7b67f0210c95bb41ba77e8198bca3d0a3fc0c191"),
    "litesata": ("enjoy-digital/litesata", "2d6e016bd55397067b28f66a9d7782b1865a4779"),
    "litex": ("enjoy-digital/litex", "faff1b21ec27de29df62a9f5e8927b0b5ec1dc1d"),
    "migen_litex": ("m-labs/migen", "4c2ae8dfeea37f235b52acb8166f12acaaae4f7c"),
    "ibex": ("lowRISC/ibex", "5939dabcc41c9568d1df762c563925071f4daec0"),
    "axi": ("alexforencich/verilog-axi", "516bd5dadc3365b7f9e225d2af8fe0b8d804fe53"),
    "opentitan": ("lowRISC/opentitan", "cfcefae2db13015b6178c40044d9f1c93070bb8c"),
    "cvfpu": ("openhwgroup/cvfpu", "77811635cb7e8649f1d9484733ee6a0bdb44a0e6"),
    "common_cells": ("pulp-platform/common_cells", "c27bce39ebb2e6bae52f60960814a2afca7bd4cb"),
    "idma": ("pulp-platform/idma", "a6b1d6657c03998b6df0baf905d7babd006ba614"),
    "corundum": ("corundum/corundum", "1ca0151b97af85aa5dd306d74b6bcec65904d2ce"),
    "chstone": ("yuko-ha/CHStone", "854ac639eaad19a745ca2669e1856dcaa1200156"),
    "machsuite": ("breagen/MachSuite", "6236e593012cb86b0d2f08d9fb9ba0411ff989b4"),
    "idma_common_cells": ("pulp-platform/common_cells", "63b7c50d43e462b59506f69d341ff1e40202866d"),
    "pulp_axi": ("pulp-platform/axi", "0ccc838fe06aeeb857eb83c6be9a915c4bf99566"),
    "axi_stream": ("pulp-platform/axi_stream", "ce1547861f99ab3d8834d04aa36d2d4184a28df7"),
    "obi": ("pulp-platform/obi", "b69af4aa00630efd14b1c5cbf9bac977f23ce840"),
    "tech_cells_generic": ("pulp-platform/tech_cells_generic", "3a3de73632a06826b1bd9c65a0a2e92b32016845"),
    "polyphony": ("polyphony-dev/polyphony", "6fffcad9c60f3497c0e007628aabe8916409444f"),
    "secworks_aes": ("secworks/aes", "80dc4718e1dcbbdb4b0dd1bdb393d8f7b98981dc"),
    "sha256": ("secworks/sha256", "837c5cc396f001d18f2c765721c585716eb439ae"),
    "sha512": ("secworks/sha512", "e4cdf33418a3aa95cee25e1f0b1d8a6ede51c1bd"),
    "chacha": ("secworks/chacha", "7eaba360df9fed9fc2db98d5f3df81cf01e5b604"),
    "salsa20": ("secworks/salsa20", "74de9b4a1f241738a3bfbd92218f5cd08adf3d66"),
    "blake2s": ("secworks/blake2s", "dbecf482a6670fe0872621a8b25bf5b48efd9051"),
    "poly1305": ("secworks/poly1305", "7c950671355467ee9c28909f27a990f4b7fd10ec"),
    "prince": ("secworks/prince", "f40631db7a3fe2eb7a09d63696ad610b133db163"),
    "picorv32": ("YosysHQ/picorv32", "ef203c2b0a3fb793280f5114941416c425c5b461"),
    "zipcpu": ("ZipCPU/zipcpu", "42606d2d6ef55df313772232977621b2d72f0159"),
    "ethernet": ("alexforencich/verilog-ethernet", "77320a9471d19c7dd383914bc049e02d9f4f1ffb"),
    "pcie": ("alexforencich/verilog-pcie", "25156a9a162c41c60f11f41590c7d006d015ae5a"),
    "hevc_dct": ("marco1337/HEVC-DCT", "61b82b2954ed658c163379cae54320ddb76a4b80"),
    "viterbi_rtl": ("jfoshea/Viterbi-Decoder-in-Verilog", "0f8e1f2f5a85a5fba2a6f9fc793f784f50fde3fb"),
    "lzrw1": ("pbridd/lzrw1-compression-core", "1ccfb223c77e56c1a0a14484633b0402b972cbaf"),
    "sudoku": ("dsheffie/sudoku-rtl", "505271cbdf5523adc3426bec476b3cdc785a7205"),
    "axi_atomics": ("pulp-platform/axi_riscv_atomics", "97a1dd2ac643c276880420a0cf8eea697f228aa9"),
    "ascon_verilog": ("rprimas/ascon-verilog", "e1069549a1895f376391530a1842694ea8bb044b"),
    "cnn_accelerator": ("thedatabusdotio/fpga-ml-accelerator", "9c17f93ee0c2abbcfc3fc0b55c3496fbc1075dc7"),
    "ldpc": ("adimitris/verilog-LDPC-decoder", "61f24ffb8aee12c2cd76eb2915efd17ff9647e84"),
    "wb_conmax": ("freecores/wb_conmax", "c2597a192e7c8220f7bcc34e5883c5551b9f086e"),
    "qspiflash": ("ZipCPU/qspiflash", "f0a3d2ac4c0e2d4bd2a7847bc0df24bb3a7c11ad"),
    "neorv32": ("stnolting/neorv32", "b2620454ebb2407e81a6a1965ef52e2a860b0432"),
    "amber": ("freecores/amber", "9b995cc298ecc60d4d6832f54cc4c9cc8dfa86e9"),
    "arlet6502": ("Arlet/verilog-6502", "e930327ffecc5062bfce70bbcfba2bbfa6de6e4c"),
    "wbscope": ("ZipCPU/wbscope", "999f35f445817f69be3cd826cc66287f4cc760f7"),
    "hazard3": ("Wren6991/Hazard3", "8af992930f71a69b0e06c38734c1094f41a05ca0"),
    "freecores_fpu": ("freecores/fpu", "99ed52c9b2f94e11c10419b5b555438266e919fc"),
    "wishbone": ("alexforencich/verilog-wishbone", "d1fa24a0e5634160536c199eab42f1af720d14ff"),
    "des": ("freecores/des", "6f7865564a0cad10868ccd1d9988043c938fec6b"),
    "siphash": ("secworks/siphash", "25f5482f4ecbf1ab60a7b5e5dd7e2d7f56b0aa6c"),
    "audio": ("ultraembedded/core_audio", "f90ca0067d40aac95dbbea1dd0a14d0a950fe785"),
    "uart": ("alexforencich/verilog-uart", "1b867e53af738e4a8bc7c839ca2f1c07f40382dc"),
    "uart16550": ("freecores/uart16550", "2b0ad80d0968f201f95506854ad769c8a44abe2b"),
    "i2c": ("freecores/i2c", "3b067f00ccced753b0502024766a51f58f3e04bc"),
    "spi_master": ("freecores/spi", "1b8aa4c54bd72cc9668f52aafd35698da3378098"),
    "ethmac": ("freecores/ethmac", "dd26899086edf3b797d2775ef9502d204a9a8149"),
    "openmsp430": ("freecores/openmsp430", "7254401e06f11889efdc305ef9c74ddd0fa6cb7a"),
    "mor1kx": ("openrisc/mor1kx", "f46074a88576e1d7e2fc6cfae14a664dc593a2d8"),
    "biriscv": ("ultraembedded/riscv", "7ae6f803e30f78c6ea3121e73c3adf50ff912730"),
    "vtr": ("verilog-to-routing/vtr-verilog-to-routing", "5c65c868eb4e4d03697010e331d6abaa1cb46d4e"),
    "jpeg_decoder": ("ultraembedded/core_jpeg", "bb03cce45d0b7459d395486e9e1db3de1b416bd2"),
    "viterbi": ("freecores/viterbi_decoder", "bb81886aca5c51b64d444c5ecf2152e6845ae8e5"),
    "fft": ("ZipCPU/dblclockfft", "3378b77d83a98b06184656a5cb9b54e50dfe4485"),
    "cordic": ("ZipCPU/cordic", "8ede08a1865d87a357a3a2c188206e843dd9bde6"),
    "can": ("freecores/can", "470f0e7ab174dfef01a05f5d5ad01f28f6f4dc17"),
    "reed_solomon": ("freecores/reed_solomon_codec_generator", "7a21b43705ec8f7cce3c540f77ad36089ddfc1a6"),
    "framebuffer": ("ultraembedded/core_dvi_framebuffer", "29b766e54bb0334d175fb0f68468de2ab46928e5"),
    "sdram": ("freecores/mem_ctrl", "b1b55b3ca99d8a4303eda6acfac6eb545f670b6f"),
    "sdcard": ("freecores/sdcard_mass_storage_controller", "e09d1db9da0aa2db58cabf521433c8257f10a451"),
    "vexriscv": ("SpinalHDL/VexRiscv", "baf7dc82f855eddaf5b0a20a6802c526f127e38a"),
    "serv": ("olofk/serv", "f200eb2ed7b69ac1c6b8eddd47654522aeee5ce8"),
    "usb_host": ("ultraembedded/core_usb_host", "81eb9f131dbb434a9047ae074fea5c31ef46ce5d"),
    "sdram_axi": ("ultraembedded/core_sdram_axi4", "c4becd60f0ce9ada991d894e36036b9429446922"),
    "usbhostslave": ("freecores/usbhostslave", "3508a22f1c3df7cd3c86fd2e6e6a12e025c90305"),
    "usb_device": ("freecores/usb_device_core", "9c1dcdf2152902c6772834c061861e77b9943949"),
    "spacewire": ("freecores/spacewire", "9da382a74fc00b8e8d52b47b1c5d803baa7d6a87"),
    "ptp1588": ("freecores/ha1588", "a87db3c6353c09e98280d9e4fea2a4434626fe6e"),
    "dawson_fpu": ("dawsonjon/fpu", "c45d5e0a9f1b7e945e2be6770dbc1203825a05c4"),
    "sdspi": ("ZipCPU/sdspi", "dfb16c80781e8f3eaea9f9cdeb7042baa9e6fa0d"),
    "gzip": ("WangXuan95/FPGA-Gzip-compressor", "d1838df20939281d84229b8bd39d09e03fe628ce"),
    "bitonic": ("salessa/bitonic-gen", "068d8298ff5c2fb9846120b40aec60cfe162490c"),
    "bch": ("russdill/bch_verilog", "bf6b8ddeff0b2d2360458499add8ceeeb5830998"),
    "realbench": ("IPRC-DIP/RealBench", "9bc9a6ac058b3a3acb09b9e7623526737bbf8312"),
    "cv32e40p": ("openhwgroup/cv32e40p", "b353438ff469c030c89f6804f3b24a2852880e8b"),
    "jpegls": ("WangXuan95/FPGA-JPEG-LS-encoder", "6bce7c5c21bd7c17bc2a0796171c1ac28a09d959"),
    "cpu8051": ("freecores/8051", "f1a1ce31640c3e5c67935b649235e644462365a5"),
    "bitmanip": ("riscv/riscv-bitmanip", "b2fd3b8d7d9e43054358b15b1d77011936addb65"),
    "bitmanip_full": ("riscv/riscv-bitmanip", "bf608b29da74c05eb436f51adb170d519d37ac3a"),
    "hardfloat": ("bsg-external/HardFloat", "bf579553c927092650f5976d8da573af1ac64741"),
    "softfloat": ("ucb-bar/berkeley-softfloat-3", "a0c6494cdc11865811dec815d5c0049fba9d82a8"),
    "dspfilters": ("ZipCPU/dspfilters", "16d7dc3b23af167759693da9caff7c7111805873"),
    "fixedpoint": ("WangXuan95/FPGA-FixedPoint", "35b175d6912f085c01f5b986e4f41c70a3807909"),
    "lzma": ("WangXuan95/FPGA-LZMA-compressor", "dd552781d4108f9a021b3d8590bc33074126f4bd"),
    "mpeg2": ("WangXuan95/FPGA-MPEG2-encoder", "0424736fbee9d80d7b39717eccb31594b79da9db"),
    "png": ("WangXuan95/FPGA-PNG-decoder", "0efeca974766dda9276cb61bd597159e265ee656"),
    "qoi": ("WangXuan95/FPGA-QOI", "ee189f8dbe6d96e0d0744e79f9dec33a12640cb3"),
    "foc": ("WangXuan95/FPGA-FOC", "3816c6c08f0cab4ff61e9ce9ff829c9f25b62cb3"),
    "axi_cache": ("ultraembedded/core_axi_cache", "325f432856694a47bf2115436a8fcce4d35ad0be"),
    "femtorv": ("BrunoLevy/learn-fpga", "5c08c870315c09ccd9ec64ccde20ab3375b3f273"),
    "modexp": ("secworks/modexp", "7a3211e0008c7b77c295640079bf014bc57ac6d6"),
    "curve25519": ("secworks/curve25519", "53fc6c95f8f8c738f58f314c9e691480650df2aa"),
    "ascon": ("ascon/ascon-hardware", "0fcf0720b03bdb8b4c0c6cfadb110f33f7348fa9"),
}
_ACQUIRED = set()
FAMILIES = ("ibex", "dma", "spi", "aes", "accumulator", "packet")
CALIBRATION_FAMILIES = ("cvfpu", "dfdiv", "idma", "corundum", "jpeg", "nw")
CHECKS = {
    "ibex": ["Express shared operand selection, widened add/subtract and exact result slices.",
             "Express intermediate register enables and signed multiply/divide iteration.",
             "Express finish, hold and reset behavior without copying scalar gate cones."],
    "dma": ["Express descriptor length, burst/address progression and alignment handling.",
            "Express channel validity, buffering and response status.",
            "Preserve simultaneous handshakes, stalls, enable and reset priorities."],
    "spi": ["Express command/configuration decoding and segment counters.",
            "Express byte/word merging, selection and serial shifting.",
            "Express chip-select/clock timing, stall coordination and software reset."],
    "aes": ["Express byte substitution, row/column transforms and key addition.",
            "Express round-key expansion and shared forward/inverse operations.",
            "Express round state, handshake, clearing and error/control behavior."],
    "accumulator": ["Express widened addition and unsigned saturation at 65535.",
                    "Express bounded iteration and, when present, threshold termination.",
                    "Express cancellation priority, pause and held output validity."],
    "packet": ["Express bounded length, buffer addressing and checksum accumulation.",
               "Express collection followed by emission with exact last-beat behavior.",
               "Express cancel, backpressure and, when present, replay priority."],
}
COVERS = {
    "ibex": ["valid_o && !multdiv_ready_id_i"],
    "dma": ["m_axis_read_data_tvalid && !m_axis_read_data_tready"],
    "spi": ["active_o && tx_stall_o", "error_busy_o"],
    "aes": ["out_valid_o == 3'b011 && crypt_o == 3'b011 && out_ready_i == 3'b100"],
    "accumulator": ["out_valid && iterations > 1", "busy && pause", "out_valid && !out_ready"],
    "packet": ["out_valid && !out_ready", "out_last"],
}


def acquire(cache: Path, name: str) -> Path:
    repo, revision = SOURCES[name]
    root = cache.resolve() / name / revision
    if root in _ACQUIRED:
        return root
    if root.is_dir():
        _ACQUIRED.add(root)
        return root
    # Extract regular source files only, never links or archive-controlled paths.
    with tempfile.TemporaryFile() as archive:
        with urllib.request.urlopen(f"https://codeload.github.com/{repo}/tar.gz/{revision}", timeout=120) as stream:
            shutil.copyfileobj(stream, archive)
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r:gz") as tar:
            for member in tar:
                relative = Path(*Path(member.name).parts[1:])
                if not member.isfile() or relative.is_absolute() or ".." in relative.parts:
                    continue
                dest = root / relative
                if not dest.resolve().is_relative_to(root):
                    raise DatasetError("source cache contains an escaping symlink")
                dest.parent.mkdir(parents=True, exist_ok=True)
                with tar.extractfile(member) as src, dest.open("wb") as target:
                    shutil.copyfileobj(src, target)
                dest.chmod(0o755 if member.mode & 0o111 else 0o644)
    _ACQUIRED.add(root)
    return root


def included_headers(root: Path, files: list[str], directories: list[str]) -> list[str]:
    """Record only referenced include files, including conditional headers."""
    pending, seen = list(files), set(files)
    while pending:
        source = root / pending.pop()
        for name in re.findall(r'`include\s+"([^"]+)"', source.read_text(errors='replace')):
            candidates = [source.parent / name, *[root / d / name for d in directories]]
            target = next((p for p in candidates if p.is_file()), None)
            if target is not None:
                relative = str(target.relative_to(root))
                if relative not in seen:
                    seen.add(relative); pending.append(relative)
    return sorted(seen - set(files))


def recipes(cache: Path, family: str):
    constructed = family in {"accumulator", "packet"}
    source_name = "axi" if family == "dma" else "opentitan" if family in {"spi", "aes"} else family
    root = PACKAGE_DIR / "hard" if constructed else acquire(cache, source_name)
    frontend, includes, parameters = "verilog", [], {}
    if family == "ibex":
        shutil.copyfile(PACKAGE_DIR / "hard/ibex_closed.sv", root / "ibex_closed.sv")
        files = ["rtl/ibex_pkg.sv", "rtl/ibex_multdiv_slow.sv", "ibex_closed.sv"]
        includes = ["vendor/lowrisc_ip/ip/prim/rtl"]
        top, clock, reset, active, frontend = "ibex_closed", "clk_i", "rst_ni", 0, "slang"
    elif family == "dma":
        files = ["rtl/axi_dma_rd.v"]
        top, clock, reset, active = "axi_dma_rd", "clk", "rst", 1
        parameters = {"AXI_DATA_WIDTH": 32, "AXI_ADDR_WIDTH": 16, "LEN_WIDTH": 16, "AXI_MAX_BURST_LEN": 4,
                      "AXI_ID_WIDTH": 4, "TAG_WIDTH": 4, "ENABLE_UNALIGNED": 1}
    elif family == "spi":
        shutil.copyfile(PACKAGE_DIR / "hard/spi_closed.sv", root / "spi_closed.sv")
        files = ["hw/ip/prim/rtl/prim_util_pkg.sv", "hw/ip/spi_host/rtl/spi_host_cmd_pkg.sv"]
        files += ["hw/ip/prim/rtl/prim_packer_fifo.sv", "hw/ip/prim_generic/rtl/prim_flop_en.sv",
                  "hw/ip/prim_generic/rtl/prim_flop.sv", "hw/ip/prim/rtl/prim_fifo_sync_cnt.sv", "hw/ip/prim/rtl/prim_fifo_sync.sv"]
        files += [f"hw/ip/spi_host/rtl/spi_host_{n}.sv" for n in
                  ("byte_merge", "byte_select", "shift_register", "fsm", "core", "command_queue")]
        files += ["spi_closed.sv"]
        top, clock, reset, active, frontend = "spi_closed", "clk_i", "rst_ni", 0, "slang"
        includes = ["hw/ip/prim/rtl"]
    elif family == "aes":
        files = [f"hw/ip/{p}/rtl/{n}.sv" for p, n in (
            ("prim", "prim_util_pkg"), ("prim", "prim_mubi_pkg"), ("prim", "prim_cipher_pkg"),
            ("entropy_src", "entropy_src_pkg"), ("csrng", "csrng_reg_pkg"), ("csrng", "csrng_pkg"),
            ("edn", "edn_pkg"), ("aes", "aes_reg_pkg"), ("aes", "aes_pkg"), ("aes", "aes_sbox_canright_pkg"))]
        files += ["hw/ip/prim_generic/rtl/prim_buf.sv", "hw/ip/prim/rtl/prim_sec_anchor_buf.sv",
                  "hw/ip/prim_generic/rtl/prim_flop.sv", "hw/ip/prim/rtl/prim_sparse_fsm_flop.sv"]
        files += [f"hw/ip/aes/rtl/{n}.sv" for n in (
            "aes_sel_buf_chk", "aes_sbox_lut", "aes_sbox_canright", "aes_sbox", "aes_sub_bytes",
            "aes_shift_rows", "aes_mix_single_column", "aes_mix_columns", "aes_key_expand",
            "aes_cipher_control_fsm", "aes_cipher_control_fsm_n", "aes_cipher_control_fsm_p",
            "aes_cipher_control", "aes_cipher_core")]
        top, clock, reset, active, frontend = "aes_cipher_core", "clk_i", "rst_ni", 0, "slang"
        includes = ["hw/ip/prim/rtl"]
        parameters = {"SecMasking": 0, "SecSBoxImpl": "aes_pkg::SBoxImplLut"}
    else:
        files = [family + ".sv"]
        top, clock, reset, active = family, "clk", "rst", 1
    repo, revision = ("NetX constructed pilot", None) if constructed else SOURCES[source_name]
    for index in (0, 1):
        configuration = dict(parameters)
        if constructed:
            configuration["EARLY_EXIT" if family == "accumulator" else "RETRY"] = index
        if family == "aes":
            configuration["SecSBoxImpl"] = "aes_pkg::SBoxImplCanright" if index else "aes_pkg::SBoxImplLut"
        rec = {"family": family, "origin": "constructed" if constructed else "real",
               "axis": "state" if constructed else "boundary" if family in {"ibex", "aes"} else "control",
               "variant": "control" if index == 0 else "challenge",
               "pair_kind": "functional_extension" if constructed else "equivalent_implementation",
               "abstraction": CHECKS[family], "seed": 97173,
               "covers": COVERS[family],
               "share": bool(index) if family == "ibex" else False,
               "fsm_encoding": ("one-hot" if index == 0 else "binary") if family in {"dma", "spi"} else "none"}
        if family == "spi":
            rec["fsm_registers"] = ["u_core.u_fsm.state_q"]
        if family == "dma":
            # Both controller states are one bit and Yosys deliberately will
            # not recode them. Use a real, single-parameter functional gradient.
            configuration["ENABLE_UNALIGNED"] = index
            rec["fsm_encoding"] = "none"
            rec["pair_kind"] = "functional_extension"
        if family == "aes":
            rec["variation"] = "Equivalent LUT versus composite-field S-box; a representation control, not an isolated sharing intervention."
        licenses = [] if constructed else [str(p.relative_to(root)) for p in root.glob("LICENSE*") if p.is_file()]
        headers = included_headers(root, files, includes)
        recipe = {"schema_version": 1, "mode": "sequential-recovery", "id": family + "_" + rec["variant"],
                  "project": {"name": family, "upstream_url": "local:NetX" if constructed else "https://github.com/" + repo,
                              "revision": revision},
                  "source": {"top": top, "frontend": frontend, "verilog_files": files,
                             "files": sorted(set(files + licenses + headers)), "include_dirs": includes,
                             "defines": ["SYNTHESIS"], "parameters": configuration},
                  "formal": {"clock": clock, "reset": reset, "reset_active": active,
                             "expected": "equivalent", "proof_timeout_seconds": 1800}, "recovery": rec}
        yield root, recipe


def prepare_pilot(cache: Path, output: Path, families=FAMILIES, *, prepare_only=False):
    """Each per-sample build.json is authoritative, including failed attempts."""
    rows = []
    for family in families:
        for source, recipe in recipes(cache, family):
            sample = output / recipe["id"]
            if sample.exists():
                rows.append(json.loads((sample / "evaluator/build.json").read_text()))
                continue
            try:
                build_recovery(recipe, source, output, prepare_only=prepare_only)
            except DatasetError:
                pass
            row = json.loads((sample / "evaluator/build.json").read_text())
            rows.append(row)
            print(recipe["id"], row["status"], row.get("reason", ""), flush=True)
    return rows


def calibration_recipes(cache: Path, family: str):
    """Twelve calibration inputs; source and parameter choices live here."""
    if family == 'jpeg':
        # The full pinned kernel calls exit() on malformed runtime input.
        # Bambu 2024.10 lowers it to a simulation-only DPI/$finish component,
        # while synthesis acknowledges and continues. Dropping that path or
        # substituting the IDCT subkernel would change the selected function.
        raise DatasetError('CHStone JPEG requires a synthesizable error/termination contract: '
                           'Bambu 2024.10 removes the full kernel exit() behavior during synthesis')
    if family == 'nw':
        from .hls import bambu_nw
        native = acquire(cache, 'machsuite')
        for index in (0, 1):
            root, validation = bambu_nw(native, index)
            yield root, {'schema_version':1, 'id':f'nw_{index}', 'mode':'sequential-recovery',
                'project':{'name':'MachSuite', 'upstream_url':'https://github.com/breagen/MachSuite',
                           'revision':SOURCES['machsuite'][1]},
                'source':{'top':'nw_closed', 'original_module':'needwun',
                          'verilog_files':['nw_runtime.v','nw_closed.sv'],
                          'files':['nw_runtime.v','nw_closed.sv','nw.c','nw.h','netx_nw.c','testbench.sv','hls.log','simulation.log','LICENSE'],
                          'parameters':{}, 'defines':[], 'include_dirs':[]},
                'formal':{'clock':'clk','reset':'rst','reset_active':0,'expected':'equivalent','proof_timeout_seconds':1800},
                'recovery':{'family':'nw','origin':'real','axis':'state','variant':str(index),
                            'pair_kind':'functional_extension','seed':97173,'require_functional_test':True,'mapping':'simple',
                            'hls_validation':validation,
                            'abstraction':['Express the dynamic-programming score recurrence and its boundary initialization.',
                                           'Express runtime sequence reads, score/trace memories, traceback and output padding.',
                                           'Express start/done, loop progression, tie-breaking, reset and exact cycle behavior without copied gate cones.']}}
        return
    if family == 'dfdiv':
        from .hls import polyphony_chstone, test_native
        native = acquire(cache, 'chstone')
        port = acquire(cache, 'polyphony')
        for index in (0,1):
            test_native(native, 'dfdiv', index)
            root, validation = polyphony_chstone(port, 'dfdiv', index)
            yield root, {'schema_version':1, 'id':f'dfdiv_{index}', 'mode':'sequential-recovery',
                'project':{'name':'CHStone/Polyphony', 'upstream_url':'https://github.com/polyphony-dev/polyphony',
                           'revision':SOURCES['polyphony'][1]},
                'source':{'top':'DFDIV_0', 'original_module':'DFDIV.dfdiv_main',
                          'verilog_files':['DFDIV_0.v'], 'files':['DFDIV_0.v','kernel.py','test.v','hls.log','LICENSE'],
                          'parameters':{}, 'defines':[], 'include_dirs':[]},
                'formal':{'clock':'clk','reset':'rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
                'recovery':{'family':'dfdiv','origin':'real','axis':'boundary','variant':str(index),
                            'pair_kind':'functional_extension', 'seed':97173, 'require_functional_test':True, 'mapping':'simple',
                            'variation':'Default versus sequential HLS scheduling; exact-cycle behavior has a separate reference for each.',
                            'hls_validation':validation,
                            'abstraction':['Express binary64 division, exponent/significand normalization and quotient correction.',
                                           'Express rounding, NaN, infinity, zero and denormal handling.',
                                           'Express operand/result handshakes, held data, iteration and reset without residual arithmetic gate networks.']}}
        return
    source_name = 'cvfpu' if family=='cvfpu_narrow' else family
    if family in {"dfdiv", "jpeg"}:
        source_name = "chstone"
    if family == "nw":
        source_name = "machsuite"
    root = acquire(cache, source_name)
    if family in {"cvfpu", "cvfpu_narrow"}:
        # v1.21.0 lzc has a restrictive header. v1.37.0 retains the interface
        # under an explicit SHL license; freeze this actual dependency too.
        common = acquire(cache, "common_cells")
        dependency = root / "netx_common_cells"
        shutil.copytree(common, dependency, dirs_exist_ok=True)
        files = ["netx_common_cells/src/cf_math_pkg.sv", "src/fpnew_pkg.sv",
                 "netx_common_cells/src/lzc.sv", "vendor/cvw/fma/fmalza.sv",
                 "src/fpnew_classifier.sv", "src/fpnew_rounding.sv", "src/fpnew_fma_multi.sv"]
        includes = ["netx_common_cells/include"]
        top, mode, frontend = "fpnew_fma_multi", "combinational-recovery", "slang"
        # Retain format interaction while testing whether smaller significands
        # make the gold proof feasible. These are additional size-calibration
        # candidates of the same fpnew_fma_multi mother, not new mother designs.
        masks = (3, 7) if family=='cvfpu_narrow' else (21, 31)
        configurations = [{"FpFmtConfig": mask, "NumPipeRegs": 0} for mask in masks]
        checks = ["Express fused multiply/add alignment, cancellation and normalization at each enabled precision.",
                  "Express rounding and exceptional values, including all flags and format conversions.",
                  "Express operation selection and all handshake/tag/auxiliary outputs; no retained arithmetic gate cones."]
    elif family == "corundum":
        files, includes = ["fpga/common/rtl/tx_engine.v"], []
        top, mode, frontend = "tx_engine", "sequential-recovery", "verilog"
        configurations = [{"DESC_TABLE_SIZE": size} for size in (8, 32)]
        checks = ["Express descriptor allocation, length/address updates and DMA request handling.",
                  "Express outstanding transaction accounting and completion/descriptor ordering.",
                  "Express simultaneous handshakes, stalls, checksum/timestamp handling and reset priorities."]
    elif family == "idma":
        files, includes = prepare_idma(root, cache)
        top, mode, frontend = "idma_backend_synth_rw_axi", "sequential-recovery", "slang"
        configurations = [{"DataWidth": 32, "AddrWidth": 32, "TFLenWidth": 32,
                           "NumAxInFlight": count, "BufferDepth": 3, "ErrorHandling": 1,
                           "HardwareLegalizer": 1} for count in (3, 8)]
        checks = ["Express source/destination address and length progression, burst splitting and unaligned shifts.",
                  "Express in-flight transaction accounting and ordered data buffering.",
                  "Express every AXI handshake, error response, stall and reset update without copied gate cones."]
    else:
        raise DatasetError(f"calibration source adapter not implemented: {family}")
    for i, parameters in enumerate(configurations):
        extra = included_headers(root, files, includes)
        licenses = [str(p.relative_to(root)) for p in root.glob("LICENSE*") if p.is_file()]
        if family in {"cvfpu", "cvfpu_narrow"}:
            licenses += [str(p.relative_to(root)) for p in (root / "netx_common_cells").glob("LICENSE*") if p.is_file()]
        repo, revision = SOURCES[source_name]
        yield root, {"schema_version": 1, "id": f"{family}_{i}", "mode": mode,
            "project": {"name": source_name, "upstream_url": "https://github.com/" + repo, "revision": revision},
            "source": {"top": top, "verilog_files": files, "files": sorted(set(files + extra + licenses)),
                       "include_dirs": includes, "defines": ["SYNTHESIS"], "frontend": frontend,
                       "parameters": parameters, "original_module": "idma_backend_rw_axi" if family == "idma" else top},
            "formal": {"clock": "clk" if family == "corundum" else "clk_i" if family == "idma" else None,
                       "reset": "rst" if family == "corundum" else "rst_ni" if family == "idma" else None,
                       "reset_active": 0 if family == "idma" else 1,
                       "input_constraints": [{"port": name, "values": [f for f in range(5) if parameters['FpFmtConfig'] & (1 << (4-f))]}
                                             for name in ('src_fmt_i', 'src2_fmt_i', 'dst_fmt_i')] if family in {'cvfpu','cvfpu_narrow'} else [],
                       "expected": "equivalent", "proof_timeout_seconds": 1800},
            "recovery": {"family": family, "origin": "real", "axis": "boundary" if family in {"cvfpu","cvfpu_narrow"} else "control",
                         "variant": str(i), "pair_kind": "functional_extension", "abstraction": checks,
                         "require_functional_test": True, "seed": 97173}}


def prepare_calibration(cache: Path, output: Path, families=CALIBRATION_FAMILIES, *, prepare_only=False):
    """Resume the fixed cohort using only existing build outputs as evidence."""
    from . import calibration_validation
    from .recovery import qualify_prepared
    from .builder import write_json
    rows = []
    for family in families:
        pending = [i for i in (0, 1) if not (output/f'{family}_{i}/evaluator/build.json').exists()]
        if pending:
            try:
                for source, recipe in calibration_recipes(cache, family):
                    sample = output/recipe['id']
                    if (sample/'evaluator/build.json').exists():
                        continue
                    try:
                        build_recovery(recipe, source, output, prepare_only=True)
                    except DatasetError:
                        # build_recovery preserves the actual failing phase.
                        if not (sample/'evaluator/build.json').exists():
                            raise
            except (DatasetError, OSError, subprocess.SubprocessError) as exc:
                for i in pending:
                    report = output/f'{family}_{i}/evaluator/build.json'
                    if not report.exists():
                        report.parent.mkdir(parents=True, exist_ok=True)
                        write_json(report, {'status':'source_preparation_error', 'family':family,
                                            'variant':str(i), 'reason':str(exc), 'proof':{'status':'NOT_RUN'}})
        for i in (0, 1):
            sample = output/f'{family}_{i}'
            report = sample/'evaluator/build.json'
            row = json.loads(report.read_text())
            if row['status']=='prepared':
                if 'functional_test' not in row:
                    test = {'cvfpu':calibration_validation.fma, 'cvfpu_narrow':calibration_validation.fma, 'idma':calibration_validation.idma,
                            'corundum':calibration_validation.corundum}.get(family)
                    if test:
                        test(sample)
                        row = json.loads(report.read_text())
                if row.get('functional_test', {}).get('status')!='PASS':
                    row['status']='functional_test_failed'
                    write_json(report,row)
                elif not prepare_only:
                    row=qualify_prepared(sample,timeout=1800)
            rows.append(row)
            print(sample.name,row['status'],row.get('reason',''),flush=True)
    return rows


def prepare_idma(root: Path, cache: Path):
    """Generate the upstream AXI backend and use its flattened synthesis interface."""
    dependencies = ["idma_common_cells", "pulp_axi", "axi_stream", "obi", "tech_cells_generic"]
    for name in dependencies:
        shutil.copytree(acquire(cache, name), root / "netx_deps" / name, dirs_exist_ok=True)
    generated = root / "target/rtl"
    generated.mkdir(parents=True, exist_ok=True)
    inc = generated / "include/idma"
    inc.mkdir(parents=True, exist_ok=True)
    for entity, name in [("transport", "idma_transport_layer"), ("legalizer", "idma_legalizer"),
                         ("backend", "idma_backend"), ("synth_wrapper", "idma_backend_synth"), ("dmopc", "dmopc")]:
        template = root / (f"src/backend/tpl/{name}.sv.tpl" if entity != "dmopc" else "src/include/idma/tpl/dmopc.svh.tpl")
        command = [sys.executable, str(root / "util/gen_idma.py"), "--entity", entity, "--ids", "rw_axi",
                   "--db", *map(str, sorted((root / "src/db").glob("*.yml"))), "--tpl", str(template)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=120)
        if result.returncode:
            raise DatasetError("iDMA upstream generator failed: " + result.stderr[-2000:])
        text = result.stdout
        if entity == "synth_wrapper":
            # This pinned upstream wrapper omits req.user while its backend uses
            # it for AWUSER. Expose the missing runtime input; never zero an X.
            anchor = "    input  logic                   req_valid_i,"
            if text.count(anchor) != 1 or text.count("    // flatten structs") != 1:
                raise DatasetError("iDMA synthesis wrapper layout changed")
            text = text.replace(anchor, "    input  user_t                  req_user_i,\n" + anchor)
            text = text.replace("    // flatten structs", "    assign idma_req.user = req_user_i;\n\n    // flatten structs")
        (generated / (name + ".sv") if entity != "dmopc" else inc / "dmopc.svh").write_text(text)
    result = subprocess.run([sys.executable, "-m", "peakrdl", "raw-header", str(root / "src/frontend/reg/idma_reg.rdl"),
                             "--template", str(root / "src/frontend/reg/tpl/compute.svh.tpl"), "-o", str(inc / "compute.svh")],
                            capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise DatasetError("iDMA compute header generation failed: " + result.stderr[-2000:])
    prefixes = ["netx_deps/" + n for n in dependencies]
    includes = ["src/include", "target/rtl/include"] + [p + "/include" for p in prefixes if (root / p / "include").is_dir()]
    files = ["netx_deps/idma_common_cells/src/cc_pkg.sv", "netx_deps/pulp_axi/src/axi_pkg.sv",
             "netx_deps/obi/src/obi_pkg.sv", "src/idma_pkg.sv", "src/idma_float_pkg.sv"]
    for pattern in ("netx_deps/idma_common_cells/src/*.sv", "netx_deps/tech_cells_generic/src/rtl/*.sv", "src/backend/*.sv", "target/rtl/*.sv"):
        files += [str(p.relative_to(root)) for p in sorted(root.glob(pattern)) if str(p.relative_to(root)) not in files]
    return files, includes
