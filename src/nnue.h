// Hypersion — NNUE evaluator facade.
//
// The active and only NNUE backend is the Stockfish 19 SFNNv16 implementation
// in nnue_sf19.cpp/h. It reads the official SF19 network format
// (nn-1a298aa575a0.nnue): HalfKAv2_hm + FullThreats + PP_3Wide features,
// 1024-d feature transformer, 8 PSQT/layer stacks.
//
// The legacy SFNNv10 (Stockfish 18) evaluator is intentionally not part of
// this build. There is no second accumulator layout or fallback network to
// conflict with SFNNv16. Classical evaluation remains available only when no
// SFNNv16 network is loaded (e.g. missing file or --no-nnue-default).

#pragma once

#include <string>

#include "types.h"

namespace hypersion {
class Position;
}

namespace hypersion::NNUE {

// Build SFNNv16 feature-index lookup tables. Cheap; called once at startup.
void init();

// Load an SFNNv16 network from disk. On success replaces the active network
// transactionally and returns true. Non-SFNNv16 files (including legacy
// SFNNv10 networks) and malformed files are rejected, leaving any previously
// active SFNNv16 network untouched.
bool load_big(const std::string& path);

// True if an SFNNv16 network is loaded.
bool is_loaded();

// Drop the active SFNNv16 network; evaluation falls back to classical.
void unload();

// Retained no-op hook for UCI `ucinewgame` (SFNNv16 state is generation-
// tagged per position and needs no refresh-cache invalidation).
void new_game();

// SFNNv16 evaluation from the side-to-move's perspective. Returns VALUE_ZERO
// if no network is loaded (callers normally check is_loaded()).
Value evaluate(const Position& pos, int optimism = 0);

}  // namespace hypersion::NNUE
