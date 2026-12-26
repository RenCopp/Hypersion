#!/usr/bin/env python3
"""Deterministic edge-case regression tests for the sole-SFNNv16 Hypersion build.

Covers gaps called out in the refreshed plan (Tier 4 / report 11 C-07):
  * Chess960 perft through the lazy-accumulator StateInfo dirty tracking
  * Chess960 castling (king-destination and king-takes-rook UCI notation)
  * Stalemate / checkmate / mate-in-1 terminal scoring
  * qsearch stalemate-leaf scoring (depth-1 stalemate capture must score cp 0)
  * 50-move rule boundary (non-mate position drawn at halfmove 100; mate-in-1 at 99)
  * Upcoming-repetition / cyclic shuffle search sanity
  * Syzygy probe enable/disable/malformed-table-dir safety and KQK TB win

Every check drives the real UCI executable interactively (each `go` waits for
`bestmove` before the next command).  No search result is used as an Elo claim.

Usage:
    python testing/test_edge_cases.py --exe path/to/Hypersion.exe
"""
from __future__ import annotations

import argparse
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import chess

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENGINE = ROOT / ("Hypersion.exe" if sys.platform == "win32" else "Hypersion")
DEFAULT_SYZYGY = Path(r"C:\Engine\3-4-5 syzygy")

TESTS = []


def test(label):
    def deco(fn):
        TESTS.append((label, fn))
        return fn
    return deco


class EngineSession:
    """Small interactive UCI client: one command at a time, wait on markers.

    Streaming all commands plus `quit` at once is *not* equivalent: a queued
    `quit`/stop can pre-empt `go`, yielding a root move with no search info.
    """

    def __init__(self, exe: Path | None = None):
        self.exe = Path(exe or ENGINE).resolve()
        self.proc = subprocess.Popen(
            [str(self.exe)],
            cwd=str(self.exe.parent),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.q: queue.Queue[str] = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.send("uci")
        self.until("uciok", timeout=15.0)
        self.send("setoption name OwnBook value false")
        self.isready()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                self.q.put(line.rstrip("\r\n"))
        finally:
            self.q.put("__EOF__")

    def send(self, line: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def until(self, marker, timeout: float = 60.0) -> list[str]:
        deadline = time.monotonic() + timeout
        out: list[str] = []
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"timeout waiting for {marker!r}")
            try:
                line = self.q.get(timeout=left)
            except queue.Empty:
                raise TimeoutError(f"timeout waiting for {marker!r}")
            if line == "__EOF__":
                raise RuntimeError(f"engine exited while waiting for {marker!r}")
            out.append(line)
            if callable(marker):
                if marker(line):
                    return out
            elif line.startswith(marker):
                return out

    def isready(self, timeout: float = 20.0) -> None:
        self.send("isready")
        self.until("readyok", timeout)

    def setoption(self, name: str, value) -> None:
        self.send(f"setoption name {name} value {value}")

    def go(self, position_cmd: str, depth: int, timeout: float = 90.0) -> list[str]:
        self.send(position_cmd)
        self.send(f"go depth {depth}")
        lines = self.until("bestmove ", timeout)
        if any("invalid FEN ignored" in line for line in lines):
            raise AssertionError(f"engine rejected test position: {position_cmd}")
        return lines

    def d(self, timeout: float = 20.0) -> list[str]:
        self.send("d")
        self.send("isready")
        return self.until("readyok", timeout)

    def perft(self, fen: str, depth: int, timeout: float = 180.0) -> list[str]:
        self.send(f"position fen {fen}")
        self.send(f"perft {depth}")
        return self.until("info string perft ", timeout)

    def close(self) -> None:
        try:
            self.send("quit")
        except Exception:
            pass
        try:
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


def last_bestmove(lines: list[str]) -> str:
    moves = [line.split()[1] for line in lines if line.startswith("bestmove ")]
    assert moves, "no bestmove emitted"
    assert len(moves[-1]) >= 4, f"malformed bestmove {moves[-1]!r}"
    return moves[-1]


def final_score(lines: list[str]) -> tuple[int, int] | None:
    """Return (kind, value): kind 0=cp, 1=mate from the last `info ... score`."""
    score = None
    for line in lines:
        if not line.startswith("info ") or " score " not in line:
            continue
        m = re.search(r"\bscore (cp|mate) (-?\d+)", line)
        if m:
            score = (1 if m.group(1) == "mate" else 0, int(m.group(2)))
    return score


def is_mating_move(fen: str, uci: str) -> bool:
    board = chess.Board(fen)
    try:
        mv = chess.Move.from_uci(uci)
    except ValueError:
        return False
    if mv not in board.legal_moves:
        return False
    board.push(mv)
    return board.is_checkmate()


@test("Chess960 perft matches reference counts")
def t_chess960_perft():
    # Expected values computed independently with python-chess (chess960=True).
    fixed = [
        ("rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w AHah - 0 1", 4, 197281),
        ("1rqbkrbn/1ppppp1p/1n6/p1N3p1/8/2P4P/PP1PPPP1/1RQBKRBN w FBfb - 0 9", 4, 287739),
        ("4rrb1/1kp3b1/1p1p4/pP1Pn2p/5p2/1PR2P2/2P1NB1P/2KR1B2 w D - 0 21", 4, 888182),
        ("rr6/2kpp3/1ppn2p1/p2b1q1p/P4P1P/1PNN2P1/2PP4/1K2R2R b E - 1 20", 3, 58825),
    ]
    s = EngineSession()
    try:
        s.setoption("UCI_Chess960", "true")
        s.isready()
        totals = []
        for fen, depth, _ in fixed:
            lines = s.perft(fen, depth)
            found = None
            for line in lines:
                m = re.match(r"Total:\s*(\d+)", line)
                if m:
                    found = int(m.group(1))
            assert found is not None, f"no perft Total: line for {fen}"
            totals.append(found)
    finally:
        s.close()
    expected = [n for _, _, n in fixed]
    assert totals == expected, f"Chess960 perft mismatch: got {totals}, expected {expected}"


@test("Chess960 castling position FEN roundtrip")
def t_chess960_fen_roundtrip():
    # Legal Chess960 castle: K e1, rook f1 (rights FBfb), g1 empty; after
    # kingside castling the king is on g1, the f1 rook stays, and White loses
    # BOTH rights because the king moved (only Black's fb remain).
    fen = "1rqbkrbn/1ppppp1p/1n6/p1N3p1/8/2P4P/PP1PPPP1/1RQBKR1N w FBfb - 0 9"
    expected = "1rqbkrbn/1ppppp1p/1n6/p1N3p1/8/2P4P/PP1PPPP1/1RQB1RKN b fb - 1 9"
    s = EngineSession()
    try:
        s.setoption("UCI_Chess960", "true")
        s.isready()
        for mv in ("e1g1", "e1f1"):   # standard destination + king-takes-rook
            s.send(f"position fen {fen} moves {mv}")
            lines = s.d()
            fens = [line[len("FEN: "):] for line in lines if line.startswith("FEN: ")]
            assert fens, f"no FEN line from d after {mv}"
            assert fens[-1] == expected, f"unexpected FEN after {mv}: {fens[-1]}"
    finally:
        s.close()


@test("terminal positions: stalemate/checkmate/mate-in-1")
def t_terminal_scores():
    s = EngineSession()
    try:
        stale = s.go("position fen 7k/5Q2/6K1/8/8/8/8/8 b - - 0 1", 4)
        mated = s.go("position fen 7k/6Q1/6K1/8/8/8/8/8 b - - 0 1", 4)
        mate1_fen = "7k/5Q2/6K1/8/8/8/8/8 w - - 0 1"
        mate1 = s.go(f"position fen {mate1_fen}", 6)
    finally:
        s.close()
    assert last_bestmove(stale) == "0000", f"stalemate should return 0000, got {last_bestmove(stale)}"
    assert last_bestmove(mated) == "0000", f"checkmate should return 0000, got {last_bestmove(mated)}"
    # Several mate-in-1 moves exist (Qf8#, Qg7#, Qh7#); require an actual
    # checkmating move, not one specific move-order tie-break.
    bm = last_bestmove(mate1)
    assert is_mating_move(mate1_fen, bm), f"bestmove {bm} is not checkmate"
    assert re.search(r"score mate 1\b", "\n".join(mate1)), "mate-in-1 not scored as mate 1"


@test("qsearch stalemate leaf scores draw at depth 1")
def t_qsearch_stalemate_leaf():
    # White Kf7 Qg6 Ne7 vs Black Kh8 Ng8.  Nxg8 leaves Black with a bare king
    # that is not in check and has no legal move: stalemate.  The qsearch leaf
    # must score cp 0, not the white stand-pat static evaluation.
    fen = "6nk/4NK2/6Q1/8/8/8/8/8 w - - 0 1"
    s = EngineSession()
    try:
        s.send(f"position fen {fen}")
        s.send("go depth 1 searchmoves e7g8")
        d1 = s.until("bestmove ")
        s.send(f"position fen {fen}")
        s.send("go depth 2 searchmoves e7g8")
        d2 = s.until("bestmove ")
    finally:
        s.close()
    assert final_score(d1) == (0, 0), f"depth-1 stalemate leaf mis-scored: {final_score(d1)}"
    assert last_bestmove(d1) == "e7g8", f"unexpected depth-1 bestmove {last_bestmove(d1)}"
    assert final_score(d2) == (0, 0), f"depth-2 stalemate line mis-scored: {final_score(d2)}"


@test("50-move boundary: non-mate draw at halfmove 100; mate-in-1 at 99 still mates")
def t_rule50_boundary():
    s = EngineSession()
    try:
        # Non-mating, legal KQK at halfmove 100 (black king h8 is NOT in
        # check from Qb1): any white move leaves halfmove 101 without mate,
        # so every root move is drawn by the 50-move rule (score cp 0).
        draw_lines = s.go("position fen 7k/8/8/8/8/8/K7/1Q6 w - - 100 60", 8)
        # Mate in 1 at halfmove 99: checkmate ends the game before the draw.
        mate99_fen = "7k/5Q2/6K1/8/8/8/8/8 w - - 99 60"
        mate99 = s.go(f"position fen {mate99_fen}", 6)
    finally:
        s.close()
    sc = final_score(draw_lines)
    assert sc is not None and sc[0] == 0 and sc[1] == 0, f"halfmove=100 non-mate should be draw cp 0, got {sc}"
    board = chess.Board("7k/8/8/8/8/8/K7/1Q6 w - - 100 60")
    assert chess.Move.from_uci(last_bestmove(draw_lines)) in board.legal_moves
    assert re.search(r"score mate 1\b", "\n".join(mate99)), "mate-in-1 at 99 failed to outrank 50-move draw"
    bm = last_bestmove(mate99)
    assert is_mating_move(mate99_fen, bm), f"move {bm} at halfmove 99 did not deliver checkmate"


@test("upcoming repetition: cyclic knight shuffle emits legal drawish search")
def t_upcoming_repetition():
    moves = "g1f3 g8f6 f3g1 f6g8 g1f3 g8f6 f3g1"
    s = EngineSession()
    try:
        lines = s.go(f"position startpos moves {moves}", 8, timeout=60)
    finally:
        s.close()
    board = chess.Board()
    for u in moves.split():
        board.push_uci(u)
    bm = last_bestmove(lines)
    assert chess.Move.from_uci(bm) in board.legal_moves, f"illegal bestmove {bm}"
    sc = final_score(lines)
    assert sc is not None, "no score in repetition regression"


@test("Syzygy: missing/empty path and probe-limit disable stay safe")
def t_syzygy_fallbacks():
    fen = "8/8/8/8/8/2K5/4Q3/7k w - - 0 1"
    s = EngineSession()
    try:
        s.setoption("SyzygyPath", "<empty>")
        s.isready()
        b1 = last_bestmove(s.go(f"position fen {fen}", 10))
        s.setoption("SyzygyPath", "Z:/definitely/missing/syzygy")
        s.isready()
        b2 = last_bestmove(s.go(f"position fen {fen}", 8))
        s.setoption("SyzygyProbeLimit", 0)
        s.setoption("SyzygyPath", "<empty>")
        s.isready()
        b3 = last_bestmove(s.go("position startpos", 6))
    finally:
        s.close()
    assert all(len(b) >= 4 for b in (b1, b2, b3)), f"bad bestmoves: {b1}, {b2}, {b3}"


@test("Syzygy: real 3-4-5 tablebase KQK win + startpos fallback")
def t_syzygy_real_tb():
    if not SYZYGY.is_dir():
        raise AssertionError(f"Syzygy directory not found: {SYZYGY}")
    fen = "8/8/8/8/8/2K5/4Q3/7k w - - 0 1"
    s = EngineSession()
    try:
        s.setoption("SyzygyPath", SYZYGY.as_posix())
        s.setoption("SyzygyProbeLimit", 7)
        s.isready()
        out = s.go(f"position fen {fen}", 12)
        out_start = s.go("position startpos", 6)
    finally:
        s.close()
    bm = last_bestmove(out)
    assert chess.Move.from_uci(bm) in chess.Board(fen).legal_moves, f"bad TB bestmove: {bm}"
    s0 = final_score(out)
    assert s0 is not None, "no score from tablebase KQK search"
    # KQK is winning for White: either a mate score or a clearly winning cp.
    assert s0[0] == 1 or s0[1] > 100, f"KQK with tablebases scored non-winning {s0}"
    assert last_bestmove(out_start), "no bestmove from startpos with Syzygy loaded"


@test("Syzygy: malformed tablebase directory does not crash")
def t_syzygy_malformed():
    with tempfile.TemporaryDirectory(prefix="hyp_bad_tb_") as td:
        td_path = Path(td)
        # A truncated/random .rtbw must be rejected or ignored safely.
        (td_path / "KQvK.rtbw").write_bytes(b"NOT_A_REAL_SYZYGY_TABLE")
        fen = "8/8/8/8/8/2K5/4Q3/7k w - - 0 1"
        s = EngineSession()
        try:
            s.setoption("SyzygyPath", td_path.as_posix())
            s.isready(timeout=30)
            lines = s.go(f"position fen {fen}", 8, timeout=60)
            bm = last_bestmove(lines)
        finally:
            s.close()
        assert chess.Move.from_uci(bm) in chess.Board(fen).legal_moves, f"bad bestmove {bm}"


SYZYGY = DEFAULT_SYZYGY
ENGINE = DEFAULT_ENGINE


def main() -> int:
    global ENGINE, SYZYGY
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", type=Path, default=DEFAULT_ENGINE)
    ap.add_argument("--syzygy", type=Path, default=DEFAULT_SYZYGY)
    args = ap.parse_args()
    ENGINE = args.exe.resolve()
    SYZYGY = args.syzygy
    if not ENGINE.exists():
        print(f"ERROR: engine not found: {ENGINE}", file=sys.stderr)
        return 2
    print(f"=== Hypersion edge-case tests ({len(TESTS)} checks) ===")
    print(f"Engine: {ENGINE}")
    pass_n = fail_n = 0
    t0 = time.time()
    for label, fn in TESTS:
        try:
            fn()
            pass_n += 1
            print(f"  [PASS] {label}")
        except (AssertionError, subprocess.TimeoutExpired, Exception) as e:
            fail_n += 1
            print(f"  [FAIL] {label}: {e}")
    print(f"\n{pass_n}/{pass_n + fail_n} passed in {time.time() - t0:.1f}s")
    return 0 if fail_n == 0 else fail_n


if __name__ == "__main__":
    sys.exit(main())
