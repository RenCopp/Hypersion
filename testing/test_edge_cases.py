#!/usr/bin/env python3
"""Deterministic edge-case regression tests for the sole-SFNNv16 Hypersion build.

Covers gaps called out in the refreshed plan (Tier 4 / report 11 C-07):
  * Chess960 perft through the lazy-accumulator StateInfo dirty tracking
  * Chess960 castling (king-destination and king-takes-rook UCI notation)
  * Chess960 legality vs python-chess: exposed-rook castling, discovered
    attacks, off-e kings, checking castles, and all 960 start positions
  * UCI_Chess960 persistent protocol mode for bestmove/PV/ponder notation,
    input acceptance in both spellings, and toggling back to standard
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


def parse_perft_divide(lines: list[str]) -> tuple[dict[str, int], int | None]:
    """Parse engine perft_divide output into ({move: count}, total)."""
    moves: dict[str, int] = {}
    total: int | None = None
    for line in lines:
        m = re.match(r"^([a-h][1-8][a-h][1-8][nbrq]?): (\d+)$", line)
        if m:
            moves[m.group(1)] = int(m.group(2))
            continue
        m = re.match(r"^Total:\s*(\d+)", line)
        if m:
            total = int(m.group(1))
    return moves, total


def py_perft(board: chess.Board, depth: int) -> int:
    """Independent python-chess perft oracle (respects board.chess960)."""
    if depth <= 0:
        return 1
    if depth == 1:
        return board.legal_moves.count()
    nodes = 0
    for mv in board.legal_moves:
        board.push(mv)
        nodes += py_perft(board, depth - 1)
        board.pop()
    return nodes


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


@test("Chess960 uncovered-rook castling FEN: moves match python-chess, no crash")
def t_chess960_uncovered_rook_castle():
    # Regression for the En Croissant crash chain: White Kc1, Rb1, Black Ra1,
    # right Q. Castling would expose the king to ...Ra1 once Rb1 moves, so
    # python-chess rejects it. The old generator allowed the castle; a later
    # king capture left a missing king and set_check_info() indexed square 64.
    fen = "4k3/8/8/8/8/8/8/rRK5 w Q - 0 1"
    board = chess.Board(fen, chess960=True)
    expected_moves = sorted(board.uci(m) for m in board.legal_moves)
    assert expected_moves == ["b1a1", "c1b2", "c1c2", "c1d1", "c1d2"], expected_moves
    s = EngineSession()
    try:
        s.setoption("UCI_Chess960", "true")
        s.setoption("Threads", "1")
        s.isready()
        moves, total = parse_perft_divide(s.perft(fen, 1))
        _, total3 = parse_perft_divide(s.perft(fen, 3))
        s.send(f"position fen {fen}")
        s.send("go depth 6")
        go_lines = s.until("bestmove ", timeout=60)
        s.isready()
    finally:
        s.close()
    assert sorted(moves) == expected_moves, f"perft 1 moves mismatch: {sorted(moves)}"
    assert total == len(expected_moves) == 5, f"unexpected perft 1 total: {total}"
    assert total3 == py_perft(board, 3), f"perft 3 mismatch: {total3} vs {py_perft(board, 3)}"
    bm = last_bestmove(go_lines)
    assert bm in expected_moves, f"illegal bestmove {bm} from crash-regression FEN"


@test("Chess960 all 960 start positions: depth-1 moves match python-chess")
def t_chess960_all_start_positions():
    s = EngineSession()
    try:
        s.setoption("UCI_Chess960", "true")
        s.isready()
        for idx in range(960):
            board = chess.Board.from_chess960_pos(idx)
            moves, total = parse_perft_divide(s.perft(board.fen(), 1))
            expected = {board.uci(m): 1 for m in board.legal_moves}
            assert moves == expected, (
                f"Chess960 start {idx} mismatch\n fen={board.fen()}\n"
                f" only engine={sorted(set(moves) - set(expected))}\n"
                f" only python-chess={sorted(set(expected) - set(moves))}"
            )
            assert total == len(expected), f"Chess960 start {idx} total {total} != {len(expected)}"
    finally:
        s.close()


@test("Chess960 castling legality/perft vs python-chess: attacks, off-e, checks")
def t_chess960_castling_legality_perft():
    # (fen, depth, expected legal castling moves as python-chess UCI text)
    cases = [
        # Old generator ignored the discovered attack after rook b1 moves:
        ("4k3/8/8/8/8/8/8/rR1K4 w B - 0 1", 2, set()),
        ("4k3/8/8/8/8/8/8/4K1Rr w G - 0 1", 2, set()),
        # Checking castles with orthodox and off-e-file starts.
        ("5k2/8/8/8/8/8/8/4K2R w K - 0 1", 3, {"e1h1"}),
        ("5k2/8/8/8/8/8/8/5KR1 w G - 0 1", 3, {"f1g1"}),
        ("5k2/8/8/8/8/8/8/6KR w H - 0 1", 3, {"g1h1"}),
        ("3k4/8/8/8/8/8/8/1RK5 w B - 0 1", 3, {"c1b1"}),
        ("3k4/8/8/8/8/8/8/R1K5 w A - 0 1", 3, {"c1a1"}),
        # King already on its C/G destination, rook sliding to the D/F file.
        ("4k3/8/8/8/8/8/8/1R1K4 w B - 0 1", 3, {"d1b1"}),
    ]
    s = EngineSession()
    try:
        s.setoption("UCI_Chess960", "true")
        s.isready()
        for fen, depth, castle_check in cases:
            board = chess.Board(fen, chess960=True)
            expected: dict[str, int] = {}
            for mv in list(board.legal_moves):
                u = board.uci(mv)
                board.push(mv)
                expected[u] = py_perft(board, depth - 1)
                board.pop()
            castles = {board.uci(m) for m in board.legal_moves if board.is_castling(m)}
            assert castles == castle_check, f"oracle sanity for {fen}: {castles} != {castle_check}"
            expected_total = sum(expected.values())
            assert expected_total == py_perft(board, depth)
            moves, total = parse_perft_divide(s.perft(fen, depth))
            assert moves == expected, (
                f"perft divide mismatch for {fen}\n"
                f" only engine={sorted(set(moves) - set(expected))}\n"
                f" only python-chess={sorted(set(expected) - set(moves))}\n"
                f" count diffs={sorted((m, moves[m], expected[m]) for m in set(moves) & set(expected) if moves[m] != expected[m])[:8]}"
            )
            assert total == expected_total, f"perft total mismatch for {fen}: {total} != {expected_total}"
    finally:
        s.close()


@test("UCI_Chess960 notation: bestmove/PV/ponder, input, toggle and persistence")
def t_uci_chess960_notation():
    fen = "r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1"
    fen_black = "r3k2r/8/8/8/8/8/8/R3K2R b KQkq - 0 1"
    # Pawn-blocked back files let both sides castle kingside legally.
    history_fen = "r3k2r/pppppppp/8/8/8/8/PPPPPPPP/R3K2R w KQkq - 0 1"
    board = chess.Board(history_fen, chess960=True)
    for mv in ("e1h1", "e8h8"):
        board.push(board.parse_uci(mv))
    expected_castled_fen = board.fen()
    standard_tokens = ("e1g1", "e1c1", "e8g8", "e8c8")
    king_takes_rook = ("e1h1", "e1a1", "e8h8", "e8a8")

    def pv_tokens(lines: list[str]) -> list[list[str]]:
        return [line.split(" pv ", 1)[1].split() for line in lines if " pv " in line]

    s = EngineSession()
    try:
        s.setoption("Threads", "1")
        s.setoption("UCI_Chess960", "true")
        s.isready()
        # MultiPV over all root moves at depth 2: any castling text in a PV
        # must be king-takes-rook, including opponent castling appearing as a
        # later PV move (the old formatter used the root side for every move).
        s.setoption("MultiPV", "256")
        s.isready()
        s.send(f"position fen {fen}")
        s.send("go depth 2")
        lines_true_all = s.until("bestmove ", timeout=30)
        s.setoption("MultiPV", "1")
        s.isready()
        # Forced root castling for both colors, in both input spellings.
        # Output must be king-takes-rook in true mode regardless of spelling.
        for base, spells, expected in (
            (fen, ("e1h1", "e1g1"), "e1h1"),
            (fen, ("e1a1", "e1c1"), "e1a1"),
            (fen_black, ("e8h8", "e8g8"), "e8h8"),
            (fen_black, ("e8a8", "e8c8"), "e8a8"),
        ):
            for sm in spells:
                s.send(f"position fen {base}")
                s.send(f"go depth 2 searchmoves {sm}")
                out = s.until("bestmove ", timeout=30)
                assert last_bestmove(out) == expected, f"mode true {sm}: {out[-1]}"
                depth2 = [pv for pv in pv_tokens(out) if pv]
                assert depth2 and depth2[-1][0] == expected, (
                    f"mode true {sm}: no {expected} root PV: {out[-2:]}"
                )
                assert not any(tok in standard_tokens for tok in out[-1].split()), out[-1]
        # Apply both sides' king-takes-rook castles as move history.
        s.send(f"position fen {history_fen} moves e1h1 e8h8")
        dlines = s.d()
        # ucinewgame keeps the persistent protocol mode.
        s.send("ucinewgame")
        s.isready()
        s.send(f"position fen {fen}")
        s.send("go depth 2 searchmoves e1g1")
        lines_newgame = s.until("bestmove ", timeout=30)
        # Turning the option off restores standard king-destination notation
        # for both input spellings and all outputs.
        s.setoption("UCI_Chess960", "false")
        s.isready()
        for sm, expected in (
            ("e1h1", "e1g1"),
            ("e1g1", "e1g1"),
            ("e1a1", "e1c1"),
            ("e1c1", "e1c1"),
        ):
            s.send(f"position fen {fen}")
            s.send(f"go depth 2 searchmoves {sm}")
            out = s.until("bestmove ", timeout=30)
            assert last_bestmove(out) == expected, f"mode false {sm}: {out[-1]}"
            depth2 = [pv for pv in pv_tokens(out) if pv]
            assert depth2 and depth2[-1][0] == expected, (
                f"mode false {sm}: no {expected} root PV: {out[-2:]}"
            )
            assert not any(tok in king_takes_rook for tok in out[-1].split()), out[-1]
        # Black castling in standard mode as well.
        s.send(f"position fen {fen_black}")
        s.send("go depth 2 searchmoves e8h8")
        lines_false_black = s.until("bestmove ", timeout=30)
        s.send(f"position fen {history_fen} moves e1g1 e8g8")
        dlines_false = s.d()
    finally:
        s.close()

    # True mode: no standard castling notation anywhere in all-root Pv lines,
    # and both white castle PVs must be present (root moves are always listed
    # under MultiPV, independent of the evaluator backend).
    pvs_true = pv_tokens(lines_true_all)
    assert pvs_true, "no PV lines in MultiPV search"
    for pv in pvs_true:
        assert not any(tok in standard_tokens for tok in pv), f"standard castle in true PV: {pv}"
    roots = {pv[0] for pv in pvs_true}
    assert {"e1h1", "e1a1"} <= roots, f"missing white castle PVs in true mode: {sorted(roots)[:10]}"
    assert last_bestmove(lines_true_all) not in standard_tokens, lines_true_all[-1]
    assert last_bestmove(lines_newgame) == "e1h1", lines_newgame[-1]
    fens = [line[len("FEN: "):] for line in dlines if line.startswith("FEN: ")]
    assert fens and fens[-1] == expected_castled_fen, f"castled FEN: {fens[-1] if fens else None}"

    assert last_bestmove(lines_false_black) == "e8g8", lines_false_black[-1]
    fens_false = [line[len("FEN: "):] for line in dlines_false if line.startswith("FEN: ")]
    assert fens_false and fens_false[-1] == expected_castled_fen, (
        f"standard-notation castled FEN: {fens_false[-1] if fens_false else None}"
    )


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
