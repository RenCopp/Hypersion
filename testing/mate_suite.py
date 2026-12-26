#!/usr/bin/env python3
"""Sole-SFNNv16 port of the Lichess mate-conversion diagnostic suite.

Runs each curated practice position with and without Syzygy tablebases,
repeating each run, and reports OPTIMAL / OK / SLOW / FAIL.  This is a
correctness/endgame diagnostic, not an Elo claim.

Usage:
  py testing/mate_suite.py [--exe PATH] [--syzygy DIR] [--movetime-ms 1500]
                           [--runs 3] [--max-plies 100] [--limit N]
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DEFAULT_ENGINE = ROOT / ("Hypersion.exe" if sys.platform == "win32" else "Hypersion")
DEFAULT_SYZYGY = Path(r"C:\Engine\3-4-5 syzygy")

# (label, FEN, theoretical-max-mate-moves) from lichess practice studies.
TESTS = [
    # Piece Checkmates I (basic)
    ("PCI_QR",   "8/8/3k4/8/8/4K3/8/Q6R w - - 0 1",        7),
    ("PCI_2R",   "8/8/3k4/8/8/4K3/8/R6R w - - 0 1",        8),
    ("PCI_QB",   "8/8/3k4/8/8/2QBK3/8/8 w - - 0 1",         6),
    ("PCI_QN",   "8/8/3k4/8/8/2QNK3/8/8 w - - 0 1",         6),
    ("PCI_Q",    "8/8/3k4/8/8/4K3/8/4Q3 w - - 0 1",        10),
    ("PCI_R",    "8/8/3k4/8/8/4K3/8/4R3 w - - 0 1",        16),
    # Piece Checkmates II (harder)
    ("PCII_QvB", "8/8/3kb3/8/8/3KQ3/8/8 w - - 0 1",         16),
    ("PCII_QvN", "8/8/3kn3/8/8/3KQ3/8/8 w - - 0 1",         20),
    ("PCII_QvR", "8/3kr3/8/3KQ3/8/8/8/8 w - - 0 1",         31),
    ("PCII_2B",  "8/8/3k4/8/8/2BBK3/8/8 w - - 0 1",         19),
    ("PCII_KBN1", "8/8/1k1K4/8/2BN4/8/8/8 w - - 0 1",       17),
    ("PCII_KBN2", "8/8/3k4/3B4/3K4/8/3N4/8 w - - 0 1",      33),
    ("PCII_2NP", "6k1/6p1/8/4K3/4NN2/8/8/8 w - - 0 1",      20),
    # Knight & Bishop Mate (KBNK tutorial)
    ("KBN_intro", "4k3/8/8/8/8/8/8/4KBN1 w - - 0 1",        33),
    ("KBN_T1",    "4k3/8/8/8/8/8/8/4KBN1 w - - 0 1",        33),
    ("KBN_T1ex",  "6k1/5N2/5K2/8/2B5/8/8/8 w - - 20 11",     8),
    ("KBN_T3ex",  "8/4k1K1/8/8/2B5/3N4/8/8 w - - 34 18",    16),
    ("KBN_DM",    "2B5/k1K5/8/3N4/8/8/8/8 b - - 0 1",        5),
    ("KBN_DMex",  "k1B5/2K5/8/3N4/8/8/8/8 b - - 0 1",        5),
    ("KBN_eng",   "4k3/8/8/8/8/8/8/4KBN1 w - - 0 1",        33),
    ("KBN_DSB",   "4k3/8/8/8/8/8/8/4KNB1 w - - 0 1",        33),
    ("KBN_rot",   "1NBK4/8/8/8/8/8/8/3k4 w - - 0 1",        33),
]

ENGINE = DEFAULT_ENGINE
SYZYGY = DEFAULT_SYZYGY


def spawn(exe: Path, syzygy: bool, syzygy_path: Path):
    cmd = [str(exe)]
    p = subprocess.Popen(
        cmd, cwd=str(exe.resolve().parent),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, bufsize=1, text=True,
        encoding="utf-8", errors="replace",
    )
    assert p.stdin is not None and p.stdout is not None

    def send(c: str) -> None:
        p.stdin.write(c + "\n")
        p.stdin.flush()

    def wait_for(prefix: str, timeout: float = 15.0):
        t0 = time.time()
        while time.time() - t0 < timeout:
            ln = p.stdout.readline()
            if not ln:
                return None
            if ln.startswith(prefix):
                return ln.rstrip()
        return None

    send("uci")
    wait_for("uciok")
    send("setoption name OwnBook value false")
    send(f"setoption name SyzygyPath value {syzygy_path.as_posix() if syzygy else '<empty>'}")
    send("setoption name PersistCorrHist value false")
    send("setoption name Threads value 1")
    send("setoption name Hash value 64")
    send("isready")
    wait_for("readyok")
    return p, send


def play(p, send, fen: str, movetime_ms: int, max_plies: int):
    moves = []
    last_score = None
    for ply in range(max_plies):
        pos_cmd = f"position fen {fen}" + (" moves " + " ".join(moves) if moves else "")
        send(pos_cmd)
        send(f"go movetime {movetime_ms}")
        t0 = time.time()
        bm = None
        while True:
            if time.time() - t0 > movetime_ms / 1000 + 10:
                return None, "timeout"
            ln = p.stdout.readline()
            if not ln:
                return None, "eof"
            ln = ln.rstrip()
            m = re.search(r"score (cp -?\d+|mate -?\d+)", ln)
            if m:
                last_score = m.group(1)
            if ln.startswith("bestmove"):
                t = ln.split()
                bm = t[1] if len(t) > 1 else None
                break
        if not bm or bm in ("0000", "(none)"):
            return ply, "stalemate"
        moves.append(bm)
        if last_score and last_score.startswith("mate"):
            mn = int(last_score.split()[1])
            if abs(mn) <= 1:
                return ply + 1, "mate"
    return None, "no_mate"


def fmt_moves(plies):
    return "--" if plies is None else f"{(plies + 1) // 2}"


def verdict_for(best, opt: int) -> str:
    if best is None:
        return "FAIL"
    m = (best + 1) // 2
    if m <= opt:
        return "OPTIMAL"
    if m <= opt * 1.5:
        return "OK"
    return "SLOW"


def main(argv: list[str] | None = None) -> int:
    global ENGINE, SYZYGY
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--exe", type=Path, default=DEFAULT_ENGINE)
    ap.add_argument("--syzygy", type=Path, default=DEFAULT_SYZYGY)
    ap.add_argument("--movetime-ms", type=int, default=1500)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--max-plies", type=int, default=100)
    ap.add_argument("--limit", type=int, default=0, help="only first N positions")
    ap.add_argument("--no-syzygy", action="store_true", help="skip Syzygy-on pass")
    args = ap.parse_args(argv)
    ENGINE = args.exe.resolve()
    SYZYGY = args.syzygy.resolve()
    if not ENGINE.is_file():
        print(f"ERROR: engine missing: {ENGINE}", file=sys.stderr)
        return 2
    if args.runs < 1 or args.movetime_ms < 1 or args.max_plies < 1:
        print("ERROR: runs/movetime-ms/max-plies must be positive", file=sys.stderr)
        return 2
    tests = TESTS[:args.limit] if args.limit > 0 else TESTS
    modes = [False] if args.no_syzygy or not SYZYGY.is_dir() else [False, True]

    header = f"{'Position':<11} {'Syz':<4} {'Run1':<5} {'Run2':<5} {'Run3':<5} {'Best':<5} {'Max':<5} {'Verdict'}"
    print(header)
    print("-" * len(header))
    any_fail = False
    for use_sz in modes:
        sz_label = "ON" if use_sz else "OFF"
        for label, fen, opt in tests:
            results = []
            for _ in range(args.runs):
                p, send = spawn(ENGINE, use_sz, SYZYGY)
                plies, status = play(p, send, fen, args.movetime_ms, args.max_plies)
                send("quit")
                try:
                    p.wait(timeout=3)
                except Exception:
                    p.kill()
                results.append(plies)
            mated = [pl for pl in results if pl is not None]
            best = min(mated) if mated else None
            verdict = verdict_for(best, opt)
            if len(mated) < args.runs:
                verdict += f" ({args.runs - len(mated)}/{args.runs} FAIL)"
            if "FAIL" in verdict or "SLOW" in verdict:
                any_fail = True
            runs_str = [fmt_moves(p) for p in results]
            print(f"{label:<11} {sz_label:<4} {runs_str[0]:<5} {runs_str[1]:<5} "
                  f"{runs_str[2]:<5} {fmt_moves(best):<5} {opt:<5} {verdict}")
        print()
    return 1 if any_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
