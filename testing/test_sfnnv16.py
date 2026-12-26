"""SFNNv16 (Stockfish 19) loader and sole-backend validation.

Run with the official Stockfish 19 default network available at the repository
root (or pass --net). Covers:
  * official network loads through UCI EvalFile;
  * malformed version/hash/architecture/description/LEB/payload/trailing data
    are rejected;
  * every failed replacement preserves the previously active SFNNv16 network;
  * legacy SFNNv10 networks/UCI options are absent and rejected.

Usage:
    py testing/test_sfnnv16.py
"""
from __future__ import annotations

import argparse
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / ("Hypersion.exe" if sys.platform == "win32" else "Hypersion")
FEN = "r1bq1rk1/ppp2ppp/2np1n2/4p3/2B1P3/2NP1N2/PPP2PPP/R1BQ1RK1 w - - 4 8"
THREAT_DIM, PP_DIM, L1, PSQT_BUCKETS = 59808, 4560, 1024, 8
FC_STACK_BYTES = 4 + 32 * 4 + 32 * 1024 + 32 * 4 + 32 * 64 + 4 + 128


def run_engine(commands: str, timeout: int = 120) -> str:
    result = subprocess.run(
        [str(ENGINE)],
        input=commands,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        cwd=str(ROOT),
    )
    return result.stdout + "\n" + result.stderr


def static_evals(out: str) -> list[int]:
    return [
        int(line.split(":", 1)[1].strip())
        for line in out.splitlines()
        if "static eval (cp)" in line
    ]


def skip_leb(buf: bytearray, pos: int) -> int:
    assert bytes(buf[pos:pos + 17]) == b"COMPRESSED_LEB128", "bad fixture layout"
    (size,) = struct.unpack_from("<I", buf, pos + 17)
    return pos + 21 + size


def layer0_offset(buf: bytearray, desc_len: int) -> int:
    p = 12 + desc_len + 4          # header + description + FT hash
    p = skip_leb(buf, p)           # FT bias
    p += THREAT_DIM * L1           # FullThreats raw i8 weights
    p = skip_leb(buf, p)           # FullThreats PSQT
    p += PP_DIM * L1               # PP raw i8 weights
    p = skip_leb(buf, p)           # PP PSQT
    p = skip_leb(buf, p)           # HalfKAv2_hm weights
    p = skip_leb(buf, p)           # HalfKAv2_hm PSQT
    return p


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--exe",
        type=Path,
        default=ROOT / ("Hypersion.exe" if sys.platform == "win32" else "Hypersion"),
    )
    parser.add_argument(
        "--net",
        type=Path,
        default=ROOT / "nn-1a298aa575a0.nnue",
    )
    args = parser.parse_args()

    global ENGINE
    ENGINE = args.exe.resolve()
    net = args.net.resolve()
    if not ENGINE.is_file():
        print(f"ERROR: engine not found: {ENGINE}")
        return 1
    if not net.is_file():
        fallback = Path(r"C:\Engine\research\nn-1a298aa575a0.nnue")
        if fallback.is_file():
            net = fallback
        else:
            print(f"ERROR: official SF19 network not found: {net}")
            return 1

    raw = bytearray(net.read_bytes())
    desc_len = struct.unpack_from("<I", raw, 8)[0]
    l0 = layer0_offset(raw, desc_len)
    assert len(raw) == l0 + 8 * FC_STACK_BYTES, "unexpected official network size/layout"

    # (label, mutated bytes, expected error substring)
    mutations: list[tuple[str, bytearray, str]] = []

    b = bytearray(raw)
    b[0] ^= 0xFF
    mutations.append(("bad-version", b, "only Stockfish 19 SFNNv16 is supported"))

    b = bytearray(raw)
    b[4] ^= 0xFF
    mutations.append(("bad-network-hash", b, "network hash mismatch"))

    b = bytearray(raw)
    b[12 + desc_len] ^= 0xFF
    mutations.append(("bad-ft-hash", b, "feature transformer hash"))

    b = bytearray(raw[:12 + 40])
    mutations.append(("truncated-description", b, "description truncated"))

    b = bytearray(raw)
    b[12 + desc_len + 4] ^= 0xFF
    mutations.append(("bad-leb-magic", b, "ft bias"))

    b = bytearray(raw[:12 + desc_len + 4 + 17 + 4 + 10])
    mutations.append(("truncated-leb-payload", b, "ft bias"))

    b = bytearray(raw)
    b[l0] ^= 0xFF
    mutations.append(("bad-layer-stack-hash", b, "layer stack hash"))

    b = bytearray(raw[: len(raw) // 2])
    mutations.append(("truncated-network-payload", b, "invalid or incompatible network"))

    b = bytearray(raw) + b"\x00"
    mutations.append(("trailing-byte", b, "trailing bytes"))

    with tempfile.TemporaryDirectory(prefix="hyp_sfnnv16_") as td:
        td_path = Path(td)
        # Load the official network once, then attempt every malformed
        # replacement in the same engine process.
        commands = [
            "uci",
            f"setoption name EvalFile value {net.as_posix()}",
            "isready",
            f"position fen {FEN}",
            "eval",
        ]
        for label, data, _ in mutations:
            path = td_path / f"{label}.nnue"
            path.write_bytes(data)
            commands += [
                f"setoption name EvalFile value {path.as_posix()}",
                "isready",
                f"position fen {FEN}",
                "eval",
            ]
        commands += ["quit"]
        out = run_engine("\n".join(commands) + "\n", timeout=180)

        if "nnue_sf19: loaded SFNNv16 network" not in out:
            print("FAIL: official SFNNv16 network did not load")
            print(out[:3000])
            return 1
        values = static_evals(out)
        if len(values) != 1 + len(mutations):
            print(f"FAIL: expected {1 + len(mutations)} eval values, got {len(values)}")
            print(out[-3000:])
            return 1
        expected = values[0]
        if any(v != expected for v in values):
            print(f"FAIL: failed reload changed active evaluation: {values}")
            return 1
        for label, _, needle in mutations:
            if needle not in out:
                print(f"FAIL: {label} did not report {needle!r}")
                return 1
            if label == "truncated-network-payload" and (
                f"invalid or incompatible network {td_path.as_posix()}/{label}.nnue" not in out
            ):
                print(f"FAIL: {label} missing rejection context")
                return 1
        print(
            f"PASS: official SFNNv16 load + {len(mutations)} malformed cases rejected; "
            f"active eval preserved ({expected} cp)"
        )

    # Default backend check: plain startup must auto-load SFNNv16 and produce
    # the same evaluation as an explicit EvalFile load.
    out = run_engine(
        "\n".join(
            [
                "uci",
                "isready",
                f"position fen {FEN}",
                "eval",
                f"setoption name EvalFile value {net.as_posix()}",
                f"position fen {FEN}",
                "eval",
                "quit",
            ]
        )
        + "\n"
    )
    dv = static_evals(out)
    if "default nn-1a298aa575a0.nnue" not in out:
        print("FAIL: UCI option default is not the official SF19 network")
        return 1
    if "option name EvalFileSmall" in out or "option name EvalUseSmallOnly" in out:
        print("FAIL: legacy SFNNv10 UCI options are still advertised")
        return 1
    if len(dv) != 2 or dv[0] != dv[1]:
        print(f"FAIL: default startup did not use SFNNv16: {dv}")
        return 1
    print(f"PASS: SFNNv16 is the sole NNUE backend and startup default (eval {dv[0]} cp)")

    # Single-backend guard: any non-SFNNv16 file (including legacy SFNNv10
    # format headers) must be rejected without changing the active evaluation.
    with tempfile.TemporaryDirectory(prefix="hyp_nonsf19_") as td:
        legacy = Path(td) / "legacy-sfnnv10-like.nnue"
        legacy.write_bytes(struct.pack("<III", 0x6A448A00, 0x8F2344B8, 0) + b"\x00" * 64)
        out = run_engine(
            "\n".join(
                [
                    "uci",
                    f"position fen {FEN}",
                    "eval",
                    f"setoption name EvalFile value {legacy.as_posix()}",
                    "isready",
                    f"position fen {FEN}",
                    "eval",
                    "quit",
                ]
            )
            + "\n"
        )
        vals = static_evals(out)
        if len(vals) != 2 or vals[0] != vals[1]:
            print(f"FAIL: non-SFNNv16 network changed active SF19 evaluation: {vals}")
            return 1
        if "rejected non-SFNNv16 network" not in out:
            print("FAIL: non-SFNNv16 network was not explicitly rejected")
            return 1
        if "nnue arch:" in out or "incompatible architecture" in out:
            print("FAIL: legacy SFNNv10 code path still appears active")
            return 1
        print("PASS: non-SFNNv16/legacy network rejected; SFNNv16 stays active")

    # A missing network path must report an open failure, not a format
    # rejection, and must leave the active SFNNv16 network untouched.
    with tempfile.TemporaryDirectory(prefix="hyp_missing_net_") as td:
        missing = Path(td) / "does-not-exist.nnue"
        out = run_engine(
            "\n".join(
                [
                    "uci",
                    f"position fen {FEN}",
                    "eval",
                    f"setoption name EvalFile value {missing.as_posix()}",
                    "isready",
                    f"position fen {FEN}",
                    "eval",
                    "quit",
                ]
            )
            + "\n"
        )
        vals = static_evals(out)
        if len(vals) != 2 or vals[0] != vals[1]:
            print(f"FAIL: missing network changed active SF19 evaluation: {vals}")
            return 1
        if "cannot open" not in out:
            print("FAIL: missing network did not report an open failure")
            return 1
        if "rejected non-SFNNv16 network" in out:
            print("FAIL: missing network was misreported as a format rejection")
            return 1
        print("PASS: missing network reports open failure; SFNNv16 stays active")

    return 0


if __name__ == "__main__":
    sys.exit(main())
