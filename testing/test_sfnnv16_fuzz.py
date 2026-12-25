#!/usr/bin/env python3
"""Deterministic malformed-SFNNv16 parser/fuzz test for Hypersion.

Complements testing/test_sfnnv16.py (9 malformed full-network cases) with a
larger corpus of small, structured and randomly mutated SFNNv16 headers /
description / LEB128 blocks, plus deep fixtures derived from the official
network that reach every parse_stage (threat/pawn-pair/PSQ blocks, all eight
layer stacks, trailing-byte rejection).  Every fixture is offered to the
running engine through UCI EvalFile in one process; every fixture must be
rejected, the previously loaded official network must stay active (identical
eval), and the process must exit cleanly without any sanitizer report (run
with the ASan/UBSan debug build to exercise that path).
"""
from __future__ import annotations

import argparse
import random
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_EXE = ROOT / ("Hypersion.exe" if sys.platform == "win32" else "Hypersion")
FEN = "r1bq1rk1/ppp2ppp/2np1n2/4p3/2B1P3/2NP1N2/PPP2PPP/R1BQ1RK1 w - - 4 8"
SF19_VERSION = 0x6A448AFA
SF19_NET_HASH = 0xA85B2205
SF19_FT_HASH = 0xCB685313
MAGIC = b"COMPRESSED_LEB128"

SANITIZER_MARKERS = (
    "AddressSanitizer",
    "UndefinedBehaviorSanitizer",
    "LeakSanitizer",
    "runtime error:",
    "SUMMARY: AddressSanitizer",
)


def read_prefix(net: Path) -> tuple[bytes, int, int]:
    """Return (official prefix through FT bias LEB block, desc_len, l0)."""
    with net.open("rb") as f:
        hdr = f.read(12)
        if len(hdr) != 12:
            raise RuntimeError("network too short")
        version, net_hash, desc_len = struct.unpack("<III", hdr)
        if (version, net_hash) != (SF19_VERSION, SF19_NET_HASH):
            raise RuntimeError("fixture requires the official SF19 network")
        head_len = 12 + desc_len + 4 + 17 + 4
        f.seek(0)
        head = f.read(head_len)
        if len(head) != head_len:
            raise RuntimeError("network header truncated")
        if head[12 + desc_len + 4:12 + desc_len + 4 + 17] != MAGIC:
            raise RuntimeError("unexpected FT bias LEB magic")
        l1_len = struct.unpack_from("<I", head, head_len - 4)[0]
        l0 = head_len + l1_len
        f.seek(0)
        prefix = f.read(l0)
    if len(prefix) != l0:
        raise RuntimeError("network FT bias block truncated")
    return prefix, desc_len, l0


def leb_block(payload: bytes, size_override: int | None = None) -> bytes:
    size = len(payload) if size_override is None else size_override
    return MAGIC + struct.pack("<I", size) + payload


def build_cases(
    prefix: bytes, desc_len: int, rng: random.Random, random_cases: int
) -> list[tuple[str, bytes, str | None]]:
    ver, net_hash, _ = struct.unpack_from("<III", prefix, 0)
    desc = prefix[12:12 + desc_len]
    desc_end = 12 + desc_len

    def header(v: int = ver, h: int = net_hash, dl: int = desc_len) -> bytes:
        return struct.pack("<III", v, h, dl)

    cases: list[tuple[str, bytes, str | None]] = []

    for i, v in enumerate((0, 0x6A448A00, 0x6A448AF9, 0x6A448AFB, 0xFFFFFFFF)):
        cases.append((f"bad-version-{i}", struct.pack("<III", v, net_hash, desc_len), None))
    for i, h in enumerate((0, 0xA85B2204, 0xA85B2206, 0xFFFFFFFF)):
        cases.append((f"bad-net-hash-{i}", struct.pack("<III", ver, h, desc_len), None))

    # Description size edge cases with deliberately short payloads.
    for dl in (0, 1, 83, 85, 100, 101, 4096, 4097, 0xFFFFFFFF):
        payload = b"A" * 100
        cases.append((f"desc-size-{dl}", struct.pack("<III", ver, net_hash, dl) + payload, None))

    # Binary / NUL-heavy description of the official length: parser must treat
    # it as opaque bytes, then reach the truncated threat-weight payload.
    for idx, fill in enumerate((b"\x00", b"\xff", b" A\x00B\x7f")):
        new_desc = (fill * ((desc_len // len(fill)) + 1))[:desc_len]
        cases.append((f"binary-desc-{idx}", header() + new_desc + prefix[desc_end:],
                      "threat raw weights"))

    ft_hash_pos = desc_end
    for idx, val in enumerate((0, 0xCB685312, 0xCB685314, 0xFFFFFFFF)):
        b = bytearray(prefix)
        struct.pack_into("<I", b, ft_hash_pos, val)
        cases.append((f"bad-ft-hash-{idx}", bytes(b), "feature transformer hash"))

    magic_pos = ft_hash_pos + 4
    for idx, off in enumerate((0, 1, 7, 16)):
        b = bytearray(prefix)
        b[magic_pos + off] ^= 0xFF
        cases.append((f"bad-leb-magic-{idx}", bytes(b), "ft bias"))
    b = bytearray(prefix)
    b[magic_pos:magic_pos + 17] = MAGIC.lower()
    cases.append(("lowercase-leb-magic", bytes(b), "ft bias"))

    # LEB128 block-size and payload pathologies.  Each case reuses the valid
    # header/description/FT-hash prefix and swaps or extends the FT bias block.
    hdr_ft = prefix[:magic_pos]
    cases += [
        ("leb-size-zero-empty", hdr_ft + leb_block(b"", 0), "ft bias"),
        ("leb-size-zero-with-bytes", hdr_ft + leb_block(b"\x00" * 8, 0), "ft bias"),
        ("leb-size-short-4", hdr_ft + leb_block(b"\x80" * 4, 4), "ft bias"),
        ("leb-size-short-5", hdr_ft + leb_block(b"\x80" * 4 + b"\x00", 5), "ft bias"),
        ("leb-size-max-truncated", hdr_ft + leb_block(b"\x00" * 64, 0xFFFFFFFF), "ft bias"),
        ("leb-size-max-with-small-payload", hdr_ft + leb_block(b"\x00" * 1024, 0xFFFFFFFF), "ft bias"),
        ("leb-size-underreported", hdr_ft + leb_block(b"\x00" * 1024 + b"\x00" * 64, 1024),
         "threat raw weights"),
        ("leb-size-overreported", hdr_ft + leb_block(b"\x00" * 1024 + b"\x00" * 64, 1088),
         "ft bias"),
        ("leb-zero-1024", hdr_ft + leb_block(b"\x00" * 1024), "threat raw weights"),
        ("leb-overlong-terminated", hdr_ft + leb_block(b"\x80" * 5 + b"\x00" + b"\x00" * 1023),
         "threat raw weights"),
    ]

    # Truncation sweep across header, description, hash, LEB magic/size/payload.
    for n in (0, 1, 3, 4, 7, 8, 11, 12, 13, 25, 95, 99, 100, 104, 112, 120,
              121, 500, 1000, 1643, 1644):
        n = min(n, len(prefix))
        cases.append((f"trunc-{n}", prefix[:n], None))
        if n > 0:
            cases.append((f"trunc-{n}-flip-last", prefix[:n - 1] + bytes([prefix[n - 1] ^ 0x5A]), None))

    # Deterministic random mutations of the valid prefix; all are necessarily
    # rejected because the prefix ends inside the required network payload.
    interesting = (0x00, 0x01, 0x7F, 0x80, 0xFE, 0xFF)
    for i in range(random_cases):
        b = bytearray(prefix)
        mode = rng.randrange(3)
        if mode == 0 and len(b) > 1:
            cut = rng.randrange(1, len(b))
            b = b[:cut]
        n_mut = rng.randint(1, 6)
        for _ in range(n_mut):
            if not b:
                break
            pos = rng.randrange(len(b))
            if rng.randrange(2):
                b[pos] ^= 1 << rng.randrange(8)
            else:
                b[pos] = rng.choice(interesting)
        cases.append((f"rand-{i}", bytes(b), None))

    return cases


def read_block_header(net: Path, offset: int) -> tuple[int, int]:
    """Return (payload_size, block_end) for an official LEB block at offset."""
    with net.open("rb") as f:
        f.seek(offset)
        head = f.read(21)
    if len(head) != 21 or head[:17] != MAGIC:
        raise RuntimeError(f"expected LEB block at offset {offset}")
    size = struct.unpack_from("<I", head, 17)[0]
    return size, offset + 21 + size


def sf19_layout(net: Path, l0: int) -> dict[str, int]:
    """Locate every structural boundary in the official 98.5 MB SFNNv16 file."""
    layout: dict[str, int] = {"ft_bias_end": l0}
    threat_psqt = l0 + 59808 * 1024
    size, end = read_block_header(net, threat_psqt)
    layout.update(threat_psqt=threat_psqt, threat_psqt_size=size, threat_psqt_end=end)
    pp_raw = end
    pp_psqt = pp_raw + 4560 * 1024
    size, end = read_block_header(net, pp_psqt)
    layout.update(pp_raw=pp_raw, pp_psqt=pp_psqt, pp_psqt_size=size, pp_psqt_end=end)
    psq_w = end
    size, end = read_block_header(net, psq_w)
    layout.update(psq_w=psq_w, psq_w_size=size, psq_w_end=end)
    psq_psqt = end
    size, end = read_block_header(net, psq_psqt)
    layout.update(psq_psqt=psq_psqt, psq_psqt_size=size, psq_psqt_end=end)
    stack_bytes = 4 + 128 + 32768 + 128 + 2048 + 4 + 128
    if net.stat().st_size != end + 8 * stack_bytes:
        raise RuntimeError("unexpected official SFNNv16 tail layout")
    layout.update(stacks=end, stack_bytes=stack_bytes, full_size=end + 8 * stack_bytes)
    return layout


def build_deep_specs(
    layout: dict[str, int],
) -> list[tuple[str, int, int | None, bytes, bytes, str]]:
    """Fixtures represented as (label, cut, patch_at, patch, append, stage).

    Deep fixtures are streamed from the official file one at a time so the
    ~98 MB payloads are never retained in memory together.
    """
    specs: list[tuple[str, int, int | None, bytes, bytes, str]] = []

    def add(label: str, cut: int, stage: str, patch_at: int | None = None,
            patch: bytes = b"", append: bytes = b"") -> None:
        specs.append((f"deep-{label}", cut, patch_at, patch, append, stage))

    # Truncation right before each raw/LEB/stacks section.
    for label, off, stage in (
        ("trunc-threat-raw", layout["ft_bias_end"], "threat raw weights"),
        ("trunc-threat-psqt", layout["threat_psqt"], "threat psqt weights"),
        ("trunc-pp-raw", layout["pp_raw"], "pawn-pair raw weights"),
        ("trunc-pp-psqt", layout["pp_psqt"], "pawn-pair psqt weights"),
        ("trunc-psq-w", layout["psq_w"], "halfkav2 weights"),
        ("trunc-psq-psqt", layout["psq_psqt"], "halfkav2 psqt"),
        ("trunc-stacks", layout["stacks"], "layer stack hash"),
        ("trunc-last-byte", layout["full_size"] - 1, "fc2 weights"),
    ):
        add(label, off, stage)

    # Deep LEB blocks: bad magic (cut after magic so no huge tail is written),
    # declared block size +/- 1 (stream boundary enforcement), valid-magic EOF.
    for label, base, size, end, stage in (
        ("threat-psqt", layout["threat_psqt"], layout["threat_psqt_size"],
         layout["threat_psqt_end"], "threat psqt weights"),
        ("pp-psqt", layout["pp_psqt"], layout["pp_psqt_size"],
         layout["pp_psqt_end"], "pawn-pair psqt weights"),
        ("psq-w", layout["psq_w"], layout["psq_w_size"],
         layout["psq_w_end"], "halfkav2 weights"),
        ("psq-psqt", layout["psq_psqt"], layout["psq_psqt_size"],
         layout["psq_psqt_end"], "halfkav2 psqt"),
    ):
        add(f"{label}-bad-magic", base + 17, stage, base, b"X" * 17)
        add(f"{label}-size-plus1", end + 1, stage, base + 17,
            struct.pack("<I", size + 1))
        add(f"{label}-size-minus1", end, stage, base + 17,
            struct.pack("<I", size - 1))

    # Layer-stack structural checks: truncation after each field of stack 0,
    # bad arch hash at first and last stack, and truncation between stacks.
    stack0 = layout["stacks"]
    sb = layout["stack_bytes"]
    fields = (
        (4, "fc0 bias"),
        (4 + 128, "fc0 weights"),
        (4 + 128 + 32768, "fc1 bias"),
        (4 + 128 + 32768 + 128, "fc1 weights"),
        (4 + 128 + 32768 + 128 + 2048, "fc2 bias"),
        (4 + 128 + 32768 + 128 + 2048 + 4, "fc2 weights"),
    )
    for delta, stage in fields:
        add(f"trunc-stack0-{stage.replace(' ', '-')}", stack0 + delta, stage)
    add("trunc-stack1-start", stack0 + sb, "layer stack hash")
    for idx in (0, 7):
        off = stack0 + idx * sb
        add(f"bad-arch-hash-stack{idx}", off + 4, "layer stack hash",
            off, b"\x00\x00\x00\x00")

    # Trailing bytes after a complete valid network must be rejected.
    add("trailing-zero", layout["full_size"], "trailing bytes",
        append=b"\x00")
    add("trailing-ff", layout["full_size"], "trailing bytes",
        append=b"\xff")
    return specs


def write_streamed_fixture(
    src: Path, dst: Path, cut: int, patch_at: int | None, patch: bytes,
    append: bytes, chunk_size: int = 1 << 20,
) -> None:
    def copy_range(out, start: int, end: int) -> None:
        if end < start:
            raise ValueError("invalid copy range")
        with src.open("rb") as fin:
            fin.seek(start)
            remaining = end - start
            while remaining:
                data = fin.read(min(chunk_size, remaining))
                if not data:
                    raise RuntimeError("unexpected EOF while building fixture")
                out.write(data)
                remaining -= len(data)

    with dst.open("wb") as out:
        if patch_at is None:
            copy_range(out, 0, cut)
        else:
            if patch_at < 0 or patch_at + len(patch) > cut:
                raise ValueError("patch outside fixture range")
            copy_range(out, 0, patch_at)
            out.write(patch)
            copy_range(out, patch_at + len(patch), cut)
        if append:
            out.write(append)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, default=DEFAULT_EXE)
    parser.add_argument("--net", type=Path, default=ROOT / "nn-1a298aa575a0.nnue")
    parser.add_argument("--random-cases", type=int, default=60)
    parser.add_argument("--seed", type=int, default=20261224)
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()

    exe = args.exe.resolve()
    net = args.net.resolve()
    if not exe.is_file():
        print(f"ERROR: engine not found: {exe}")
        return 1
    if not net.is_file():
        fallback = Path(r"C:\Engine\research\nn-1a298aa575a0.nnue")
        if fallback.is_file():
            net = fallback
        else:
            print(f"ERROR: official SF19 network not found: {net}")
            return 1

    prefix, desc_len, l0 = read_prefix(net)
    layout = sf19_layout(net, l0)
    rng = random.Random(args.seed)
    cases = build_cases(prefix, desc_len, rng, max(0, args.random_cases))
    deep_specs = build_deep_specs(layout)

    with tempfile.TemporaryDirectory(prefix="hyp_sf19_fuzz_") as td:
        td_path = Path(td)
        fixture_paths: list[tuple[str, Path, str | None]] = []
        for label, data, stage in cases:
            name = re.sub(r"[^A-Za-z0-9_.-]", "_", label)
            path = td_path / f"{name}.nnue"
            path.write_bytes(data)
            fixture_paths.append((label, path, stage))
        for label, cut, patch_at, patch, append, stage in deep_specs:
            name = re.sub(r"[^A-Za-z0-9_.-]", "_", label)
            path = td_path / f"{name}.nnue"
            write_streamed_fixture(net, path, cut, patch_at, patch, append)
            fixture_paths.append((label, path, stage))
        emptyp = td_path / "empty-file.nnue"
        emptyp.write_bytes(b"")
        fixture_paths.append(("empty-file", emptyp, None))
        fixture_paths.append(("nonexistent", td_path / "does-not-exist.nnue", None))
        subdir = td_path / "sub dir"
        subdir.mkdir(exist_ok=True)
        fixture_paths.append(("directory", subdir, None))
        spaced = subdir / "bad net.nnue"
        spaced.write_bytes(prefix[:100])
        fixture_paths.append(("spaced-path", spaced, None))

        commands = [
            "uci",
            f"setoption name EvalFile value {net.as_posix()}",
            "isready",
            f"position fen {FEN}",
            "eval",
        ]
        for _, path, _ in fixture_paths:
            commands += [
                f"setoption name EvalFile value {path.as_posix()}",
                "isready",
                f"position fen {FEN}",
                "eval",
            ]
        commands += ["quit"]
        try:
            proc = subprocess.run(
                [str(exe)],
                input="\n".join(commands) + "\n",
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=args.timeout,
                cwd=str(ROOT),
            )
        except subprocess.TimeoutExpired:
            print(f"FAIL: engine timed out after {args.timeout}s")
            return 1
        out = proc.stdout + "\n" + proc.stderr
        if proc.returncode != 0:
            print(f"FAIL: engine exit code {proc.returncode}")
            print(out[-4000:])
            return 1
        for marker in SANITIZER_MARKERS:
            if marker in out:
                print(f"FAIL: sanitizer marker {marker!r} found")
                print(out[-6000:])
                return 1
        if "loaded SFNNv16 network" not in out:
            print("FAIL: official network did not load")
            print(out[:3000])
            return 1
        vals = [
            int(line.split(":", 1)[1].strip())
            for line in out.splitlines()
            if "static eval (cp)" in line
        ]
        if len(vals) != 1 + len(fixture_paths):
            print(f"FAIL: expected {1 + len(fixture_paths)} eval values, got {len(vals)}")
            print(out[-4000:])
            return 1
        baseline = vals[0]
        if any(v != baseline for v in vals):
            print(f"FAIL: rejected replacement changed active eval: {vals[:20]}")
            return 1

        lines = out.splitlines()
        for label, path, stage in fixture_paths:
            token = path.as_posix()
            hit = [
                ln for ln in lines
                if token in ln and ("invalid or incompatible network" in ln
                                    or "rejected non-SFNNv16 network" in ln
                                    or "cannot open" in ln)
            ]
            if not hit:
                print(f"FAIL: {label} ({token}) has no rejection/error line")
                print(out[-4000:])
                return 1
            if stage is not None and not any(f"({stage})" in ln for ln in hit):
                print(f"FAIL: {label} expected stage ({stage}), got: {hit[:3]}")
                return 1
        if f"loaded SFNNv16 network {net.as_posix()}" not in out:
            print("FAIL: missing official load confirmation")
            return 1
        print(
            f"PASS: SFNNv16 parser fuzz: {len(fixture_paths)} fixtures "
            f"({len(cases)} generated + {len(deep_specs)} deep + 4 filesystem), "
            f"all rejected cleanly; active eval preserved ({baseline} cp); "
            f"no sanitizer findings"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
