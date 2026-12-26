#!/usr/bin/env python3
"""Transparent UCI proxy that injects hidden ``Tune_*`` options.

Cute Chess only forwards ``option.NAME=VALUE`` tokens for options that the
engine advertises in its ``uci`` output.  Hypersion accepts
``setoption name Tune_<KNOB> value <int>`` (``src/uci.cpp``) but deliberately
does not list those development knobs in the advertised option list.  This
proxy spawns the real (frozen) engine, completes the initial ``uci`` ->
``uciok`` handshake, injects the requested ``setoption name ...`` commands,
and then pumps stdin/stdout transparently.

Usage (as a Cute Chess engine command):
    cmd=<python> arg=<this file> arg=--engine arg=<Hypersion.exe>
    arg=--engine-dir arg=<dir-with-net> arg=--option arg=Tune_FOO=123 ...

Optional ``--log <path>`` appends injected commands and engine stderr
(compact verification log).  ``--log-io`` additionally records the complete
stdin/stdout stream and should only be used for short debugging probes.
The proxy is intentionally only used by tuning/experiment harnesses;
strength claims remain on the exact frozen engine bytes.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import time


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", required=True)
    ap.add_argument("--engine-dir", default=None)
    ap.add_argument("--option", action="append", default=[],
                    help="Hidden engine option as NAME=VALUE")
    ap.add_argument("--log", default=None)
    ap.add_argument("--log-io", action="store_true")
    args = ap.parse_args()

    engine = os.path.abspath(args.engine)
    if not os.path.isfile(engine):
        sys.stderr.write(f"tune_proxy: engine not found: {engine}\n")
        return 2
    engine_dir = os.path.abspath(args.engine_dir or os.path.dirname(engine))
    logf = open(args.log, "ab", buffering=0) if args.log else None
    log_io = bool(args.log_io and logf is not None)

    def log(data: bytes) -> None:
        if logf is not None:
            logf.write(data)
            logf.flush()

    proc = subprocess.Popen(
        [engine], cwd=engine_dir, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=(subprocess.PIPE if logf is not None else None), bufsize=0,
    )
    assert proc.stdin is not None and proc.stdout is not None

    if logf is not None and proc.stderr is not None:
        def pump_err() -> None:
            assert proc.stderr is not None
            for line in iter(proc.stderr.readline, b""):
                log(b"ERR " + line)
        threading.Thread(target=pump_err, daemon=True).start()

    try:
        # Initial UCI handshake: forward Cute Chess's uci and the engine's
        # replies until uciok, then inject hidden options before any search
        # can start.
        while True:
            line = sys.stdin.buffer.readline()
            if not line:
                return 0
            proc.stdin.write(line)
            proc.stdin.flush()
            if log_io:
                log(b"IN " + line)
            if line.strip().lower() == b"uci":
                break
        while True:
            line = proc.stdout.readline()
            if not line:
                return 1
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
            if log_io:
                log(b"OUT " + line)
            if line.strip().lower() == b"uciok":
                break
        for item in args.option:
            if "=" not in item:
                continue
            name, value = item.split("=", 1)
            command = f"setoption name {name.strip()} value {value.strip()}\n".encode()
            log(b"INJ " + command)
            proc.stdin.write(command)
            proc.stdin.flush()

        stop = threading.Event()

        def pump_stdin() -> None:
            assert proc.stdin is not None
            try:
                while not stop.is_set():
                    line = sys.stdin.buffer.readline()
                    if not line:
                        break
                    if log_io:
                        log(b"IN " + line)
                    proc.stdin.write(line)
                    proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        def pump_stdout() -> None:
            assert proc.stdout is not None
            try:
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        break
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()
                    if log_io:
                        log(b"OUT " + line)
            except (BrokenPipeError, OSError, ValueError):
                pass

        t_in = threading.Thread(target=pump_stdin, daemon=True)
        t_out = threading.Thread(target=pump_stdout, daemon=True)
        t_in.start()
        t_out.start()
        # Wait for the engine, whose exit is triggered by quit / EOF / kill.
        while proc.poll() is None:
            if not t_in.is_alive():
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                break
            time.sleep(0.02)
        t_out.join(timeout=2.0)
        return int(proc.returncode or 0)
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        if logf is not None:
            logf.close()


if __name__ == "__main__":
    raise SystemExit(main())
