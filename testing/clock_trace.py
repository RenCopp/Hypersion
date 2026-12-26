#!/usr/bin/env python3
"""Clock-trace corpus at a chosen real time control (Tier 2 item 5).

Plays self-play games through the real UCI interface while simulating a GUI
clock exactly (remaining time is decremented by wall-clock think time, then
increment is added).  Every move records wall ms, engine-reported ms, depth,
nodes, clock pressure and whether the engine flagged.  This is a harness for
time-management/flag-rate audits and Move-Overhead comparisons -- not a
strength (Elo) tool.

Usage:
  python testing/clock_trace.py --exe C:/Engine/strength-bins/final-7f1c1cf5/Hypersion.exe \
      --tc 1+0.01 --games 10 --move-overhead 30 --seed 20261235 \
      --out C:/Engine/out/validation/.../clock_trace_bullet_ov30.json
"""
from __future__ import annotations

import argparse
import json
import queue
import random
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import chess

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_EXE = ROOT / ("Hypersion.exe" if sys.platform == "win32" else "Hypersion")
DEFAULT_OPENINGS = Path(__file__).resolve().parent / "openings" / "popularpos_lichess_v3.epd"
INFO_RE = re.compile(r"\b(depth|nodes|time|nps) (\d+)")


def parse_tc(tc: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\+(\d+(?:\.\d+)?)", tc.strip())
    if not m:
        raise ValueError(f"unsupported tc {tc!r}; expected base+inc seconds, e.g. 1+0.01")
    return int(round(float(m.group(1)) * 1000)), int(round(float(m.group(2)) * 1000))


def load_openings(path: Path) -> list[str]:
    out: list[str] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        toks = line.split()
        if len(toks) < 4:
            continue
        # EPD carries only the four FEN placement/state fields; append the
        # halfmove clock and fullmove number so the engine's strict UCI FEN
        # validator accepts the position instead of falling back to startpos.
        fen = " ".join(toks[:4])
        if len(toks) < 6 or not toks[4].isdigit():
            fen += " 0 1"
        try:
            chess.Board(fen)
        except Exception:
            continue
        out.append(fen)
    return out


class Engine:
    def __init__(self, exe: Path, options: dict[str, Any]):
        self.exe = exe
        self.proc = subprocess.Popen(
            [str(exe)], cwd=str(exe.parent), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", bufsize=1,
        )
        assert self.proc.stdin and self.proc.stdout
        self.q: queue.Queue[str] = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.send("uci")
        self.wait_for("uciok", timeout=10.0)
        for k, v in options.items():
            self.send(f"setoption name {k} value {v}")
        self.send("isready")
        self.wait_for("readyok", timeout=20.0)

    def _read(self) -> None:
        assert self.proc.stdout
        for line in self.proc.stdout:
            self.q.put(line.rstrip("\r\n"))
        self.q.put("__EOF__")

    def send(self, line: str) -> None:
        assert self.proc.stdin
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def wait_for(self, prefix: str, timeout: float) -> str:
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"timeout waiting for {prefix}")
            try:
                line = self.q.get(timeout=left)
            except queue.Empty:
                raise TimeoutError(f"timeout waiting for {prefix}")
            if line == "__EOF__":
                raise RuntimeError(f"engine exited waiting for {prefix}")
            if line.startswith(prefix):
                return line

    def think(self, position_cmd: str, clocks: list[int], incs: list[int],
              hard_cap_ms: int) -> dict[str, Any]:
        # Drain stale info lines.
        while not self.q.empty():
            try:
                self.q.get_nowait()
            except queue.Empty:
                break
        self.send(position_cmd)
        self.send(
            f"go wtime {clocks[0]} btime {clocks[1]} winc {incs[0]} binc {incs[1]}"
        )
        t0 = time.perf_counter()
        depth = nodes = eng_time = nps = None
        best = None
        while True:
            limit = (hard_cap_ms / 1000.0) + 15.0
            try:
                line = self.q.get(timeout=max(0.05, limit))
            except queue.Empty:
                raise TimeoutError("engine did not answer go")
            if line == "__EOF__":
                raise RuntimeError("engine exited during go")
            if line.startswith("info "):
                for key, val in INFO_RE.findall(line):
                    if key == "depth":
                        depth = int(val)
                    elif key == "nodes":
                        nodes = int(val)
                    elif key == "time":
                        eng_time = int(val)
                    elif key == "nps":
                        nps = int(val)
            elif line.startswith("bestmove "):
                wall_ms = (time.perf_counter() - t0) * 1000.0
                parts = line.split()
                best = parts[1] if len(parts) > 1 else ""
                return {"best": best, "wall_ms": wall_ms, "eng_ms": eng_time,
                        "depth": depth, "nodes": nodes, "nps": nps}

    def new_game(self) -> None:
        self.send("ucinewgame")
        self.send("isready")
        self.wait_for("readyok", timeout=20.0)
        while not self.q.empty():
            try:
                self.q.get_nowait()
            except queue.Empty:
                break

    def close(self) -> None:
        try:
            self.send("quit")
        except Exception:
            pass
        try:
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
    return s[idx]


def run(args: argparse.Namespace) -> dict[str, Any]:
    base, inc = parse_tc(args.tc)
    openings = load_openings(args.openings) if args.openings else ["startpos"]
    rng = random.Random(args.seed)
    opts = {
        "Threads": args.threads,
        "Hash": args.hash,
        "OwnBook": "false",
        "Move Overhead": args.move_overhead,
    }
    if args.threads == 1:
        pass
    engines = [Engine(args.exe, opts), Engine(args.exe, opts)]
    games_out: list[dict[str, Any]] = []
    try:
        for g in range(args.games):
            start = rng.choice(openings)
            white = "startpos" if start == "startpos" else f"fen {start}"
            board = chess.Board() if start == "startpos" else chess.Board(start)
            engines[0].new_game()
            engines[1].new_game()
            moves: list[str] = []
            clocks = [base, base]
            trace: list[dict[str, Any]] = []
            flags = 0
            illegal = 0
            result = "*"
            reason = "max_plies"
            while True:
                if board.is_game_over(claim_draw=True):
                    result = board.result(claim_draw=True)
                    reason = "game_over"
                    break
                if len(moves) >= args.max_plies:
                    break
                side = 0 if board.turn == chess.WHITE else 1
                pos_cmd = f"position {white}" + (" moves " + " ".join(moves) if moves else "")
                rec = engines[side].think(pos_cmd, clocks, [inc, inc], clocks[side])
                mov = rec["best"]
                if rec["wall_ms"] > clocks[side]:
                    flags += 1
                    result = ("0-1" if side == 0 else "1-0")
                    reason = "flag"
                    trace.append({**rec, "side": side, "flag": True,
                                  "clock_before": clocks[side]})
                    break
                try:
                    mv = board.parse_uci(mov)
                    if mv not in board.legal_moves:
                        raise ValueError("illegal move")
                except Exception:
                    illegal += 1
                    result = ("0-1" if side == 0 else "1-0")
                    reason = "illegal"
                    trace.append({**rec, "side": side, "flag": False,
                                  "clock_before": clocks[side]})
                    break
                clock_before = clocks[side]
                clocks[side] = max(0, int(round(clocks[side] - rec["wall_ms"]))) + inc
                moves.append(mov)
                board.push(mv)
                trace.append({
                    "ply": len(moves), "side": side, "move": mov,
                    "wall_ms": round(rec["wall_ms"], 2),
                    "eng_ms": rec["eng_ms"], "depth": rec["depth"],
                    "nodes": rec["nodes"], "nps": rec["nps"],
                    "clock_before": clock_before,
                    "clock_after": clocks[side],
                    "flag": False,
                })
            wall = [t["wall_ms"] for t in trace]
            used_frac = []
            for t in trace:
                cb = t.get("clock_before") or 0
                if cb > 0:
                    used_frac.append(t["wall_ms"] / cb)
            game = {
                "game": g + 1,
                "start_fen": start,
                "result": result,
                "reason": reason,
                "plies": len(moves),
                "flags": flags,
                "illegal": illegal,
                "mean_ms": round(sum(wall) / len(wall), 2) if wall else 0.0,
                "max_ms": round(max(wall), 2) if wall else 0.0,
                "p50_ms": round(pct(wall, 0.50), 2),
                "p90_ms": round(pct(wall, 0.90), 2),
                "p99_ms": round(pct(wall, 0.99), 2),
                "max_clock_use_frac": round(max(used_frac), 3) if used_frac else 0.0,
                "moves": trace,
            }
            games_out.append(game)
            print(f"  game {g+1}/{args.games}: {result} {reason} plies={len(moves)} "
                  f"flags={flags} max={game['max_ms']}ms p99={game['p99_ms']}ms",
                  flush=True)
    finally:
        for e in engines:
            e.close()

    all_moves = [m for g in games_out for m in g["moves"]]
    walls = [m["wall_ms"] for m in all_moves]
    eng_err = [m["eng_ms"] - m["wall_ms"] for m in all_moves if m.get("eng_ms") is not None]
    clocks_before = [m.get("clock_before", 0) for m in all_moves]
    max_use = [m["wall_ms"] / m["clock_before"] for m in all_moves if m.get("clock_before", 0) > 0]
    summary = {
        "engine": str(args.exe),
        "tc": args.tc,
        "base_ms": base,
        "inc_ms": inc,
        "games": len(games_out),
        "move_overhead": args.move_overhead,
        "threads": args.threads,
        "hash_mb": args.hash,
        "seed": args.seed,
        "total_plies": len(all_moves),
        "flags": sum(g["flags"] for g in games_out),
        "illegal": sum(g["illegal"] for g in games_out),
        "games_flag": sum(1 for g in games_out if g["reason"] == "flag"),
        "mean_ms": round(sum(walls) / len(walls), 2) if walls else 0.0,
        "p50_ms": round(pct(walls, 0.50), 2),
        "p90_ms": round(pct(walls, 0.90), 2),
        "p99_ms": round(pct(walls, 0.99), 2),
        "max_ms": round(max(walls), 2) if walls else 0.0,
        "max_clock_use_frac": round(max(max_use), 3) if max_use else 0.0,
        "eng_minus_wall_mean_ms": round(sum(eng_err) / len(eng_err), 2) if eng_err else 0.0,
        "eng_minus_wall_p90_ms": round(pct(eng_err, 0.90), 2) if eng_err else 0.0,
        "results": [{"game": g["game"], "result": g["result"], "reason": g["reason"],
                     "plies": g["plies"], "flags": g["flags"]} for g in games_out],
    }
    return {"summary": summary, "games": games_out}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", type=Path, default=DEFAULT_EXE)
    ap.add_argument("--tc", default="1+0.01")
    ap.add_argument("--games", type=int, default=4)
    ap.add_argument("--threads", type=int, default=1)
    ap.add_argument("--hash", type=int, default=64)
    ap.add_argument("--move-overhead", type=int, default=30)
    ap.add_argument("--seed", type=int, default=20261235)
    ap.add_argument("--openings", type=Path, default=DEFAULT_OPENINGS)
    ap.add_argument("--max-plies", type=int, default=300)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    if not args.exe.exists():
        print(f"engine not found: {args.exe}", file=sys.stderr)
        return 2
    data = run(args)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(data, indent=2), encoding="utf-8")
    s = data["summary"]
    print(f"SUMMARY tc={s['tc']} games={s['games']} plies={s['total_plies']} "
          f"flags={s['flags']} illegal={s['illegal']} mean={s['mean_ms']}ms "
          f"p99={s['p99_ms']}ms max_use={s['max_clock_use_frac']}")
    return 0 if s["flags"] == 0 and s["illegal"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
