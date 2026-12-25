# Building Hypersion

## Requirements

- **g++ 12+** (or clang 15+) with C++20 support
- **GNU make**
- **AVX2-capable x86_64 CPU** for the default build (Haswell, 2013, or
  newer); AVX-VNNI is dispatched at runtime when available. Older CPUs need
  a different `ARCH=` (see below).
- **Python 3** for `tools/fetch_sf19_network.py` and the validation tests.
- Linux, macOS, or Windows.

On **Windows**, install MSYS2 from <https://www.msys2.org>, then run:

```
pacman -S mingw-w64-x86_64-gcc make
```

For sanitizer builds, also install the matching Clang64 toolchain:

```
pacman -S mingw-w64-clang-x86_64-clang mingw-w64-clang-x86_64-compiler-rt
```

## Quick build

From the project root:

```
make build              # default release: -O3 -flto -march=haswell + AVX2
```

The output binary is `Hypersion` (Linux/macOS) or `Hypersion.exe` (Windows).

## Architecture targets

Pick the one that matches your CPU. From oldest to newest:

| `ARCH=` | Targets | When to use |
|---|---|---|
| `x86-64` | x86-64 + SSE2 | portable baseline for older 64-bit CPUs |
| `x86-64-avx2` | Haswell+ (2013) | **default** — works on most modern CPUs |
| `x86-64-bmi2` | Zen 3+ / Ice Lake+ | adds fast PEXT for slider attacks |
| `x86-64-avxvnni` | Alder Lake+ | compile-time AVX-VNNI dpbusd (the default `avx2` build dispatches AVX-VNNI FC0 at runtime on these CPUs) |
| `x86-64-avx512` | Skylake-X+ / Zen 4+ | full AVX-512 |
| `native` | local CPU | auto-detect via `-march=native`; not portable |

```
make build ARCH=x86-64-bmi2
```

## Other targets

| `make` target | Description |
|---|---|
| `make build` | default release build |
| `make` | alias for `build` |
| `make debug` | -O0 with `-fsanitize=address,undefined` |
| `make bench` | release build then run the deterministic bench |
| `make verify` | run the deterministic bench five times and check the tracked signature |
| `make test_timeman` | compile and run deterministic time-budget unit tests |
| `make profile` | 2-pass PGO build (slow — ~5 min on Windows MinGW) |
| `make clean` | remove `obj/` and the binary |
| `make tuner` | build the Texel tuner at `tools/tuner/` |
| `make pgn_to_positions` | build the SAN-PGN-to-positions tool |
| `make help` | print these targets |

## Verifying the build

The engine uses the single Stockfish 19 SFNNv16 network
`nn-1a298aa575a0.nnue`. Fetch it into the repository root with:

```
py tools/fetch_sf19_network.py
```

After `make build`, run the deterministic bench with:

```
make bench            # UCI bench with Threads=1, depth 13
make verify           # 5 runs + signature check against testing/BENCH_SIGNATURE
```

The UCI bench at Threads=1 with the official SFNNv16 network loaded is
deterministic: it searches **1,703,492 nodes** and leaves the result in
`testing/BENCH_SIGNATURE` (currently `1703492`). `make verify` is the
canonical gate and reads the signature file directly.

The CLI shortcut `./Hypersion bench` bypasses UCI `setoption` handling and
therefore runs with the UCI default `Threads=2`; it is an NPS workload, not
the deterministic Threads=1 signature. Use `make bench`/`make verify` (or
send `uci; setoption name Threads value 1; bench 13` over stdin).

The tracked signature is tied to GCC + libstdc++. Clang with libstdc++
matches it exactly (`1,703,492` nodes); Clang 21 with libc++ is also
deterministic but lands on `1,755,196` nodes (both verified on clang 21),
because `std::sort` in `movepick.cpp` leaves equal-score moves in an
implementation-defined order. The same libc++ difference appears with
clang `-O0` (no sanitizers) and with ASan/UBSan, so it tracks the C++
standard library, not sanitizer instrumentation or optimizer level. This
changes search-tree traversal only, not evaluation: the SF19 oracle parity
suite matches exactly on both toolchains. Sanitizer builds should use
`test_smoke.py --skip-bench`.

If `nn-1a298aa575a0.nnue` is missing, the bench still runs but falls back to
the classical evaluator and produces a different node count; NNUE determinism
requires the official network file beside the binary (or in the launch
working directory). Legacy SFNNv10 network files are rejected by this build.

## Release artifacts

From a clean working tree, build every portable x86-64 package and generate
the release manifest and checksums with:

```
py tools/build_release.py
```

The output under `dist/Hypersion-<version>/` contains five stripped binaries,
`release-manifest.json`, and `SHA256SUMS`. The manifest hashes the single
official SF19 network `nn-1a298aa575a0.nnue` (and `Perfect2023.bin`) when
present; legacy SFNNv10 networks are no longer release assets. A clean commit
also produces a checksummed source `tar.gz` through `git archive`. The command
refuses a dirty tree by default; `--allow-dirty` is intended only for local
release-candidate checks and deliberately omits the source archive.

## CI validation

`.github/workflows/build.yml` fetches the official `nn-1a298aa575a0.nnue`
(same pinned SHA-256 via `tools/fetch_sf19_network.py`) for the AVX2 Linux,
Windows, and Clang ASan/UBSan jobs and runs the SFNNv16 loader, parser-fuzz,
and sanitizer suites against it. Other architecture jobs compile without the
network asset and run the classical-fallback smoke tests.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `error: '__m256i' was not declared` | CPU/build flags don't include AVX2 — try `ARCH=native` or check your toolchain |
| `cannot open nn-...nnue` warning | NNUE files not present; engine falls back to classical eval (still works, much weaker) |
| `lto-wrapper.exe: serial compilation` | harmless GCC LTO message |
| Bench hangs forever | usually a debug build; use `make build` not `make debug` |
| `version mismatch` on NNUE load | your `.nnue` file is from a different SF format. Use the exact filename/checksum listed in [NNUE.md](NNUE.md) (SFNNv16 only) |
