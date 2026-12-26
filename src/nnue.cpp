// Hypersion — NNUE facade onto the sole Stockfish 19 SFNNv16 backend.
//
// Legacy SFNNv10 inference/accumulator code was removed from the active build
// so there is exactly one NNUE accumulator layout and evaluator (SFNNv16).
// The protected v3.2 baseline keeps the old implementation archived.

#include "nnue.h"

#include <fstream>
#include <iostream>

#include "nnue_sf19.h"
#include "position.h"
#include "types.h"

namespace hypersion::NNUE {

void init() {
    SF19::init_tables();
}

bool load_big(const std::string& path) {
    {
        std::ifstream probe(path, std::ios::binary);
        if (!probe) {
            std::cerr << "info string nnue_sf19: cannot open " << path << '\n';
            return false;
        }
    }
    if (!SF19::has_sf19_version(path)) {
        std::cerr << "info string nnue_sf19: rejected non-SFNNv16 network " << path
                  << " (only Stockfish 19 SFNNv16 is supported)\n";
        return false;
    }
    return SF19::load(path);
}

bool is_loaded() {
    return SF19::is_loaded();
}

void unload() {
    SF19::unload();
}

void new_game() {
    // SFNNv16 per-StateInfo states are generation-tagged and tied to the
    // actual position; no Finny/refresh cache needs resetting here.
}

Value evaluate(const Position& pos, int optimism) {
    if (!SF19::is_loaded()) return VALUE_ZERO;
    return SF19::evaluate(pos, optimism);
}

}  // namespace hypersion::NNUE
