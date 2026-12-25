// Hypersion — Stockfish 19 (SFNNv16) NNUE inference backend.
//
// Self-contained reader/forward evaluator for the Stockfish 19 binary network
// format:
//   Version 0x6A448AFA, network hash 0xA85B2205, FT hash 0xCB685313,
//   architecture hash 0x63337116, dimensions (86896, 1024, 32, 32, 1).
//
// Feature sets:
//   * FullThreats  (59808 inputs, hash 0x2e6b9d04)
//   * PP_3Wide     ( 4560 inputs, hash 0x86f2b1dd, base 59808)
//   * HalfKAv2_hm  (22528 inputs, hash 0x7f234cb8)
//
// The implementation below computes the network in the canonical feature /
// weight order stored in the file (SF19 permutes data at load time only for
// its SIMD kernels; the mathematical function is unchanged).  Validation
// against an independent Stockfish 19 build is done by the test suite.
//
// This module is isolated from the SFNNv10 implementation in nnue.cpp so the
// existing SF18/SFNNv10 big and small networks keep loading and evaluating
// exactly as before.

#pragma once

#include <string>

#include "types.h"

namespace hypersion {
class Position;
}

namespace hypersion::NNUE::SF19 {

// Build static feature-index tables. Idempotent; requires Bitboards::init().
void init_tables();

// True when the file's first 4 bytes are the SFNNv16 format version. Used by
// the dispatcher in nnue.cpp; does not validate the rest of the file.
bool has_sf19_version(const std::string& path);

// Transactional load. On success replaces the active SF19 network and returns
// true. On any error (I/O, header/version/hash/architecture mismatch,
// truncation, malformed LEB128, trailing bytes) returns false and leaves any
// previously loaded SF19 network active.
bool load(const std::string& path);

bool is_loaded();
void unload();

// EvalOut::finalValue includes SF19's eval correction with the supplied root
// optimism parameter (optimism=0 reproduces the raw oracle evaluation).
struct EvalOut {
    int psqt       = 0;  // SF19 Network::evaluate psqt component   (internal units)
    int positional = 0;  // SF19 Network::evaluate positional part  (internal units)
    int finalValue = 0;  // SF19 Eval::evaluate result with optimism (internal units)
};

// Full evaluation from the side-to-move's point of view. Intended for
// validation against the independent Stockfish 19 oracle.
EvalOut evaluate_raw(const Position& pos, int optimism = 0);

// Final SF19 evaluation, side-to-move POV (same value as evaluate_raw().finalValue).
Value evaluate(const Position& pos, int optimism = 0);

}  // namespace hypersion::NNUE::SF19
