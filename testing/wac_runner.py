"""WAC (Win at Chess) tactical test suite runner for Hypersion.

Parses an EPD file with `bm <SAN>` annotations, runs the engine at a fixed
depth or time per position, and reports solved/% with optional NNUE
disabled (classical eval only).

Usage:
    py testing/wac_runner.py [--exe PATH] [--depth N] [--time MS] [--no-nnue]
                             [--epd PATH] [--limit N] [--quiet]

Strategy:
- Engine outputs UCI bestmove (e.g. "e1e8")
- EPD has SAN bm (e.g. "Re8" or "Qxh7+")
- We use python-chess to convert SAN -> UCI for comparison
- Multiple bm tokens are accepted (any-of)

Disabling NNUE:
- Sends `setoption name EvalFile value <empty>`
  (Hypersion's UCI handler unloads NNUE on this value)
- Engine falls back to classical material/PSQT/mobility/king-safety eval
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import chess

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DEFAULT_EXE = ROOT / ("Hypersion.exe" if sys.platform == "win32" else "Hypersion")
DEFAULT_EPD = HERE / "suites" / "wac.epd"


def parse_epd_line(line: str) -> tuple[str, list[str], str]:
    """Parse 'fen bm move1 move2; id "X";' → (fen, [move SAN list], id)."""
    line = line.strip()
    # FEN is the first 4-6 fields; rest are operations
    # Find 'bm' and 'id'
    m_bm = re.search(r"\bbm\s+([^;]+);", line)
    m_id = re.search(r'\bid\s+"([^"]+)"', line)
    if not m_bm:
        raise ValueError(f"no bm in line: {line[:80]}")
    bm_str = m_bm.group(1).strip()
    # Best moves can be space-separated alternatives
    bm_list = bm_str.split()
    pos_id = m_id.group(1) if m_id else "?"
    # FEN is everything before " bm "
    fen_end = line.find(" bm ")
    fen = line[:fen_end].strip()
    # If only 4 fields, pad with halfmove/fullmove
    if len(fen.split()) == 4:
        fen += " 0 1"
    return fen, bm_list, pos_id


def run_position(exe: Path, fen: str, depth: int, time_ms: int,
                 no_nnue: bool, timeout: int = 120) -> tuple[str, int, int, int, int]:
    """Run engine on FEN, return (bestmove_uci, depth_reached, score, time_ms, nodes)."""
    proc = subprocess.Popen(
        [str(exe)], cwd=str(exe.resolve().parent),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
    )

    setup_lines = [
        "setoption name Threads value 1",
        "setoption name OwnBook value false",
        "setoption name UCI_AnalyseMode value true",
        "setoption name Hash value 64",
    ]
    if no_nnue:
        # Tests the classical fallback only; shipping strength is sole SFNNv16.
        setup_lines.append("setoption name EvalFile value <empty>")
    setup_lines.append("ucinewgame")
    setup_lines.append(f"position fen {fen}")
    if time_ms > 0:
        setup_lines.append(f"go movetime {time_ms}")
    else:
        setup_lines.append(f"go depth {depth}")

    proc.stdin.write("\n".join(setup_lines) + "\n")
    proc.stdin.flush()

    out_lines: list[str] = []
    err_lines: list[str] = []

    def reader(stream, sink):
        try:
            for line in stream:
                sink.append(line.rstrip())
        except Exception:
            pass

    t1 = threading.Thread(target=reader, args=(proc.stdout, out_lines), daemon=True)
    t2 = threading.Thread(target=reader, args=(proc.stderr, err_lines), daemon=True)
    t1.start(); t2.start()

    bestmove = ""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for line in out_lines:
            if line.startswith("bestmove"):
                parts = line.split()
                if len(parts) >= 2:
                    bestmove = parts[1]
                break
        if bestmove:
            break
        time.sleep(0.05)

    try:
        proc.stdin.write("quit\n")
        proc.stdin.flush()
        proc.stdin.close()
    except Exception:
        pass
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
    t1.join(timeout=1); t2.join(timeout=1)

    last_d, last_s, last_t, last_n = 0, 0, 0, 0
    for line in (err_lines + out_lines):
        m_d = re.search(r"\binfo depth (\d+)", line)
        m_s = re.search(r"\bscore cp (-?\d+)", line)
        m_m = re.search(r"\bscore mate (-?\d+)", line)
        m_t = re.search(r"\btime (\d+)", line)
        m_n = re.search(r"\bnodes (\d+)", line)
        if m_d: last_d = int(m_d.group(1))
        if m_s: last_s = int(m_s.group(1))
        elif m_m: last_s = 100000 if int(m_m.group(1)) > 0 else -100000
        if m_t: last_t = int(m_t.group(1))
        if m_n: last_n = int(m_n.group(1))

    return bestmove, last_d, last_s, last_t, last_n


def san_list_to_uci(fen: str, sans: list[str]) -> list[str]:
    """Convert SAN or long-algebraic move list to UCI for the given position.
    Handles:
      - SAN:        Nf3, Qxh7+, Re8#, e4
      - Long-alg:   Nd4-e6, e2-e4, Bg5xf6
      - Trailing:   strips +/#/!/?
    """
    board = chess.Board(fen)
    out = []
    for s in sans:
        s = s.strip()
        cleaned = s.rstrip("+#!?")
        move = None
        # Try SAN first
        try:
            move = board.parse_san(cleaned)
        except Exception:
            pass
        # Long-algebraic: piece-letter optional, then squares with - or x
        if move is None:
            m = re.match(r"^([NBRQK]?)([a-h][1-8])[-x]([a-h][1-8])([nbrqk])?$", cleaned)
            if m:
                from_sq = chess.parse_square(m.group(2))
                to_sq = chess.parse_square(m.group(3))
                promo = None
                if m.group(4):
                    promo = chess.Piece.from_symbol(m.group(4)).piece_type
                cand = chess.Move(from_sq, to_sq, promotion=promo)
                if cand in board.legal_moves:
                    move = cand
        # Pure UCI fallback
        if move is None:
            try:
                cand = chess.Move.from_uci(cleaned.lower())
                if cand in board.legal_moves:
                    move = cand
            except Exception:
                pass
        if move is not None:
            out.append(move.uci())
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", type=Path, default=DEFAULT_EXE)
    ap.add_argument("--epd", type=Path, default=DEFAULT_EPD)
    ap.add_argument("--depth", type=int, default=0)
    ap.add_argument("--time", type=int, default=2000, help="ms per position (default 2000)")
    ap.add_argument("--no-nnue", action="store_true", help="unload NNUE for classical-only eval")
    ap.add_argument("--limit", type=int, default=0, help="run first N positions only")
    ap.add_argument("--quiet", action="store_true", help="hide per-position lines")
    args = ap.parse_args()

    if not args.exe.exists():
        print(f"engine missing: {args.exe}"); return 2
    if not args.epd.exists():
        print(f"epd missing: {args.epd}"); return 2

    with args.epd.open("r", encoding="utf-8", errors="ignore") as f:
        lines = [l for l in f if l.strip() and not l.startswith("#") and "bm " in l]
    if args.limit > 0:
        lines = lines[:args.limit]

    print(f"== WAC tactical test ==")
    print(f"   exe:    {args.exe}")
    print(f"   epd:    {args.epd}  ({len(lines)} positions)")
    print(f"   limits: " + (f"depth={args.depth}" if args.depth > 0 else f"time={args.time}ms"))
    print(f"   nnue:   {'OFF (classical)' if args.no_nnue else 'ON'}")
    print()

    solved = 0
    failed = []
    total_nodes = 0
    total_time = 0
    total_depth = 0
    parse_errs = 0
    t0 = time.time()

    for ln in lines:
        try:
            fen, bm_san_list, pid = parse_epd_line(ln)
        except Exception as e:
            print(f"  PARSE FAIL: {e}"); continue

        try:
            bm_uci_list = san_list_to_uci(fen, bm_san_list)
        except Exception as e:
            parse_errs += 1
            if not args.quiet:
                print(f"  {pid:<10} SAN parse error: {bm_san_list}  -> skipped")
            continue

        if not bm_uci_list:
            parse_errs += 1
            if not args.quiet:
                print(f"  {pid:<10} no SAN->UCI for {bm_san_list}  -> skipped")
            continue

        try:
            bm, d, score, ms, nodes = run_position(
                args.exe, fen, args.depth, args.time, args.no_nnue
            )
        except Exception as e:
            print(f"  {pid:<10} ERROR: {e}"); continue

        ok = bm in bm_uci_list
        total_nodes += nodes
        total_time += ms
        total_depth += d
        if ok:
            solved += 1
        else:
            failed.append((pid, bm_san_list, bm))

        if not args.quiet:
            tag = "PASS" if ok else "FAIL"
            print(f"  {pid:<10} {tag}  d={d:<3} {score:>+6}  {ms:>5}ms  {nodes:>9,}n  exp={','.join(bm_san_list):<14} got={bm}")

    elapsed = time.time() - t0
    n = len(lines) - parse_errs
    print()
    print(f"== Result ==")
    print(f"  Solved:   {solved}/{n} = {100*solved/max(n,1):.1f}%")
    print(f"  Skipped (SAN parse): {parse_errs}")
    if n > 0:
        print(f"  Avg time per position: {total_time/n:.0f} ms")
        print(f"  Avg depth reached:     {total_depth/n:.1f}")
        if total_time > 0:
            print(f"  Avg NPS:               {total_nodes*1000//total_time:,}")
    print(f"  Total elapsed: {elapsed:.1f}s")

    if failed and not args.quiet:
        print(f"\n  First 10 fails:")
        for pid, exp, got in failed[:10]:
            print(f"    {pid:<10} expected {','.join(exp):<14} got {got}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
