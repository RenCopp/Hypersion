// Hypersion — Stockfish 19 (SFNNv16) NNUE inference backend.
//
// Isolated implementation of the Stockfish 19 SFNNv16 network format:
//   * FeatureTransformer: HalfKAv2_hm (22528), FullThreats (59808),
//     PP_3Wide (4560), output L1 = 1024.
//   * Architecture: fc_0 1024->32 (sparse input), pair activations
//     (squared + clipped ReLU), fc_1 64->32, pair activations, fc_2 128->1,
//     plus the fc_0[30]-fc_0[31] skip connection.
//   * Eight PSQT/layer-stack buckets selected by piece count.
//
// This is the sole NNUE evaluator in the build. nnue.cpp is only a thin
// facade/UCI adapter over this backend; the legacy SFNNv10 implementation is
// intentionally absent, so there is no competing accumulator layout.

#include "nnue_sf19.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <iostream>
#include <limits>
#include <memory>
#include <mutex>
#include <string>
#include <vector>

#if defined(__AVX2__) || (defined(__GNUC__) && (defined(__x86_64__) || defined(__amd64__)))
    #include <immintrin.h>
#endif

#ifdef SF19_PROFILE
    #include <atomic>
    #include <chrono>
    #include <cstdio>
#endif

#include "bitboard.h"
#include "position.h"
#include "types.h"

namespace hypersion::NNUE::SF19 {

namespace {

// ---------------------------------------------------------------------------
// Format constants (Stockfish 19 src/nnue)
// ---------------------------------------------------------------------------
constexpr std::uint32_t SF19_VERSION      = 0x6A448AFAu;
constexpr std::uint32_t SF19_NET_HASH     = 0xA85B2205u;
constexpr std::uint32_t SF19_FT_HASH      = 0xCB685313u;
constexpr std::uint32_t SF19_ARCH_HASH    = 0x63337116u;

constexpr std::uint32_t THREAT_HASH = 0x2E6B9D04u;
constexpr std::uint32_t PP_HASH     = 0x86F2B1DDu;
constexpr std::uint32_t PSQ_HASH    = 0x7F234CB8u;

constexpr int L1          = 1024;
constexpr int L2          = 32;
constexpr int L3          = 32;
constexpr int PSQT_BUCKETS = 8;
constexpr int LAYER_STACKS = 8;
constexpr int OUTPUT_SCALE = 16;
constexpr int FT_MAX_VAL   = 255;

constexpr int THREAT_DIM = 59808;
constexpr int PP_DIM     = 4560;
constexpr int PP_BASE    = THREAT_DIM;
constexpr int THREAT_PP_DIM = THREAT_DIM + PP_DIM;  // 64368
constexpr int PSQ_DIM = 22528;

static_assert(PP_BASE == THREAT_DIM, "PP_3Wide is concatenated after FullThreats");
static_assert(THREAT_PP_DIM == 64368, "unexpected SFNNv16 threat+pp dimensions");

constexpr int FC0_IN = L1;
constexpr int FC0_OUT = L2;
constexpr int FC1_IN = FC0_OUT * 2;
constexpr int FC1_OUT = L3;
constexpr int FC2_IN = FC0_OUT * 2 + FC1_OUT * 2;
constexpr int FC2_OUT = 1;

// ---------------------------------------------------------------------------
// SF19 feature tables
// ---------------------------------------------------------------------------

// HalfKAv2_hm
constexpr int PS_NB = 11 * 64;
constexpr int PSI[2][16] = {
    // WHITE perspective (W = us / B = them)
    {0, 0, 128, 256, 384, 512, 640, 0, 0, 64, 192, 320, 448, 576, 640, 0},
    // BLACK perspective (colors reversed)
    {0, 64, 192, 320, 448, 576, 640, 0, 0, 0, 128, 256, 384, 512, 640, 0},
};

#define SF19_KB(v) ((v) * PS_NB)
constexpr int KING_BUCKETS[64] = {
    SF19_KB(28), SF19_KB(29), SF19_KB(30), SF19_KB(31), SF19_KB(31), SF19_KB(30), SF19_KB(29), SF19_KB(28),
    SF19_KB(24), SF19_KB(25), SF19_KB(26), SF19_KB(27), SF19_KB(27), SF19_KB(26), SF19_KB(25), SF19_KB(24),
    SF19_KB(20), SF19_KB(21), SF19_KB(22), SF19_KB(23), SF19_KB(23), SF19_KB(22), SF19_KB(21), SF19_KB(20),
    SF19_KB(16), SF19_KB(17), SF19_KB(18), SF19_KB(19), SF19_KB(19), SF19_KB(18), SF19_KB(17), SF19_KB(16),
    SF19_KB(12), SF19_KB(13), SF19_KB(14), SF19_KB(15), SF19_KB(15), SF19_KB(14), SF19_KB(13), SF19_KB(12),
    SF19_KB(8),  SF19_KB(9),  SF19_KB(10), SF19_KB(11), SF19_KB(11), SF19_KB(10), SF19_KB(9),  SF19_KB(8),
    SF19_KB(4),  SF19_KB(5),  SF19_KB(6),  SF19_KB(7),  SF19_KB(7),  SF19_KB(6),  SF19_KB(5),  SF19_KB(4),
    SF19_KB(0),  SF19_KB(1),  SF19_KB(2),  SF19_KB(3),  SF19_KB(3),  SF19_KB(2),  SF19_KB(1),  SF19_KB(0),
};
#undef SF19_KB

// HalfKAv2_hm orientation: files a-d -> SQ_H1 (7), files e-h -> SQ_A1 (0).
constexpr int PSQ_ORIENT[64] = {
    7, 7, 7, 7, 0, 0, 0, 0, 7, 7, 7, 7, 0, 0, 0, 0,
    7, 7, 7, 7, 0, 0, 0, 0, 7, 7, 7, 7, 0, 0, 0, 0,
    7, 7, 7, 7, 0, 0, 0, 0, 7, 7, 7, 7, 0, 0, 0, 0,
    7, 7, 7, 7, 0, 0, 0, 0, 7, 7, 7, 7, 0, 0, 0, 0,
};

// FullThreats orientation: files a-d -> SQ_A1 (0), files e-h -> SQ_H1 (7).
constexpr int THR_ORIENT[64] = {
    0, 0, 0, 0, 7, 7, 7, 7, 0, 0, 0, 0, 7, 7, 7, 7,
    0, 0, 0, 0, 7, 7, 7, 7, 0, 0, 0, 0, 7, 7, 7, 7,
    0, 0, 0, 0, 7, 7, 7, 7, 0, 0, 0, 0, 7, 7, 7, 7,
    0, 0, 0, 0, 7, 7, 7, 7, 0, 0, 0, 0, 7, 7, 7, 7,
};

// FullThreats constants from SF19 full_threats.h
constexpr int THREAT_VALID_TARGETS[16] = {
    0, 4, 10, 8, 8, 10, 0, 0,
    0, 4, 10, 8, 8, 10, 0, 0,
};

constexpr int THREAT_MAP[6][6] = {
    {-1,  0, -1,  1, -1, -1},
    { 0,  1,  2,  3,  4, -1},
    { 0,  1,  2,  3, -1, -1},
    { 0,  1,  2,  3, -1, -1},
    { 0,  1,  2,  3,  4, -1},
    {-1, -1, -1, -1, -1, -1},
};

struct ThreatTables {
    std::uint32_t lut1[16][16][2];
    std::uint32_t offset[16][64];
    std::uint8_t  lut2[16][64][64];
    int piece_offset[16];
    int cumulative_offset[16];
};

ThreatTables g_thr;
Bitboard    g_pp_bb[64];
std::once_flag g_tables_once;

void build_tables() {
    static const Piece ALL_PIECES[12] = {
        W_PAWN, W_KNIGHT, W_BISHOP, W_ROOK, W_QUEEN, W_KING,
        B_PAWN, B_KNIGHT, B_BISHOP, B_ROOK, B_QUEEN, B_KING,
    };

    std::memset(static_cast<void*>(&g_thr), 0, sizeof(g_thr));
    for (int s = 0; s < 64; ++s) g_pp_bb[s] = 0;

    // Pawn-pair geometry: same/adjacent files, ranks 2-7, excluding s.
    for (int s = 0; s < 64; ++s) {
        Bitboard file  = file_bb(Square(s));
        Bitboard files = file | shift<EAST>(file) | shift<WEST>(file);
        g_pp_bb[s] = files & ~(Rank1BB | Rank8BB) & ~square_bb(Square(s));
    }

    // index_lut2[piece][from][to] = popcount(pseudo attacks of piece on from
    // below square `to`).
    for (Piece pc : ALL_PIECES) {
        const int pi = int(pc);
        for (int from = 0; from < 64; ++from) {
            Bitboard attacks;
            if (type_of(pc) == PAWN)
                attacks = PawnAttacks[color_of(pc)][Square(from)];
            else
                attacks = PseudoAttacks[type_of(pc)][Square(from)];
            for (int to = 0; to < 64; ++to)
                g_thr.lut2[pi][from][to] =
                    std::uint8_t(popcount(((Bitboard(1) << to) - 1) & attacks));
        }
    }

    // Per-piece cumulative offsets.
    int cumulativeOffset = 0;
    for (Piece pc : ALL_PIECES) {
        const int pi = int(pc);
        int cumulativePieceOffset = 0;
        for (int from = 0; from < 64; ++from) {
            g_thr.offset[pi][from] = std::uint32_t(cumulativePieceOffset);
            if (type_of(pc) != PAWN) {
                cumulativePieceOffset += popcount(PseudoAttacks[type_of(pc)][Square(from)]);
            } else if (from >= SQ_A2 && from <= SQ_H7) {
                cumulativePieceOffset += popcount(PawnAttacks[color_of(pc)][Square(from)]);
            }
        }
        g_thr.piece_offset[pi]      = cumulativePieceOffset;
        g_thr.cumulative_offset[pi] = cumulativeOffset;
        cumulativeOffset += THREAT_VALID_TARGETS[pi] * cumulativePieceOffset;
    }

    // index_lut1[attacker][attacked][from < to ? 0 : 1]
    for (Piece attacker : ALL_PIECES) {
        for (Piece attacked : ALL_PIECES) {
            const bool enemy        = (int(attacker) ^ int(attacked)) == 8;
            const PieceType attackerType = type_of(attacker);
            const PieceType attackedType = type_of(attacked);

            const int map = THREAT_MAP[int(attackerType) - 1][int(attackedType) - 1];
            const bool semi_excluded =
                attackerType == attackedType && (enemy || attackerType != PAWN);
            const std::uint32_t feature =
                std::uint32_t(g_thr.cumulative_offset[int(attacker)] +
                              (int(color_of(attacked)) * (THREAT_VALID_TARGETS[int(attacker)] / 2) + map) *
                                  g_thr.piece_offset[int(attacker)]);
            const bool excluded = map < 0;

            g_thr.lut1[int(attacker)][int(attacked)][0] =
                excluded ? std::uint32_t(THREAT_DIM) : feature;
            g_thr.lut1[int(attacker)][int(attacked)][1] =
                (excluded || semi_excluded) ? std::uint32_t(THREAT_DIM) : feature;
        }
    }
}

// ---------------------------------------------------------------------------
// Feature index calculations
// ---------------------------------------------------------------------------
inline int make_psq_index(int perspective, Square s, Piece pc, Square ksq) {
    const int flip = 56 * perspective;
    return (int(s) ^ PSQ_ORIENT[int(ksq)] ^ flip)
         + PSI[perspective][int(pc)]
         + KING_BUCKETS[int(ksq) ^ flip];
}

inline std::uint32_t make_threat_index(int perspective, Piece attacker, Square from,
                                       Square to, Piece attacked, Square ksq) {
    const int orientation = THR_ORIENT[int(ksq)] ^ (56 * perspective);
    const unsigned from_o = unsigned(int(from)) ^ unsigned(orientation);
    const unsigned to_o   = unsigned(int(to)) ^ unsigned(orientation);
    const int swap        = 8 * perspective;
    const int attacker_o  = int(attacker) ^ swap;
    const int attacked_o  = int(attacked) ^ swap;
    return g_thr.lut1[attacker_o][attacked_o][from_o < to_o]
         + g_thr.offset[attacker_o][from_o]
         + g_thr.lut2[attacker_o][from_o][to_o];
}

inline std::uint32_t make_pp_index(int perspective, Color color, Square from,
                                   Square to, Color pairedColor, Square ksq) {
    const int orientation = THR_ORIENT[int(ksq)] ^ (56 * perspective);
    const int from_o = int(from) ^ orientation;
    const int to_o   = int(to) ^ orientation;
    const int color_o        = int(color) ^ perspective;
    const int paired_color_o = int(pairedColor) ^ perspective;

    const std::uint32_t idA = std::uint32_t(48 * color_o + from_o - int(SQ_A2));
    const std::uint32_t idB = std::uint32_t(48 * paired_color_o + to_o - int(SQ_A2));
    const std::uint32_t hi  = std::max(idA, idB);
    const std::uint32_t lo  = std::min(idA, idB);
    return hi * (hi - 1) / 2 + lo + std::uint32_t(PP_BASE);
}

// Collect active feature indices in the exact order Stockfish 19 enumerates
// them. Indices < THREAT_DIM belong to FullThreats, [PP_BASE,THREAT_PP_DIM)
// to PP_3Wide. PP indices are stored in the same list as threats.
template<typename Emit>
void collect_threat_pp_indices(int perspective, const Position& pos, Emit&& emit) {
    const Square   ksq               = lsb(pos.pieces(Color(perspective), KING));
    const Bitboard occupied          = pos.pieces();
    const Bitboard pawnTargets       = pos.pieces(KNIGHT, ROOK);
    const Bitboard minorSliderTargets = pos.pieces(PAWN, KNIGHT) | pos.pieces(BISHOP, ROOK);
    const Bitboard queenTargets      = pos.pieces(PAWN, KNIGHT) | pos.pieces(BISHOP, ROOK) |
                                       pos.pieces(QUEEN);

    auto process_pawn_attacks = [&](Color c, int dir) {
        Bitboard attacks = 0;
        if (dir == int(NORTH_EAST))      attacks = shift<NORTH_EAST>(pos.pieces(c, PAWN)) & pawnTargets;
        else if (dir == int(NORTH_WEST)) attacks = shift<NORTH_WEST>(pos.pieces(c, PAWN)) & pawnTargets;
        else if (dir == int(SOUTH_WEST)) attacks = shift<SOUTH_WEST>(pos.pieces(c, PAWN)) & pawnTargets;
        else                             attacks = shift<SOUTH_EAST>(pos.pieces(c, PAWN)) & pawnTargets;
        while (attacks) {
            const Square to = pop_lsb(attacks);
            const Square from = Square(int(to) - dir);
            const Piece attacked = pos.piece_on(to);
            const Piece attacker = make_piece(c, PAWN);
            const std::uint32_t index =
                make_threat_index(perspective, attacker, from, to, attacked, ksq);
            if (index < std::uint32_t(THREAT_DIM)) emit(index);
        }
    };

    process_pawn_attacks(WHITE, int(NORTH_EAST));
    process_pawn_attacks(WHITE, int(NORTH_WEST));
    process_pawn_attacks(BLACK, int(SOUTH_WEST));
    process_pawn_attacks(BLACK, int(SOUTH_EAST));

    for (Color c : {WHITE, BLACK}) {
        for (PieceType pt = KNIGHT; pt < KING; ++pt) {
            const Piece attacker = make_piece(c, pt);
            Bitboard bb = pos.pieces(c, pt);
            const Bitboard targets =
                (pt == KNIGHT || pt == QUEEN) ? queenTargets : minorSliderTargets;
            while (bb) {
                const Square from = pop_lsb(bb);
                Bitboard attacks = attacks_bb(pt, from, occupied) & targets;
                while (attacks) {
                    const Square to = pop_lsb(attacks);
                    const Piece attacked = pos.piece_on(to);
                    const std::uint32_t index =
                        make_threat_index(perspective, attacker, from, to, attacked, ksq);
                    if (index < std::uint32_t(THREAT_DIM)) emit(index);
                }
            }
        }
    }

    // PP_3Wide
    const Bitboard white = pos.pieces(WHITE, PAWN);
    const Bitboard black = pos.pieces(BLACK, PAWN);

    Bitboard bb = white;
    while (bb) {
        const Square from = pop_lsb(bb);
        const Bitboard band = g_pp_bb[int(from)];
        for (Bitboard ww = band & bb; ww;)
            emit(make_pp_index(perspective, WHITE, from, pop_lsb(ww), WHITE, ksq));
        for (Bitboard wb = band & black; wb;)
            emit(make_pp_index(perspective, WHITE, from, pop_lsb(wb), BLACK, ksq));
    }

    bb = black;
    while (bb) {
        const Square from = pop_lsb(bb);
        const Bitboard band = g_pp_bb[int(from)];
        for (Bitboard bbk = band & bb; bbk;)
            emit(make_pp_index(perspective, BLACK, from, pop_lsb(bbk), BLACK, ksq));
    }
}

// ---------------------------------------------------------------------------
// Network storage
// ---------------------------------------------------------------------------
struct LayerStack {
    std::array<std::int32_t, FC0_OUT> fc0_bias{};
    std::array<std::int8_t, FC0_OUT * FC0_IN> fc0_w{};
    std::array<std::int32_t, FC1_OUT> fc1_bias{};
    std::array<std::int8_t, FC1_OUT * FC1_IN> fc1_w{};
    std::array<std::int32_t, FC2_OUT> fc2_bias{};
    std::array<std::int8_t, FC2_OUT * FC2_IN> fc2_w{};
};

struct Network {
    std::array<std::int16_t, L1> ft_bias{};
    std::vector<std::int8_t>  threat_pp_w;    // [THREAT_PP_DIM][1024]
    std::vector<std::int32_t> threat_pp_psqt; // [THREAT_PP_DIM][8]
    std::vector<std::int16_t> psq_w;          // [PSQ_DIM][1024]
    std::vector<std::int32_t> psq_psqt;       // [PSQ_DIM][8]
    std::array<LayerStack, LAYER_STACKS> stacks{};
    std::string description;
};

std::mutex g_load_mutex;
// Guarded shared_ptr: access only through std::atomic_load_explicit /
// std::atomic_store_explicit. This works with both libstdc++ and libc++ (the
// Clang sanitizer build), whereas std::atomic<std::shared_ptr<T>> is rejected
// by libc++ because its shared_ptr is not trivially copyable.
std::shared_ptr<const Network> g_active;
std::atomic<std::uint64_t> g_generation{0};

// ---------------------------------------------------------------------------
// Strict binary reader / SF19 LEB128 decoder
// ---------------------------------------------------------------------------
template<typename T>
bool read_raw(std::ifstream& f, T* out, std::size_t count) {
    if (count == 0) return true;
    f.read(reinterpret_cast<char*>(out), std::streamsize(sizeof(T) * count));
    return bool(f) && std::size_t(f.gcount()) == sizeof(T) * count;
}

bool read_u32(std::ifstream& f, std::uint32_t& v) {
    return read_raw(f, &v, 1);
}

// Mirrors Stockfish 19 read_leb_128 exactly, including its chunked stream
// refill and signed-value reconstruction rules.
class LebReader {
public:
    explicit LebReader(std::ifstream& stream) : s(stream) {}

    bool begin() {
        // Stockfish::Eval::NNUE::Leb128MagicString = "COMPRESSED_LEB128"
        // (sizeof - 1 == 17 bytes; the file does NOT store a NUL terminator).
        constexpr std::size_t MagicLen = 17;
        char magic[MagicLen];
        s.read(magic, std::streamsize(MagicLen));
        if (std::size_t(s.gcount()) != MagicLen
            || std::memcmp(magic, "COMPRESSED_LEB128", MagicLen) != 0) {
            s.setstate(std::ios::failbit);
            return false;
        }
        if (!read_u32(s, bytes_left)) return false;
        pos = 0;
        end = 0;
        return true;
    }

    template<typename IntType>
    bool decode(IntType* out, std::size_t count) {
        std::uint32_t result = 0;
        std::size_t shift = 0;
        std::size_t i = 0;
        while (i < count) {
            if (pos == end) {
                const std::uint32_t want =
                    std::min<std::uint32_t>(bytes_left, std::uint32_t(sizeof(buf)));
                s.read(reinterpret_cast<char*>(buf.data()), std::streamsize(want));
                pos = 0;
                end = std::uint32_t(s.gcount());
                if (end == 0) {
                    s.setstate(std::ios::failbit);
                    return false;
                }
            }

            const std::uint8_t byte = buf[pos++];
            --bytes_left;
            result |= std::uint32_t(byte & 0x7f) << (shift % 32);
            shift += 7;

            if ((byte & 0x80) == 0) {
                if (shift >= 32 || (byte & 0x40) == 0)
                    out[i++] = IntType(result);
                else
                    out[i++] = IntType(result | ~((std::uint32_t(1) << shift) - 1));
                result = 0;
                shift = 0;
            }
        }
        return true;
    }

    bool finish() const { return bytes_left == 0; }

private:
    std::ifstream& s;
    std::uint32_t bytes_left = 0;
    std::array<std::uint8_t, 8192> buf{};
    std::uint32_t pos = 0;
    std::uint32_t end = 0;
};

template<typename IntType>
bool read_leb(std::ifstream& f, IntType* out, std::size_t count) {
    LebReader r(f);
    if (!r.begin()) return false;
    if (!r.decode(out, count)) return false;
    if (!r.finish()) {
        f.setstate(std::ios::failbit);
        return false;
    }
    return true;
}

// ---------------------------------------------------------------------------
// Loading
// ---------------------------------------------------------------------------
const char* parse_network(std::ifstream& f, Network& net) {
    auto fail = [](const char* stage) -> const char* { return stage; };

    std::uint32_t version = 0, hashValue = 0, descSize = 0;
    if (!read_u32(f, version) || !read_u32(f, hashValue) || !read_u32(f, descSize))
        return fail("header read");
    if (version != SF19_VERSION) return fail("format version mismatch");
    if (hashValue != SF19_NET_HASH) return fail("network hash mismatch");

    // Mirrors Stockfish 19 Network::read_header: read the description in
    // 4096-byte chunks, failing on short reads. No untrusted size allocation.
    {
        constexpr std::uint32_t Chunk = 4096;
        char buf[Chunk];
        net.description.clear();
        for (std::uint32_t remaining = descSize; remaining > 0;) {
            const std::uint32_t want = std::min(remaining, Chunk);
            f.read(buf, std::streamsize(want));
            const std::uint32_t got = std::uint32_t(f.gcount());
            net.description.append(buf, got);
            if (got != want) return fail("description truncated");
            remaining -= want;
        }
        if (!f) return fail("description stream error");
    }

    std::uint32_t ftHash = 0;
    if (!read_u32(f, ftHash) || ftHash != SF19_FT_HASH) return fail("feature transformer hash");

    if (!read_leb(f, net.ft_bias.data(), net.ft_bias.size())) return fail("ft bias");

    net.threat_pp_w.resize(std::size_t(THREAT_PP_DIM) * L1);
    net.threat_pp_psqt.resize(std::size_t(THREAT_PP_DIM) * PSQT_BUCKETS);

    // Threat raw weights [59808][1024]
    if (!read_raw(f, net.threat_pp_w.data(),
                  std::size_t(THREAT_DIM) * L1))
        return fail("threat raw weights");
    // Threat psqt weights [59808][8] LEB128
    if (!read_leb(f, net.threat_pp_psqt.data(),
                  std::size_t(THREAT_DIM) * PSQT_BUCKETS))
        return fail("threat psqt weights");
    // Pawn-pair raw weights [4560][1024]
    if (!read_raw(f, net.threat_pp_w.data() + std::size_t(THREAT_DIM) * L1,
                  std::size_t(PP_DIM) * L1))
        return fail("pawn-pair raw weights");
    // Pawn-pair psqt weights [4560][8] LEB128
    if (!read_leb(f, net.threat_pp_psqt.data() + std::size_t(THREAT_DIM) * PSQT_BUCKETS,
                  std::size_t(PP_DIM) * PSQT_BUCKETS))
        return fail("pawn-pair psqt weights");

    net.psq_w.resize(std::size_t(PSQ_DIM) * L1);
    net.psq_psqt.resize(std::size_t(PSQ_DIM) * PSQT_BUCKETS);
    if (!read_leb(f, net.psq_w.data(), net.psq_w.size())) return fail("halfkav2 weights");
    if (!read_leb(f, net.psq_psqt.data(), net.psq_psqt.size())) return fail("halfkav2 psqt");

    // Stockfish 19 permutes these arrays at load time only to match its AVX2
    // packus lane order, and pre-permutes the FC0 input weights to compensate
    // (nnue_feature_transformer.h::permute_weights, affine_transform.h::
    // get_weight_index_scrambled).  The scalar implementation keeps the
    // canonical file order throughout, which computes the same function.
    //
    // (The arrays are already in canonical order as read from the file.)

    for (int s = 0; s < LAYER_STACKS; ++s) {
        std::uint32_t archHash = 0;
        if (!read_u32(f, archHash) || archHash != SF19_ARCH_HASH) return fail("layer stack hash");

        LayerStack& ls = net.stacks[s];
        if (!read_raw(f, ls.fc0_bias.data(), ls.fc0_bias.size())) return fail("fc0 bias");
        if (!read_raw(f, ls.fc0_w.data(), ls.fc0_w.size())) return fail("fc0 weights");
        if (!read_raw(f, ls.fc1_bias.data(), ls.fc1_bias.size())) return fail("fc1 bias");
        if (!read_raw(f, ls.fc1_w.data(), ls.fc1_w.size())) return fail("fc1 weights");
        if (!read_raw(f, ls.fc2_bias.data(), ls.fc2_bias.size())) return fail("fc2 bias");
        if (!read_raw(f, ls.fc2_w.data(), ls.fc2_w.size())) return fail("fc2 weights");
    }

    // Reject trailing data after the last layer stack.
    if (f.peek() != std::char_traits<char>::eof()) return fail("trailing bytes");
    return nullptr;
}

// ---------------------------------------------------------------------------
// Forward propagation
// ---------------------------------------------------------------------------
inline std::int16_t sat_i16(std::int64_t v) {
    if (v > 32767) return 32767;
    if (v < -32768) return -32768;
    return std::int16_t(v);
}

// SF19's AVX2 pair-activation kernels narrow the i32 FC outputs to i16 with
// saturating pack instructions before squaring / clipping.
inline std::int32_t narrow_i16_sat(std::int32_t x) {
    return x > 32767 ? 32767 : (x < -32768 ? -32768 : x);
}

inline std::uint8_t sqr_act(std::int32_t x, int weightScaleBits) {
    const std::int64_t w = narrow_i16_sat(x);
    const std::int64_t sq = w * w;
    const std::int64_t v = sq >> (2 * weightScaleBits + 7);
    return std::uint8_t(v > 127 ? 127 : v);
}

inline std::uint8_t clip_act(std::int32_t x, int weightScaleBits) {
    const std::int32_t w = narrow_i16_sat(x);
    if (w <= 0) return 0;
    const std::int32_t v = w >> weightScaleBits;
    return std::uint8_t(v > 127 ? 127 : v);
}

// AVX2 FC matmul: x is unsigned byte activations (0..127), w is signed int8.
// No saturation occurs in vpmaddubsw because 127*127 + 127*127 = 32258.
inline std::int32_t dot_i8_u8(const std::int8_t* w, const std::uint8_t* x, int n) {
#if defined(__AVXVNNI__) || defined(__AVX512VNNI__)
    __m256i acc = _mm256_setzero_si256();
    int i = 0;
    for (; i + 32 <= n; i += 32) {
        const __m256i vw = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(w + i));
        const __m256i vx = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(x + i));
        acc = _mm256_dpbusd_epi32(acc, vx, vw);
    }
    __m128i s = _mm_add_epi32(_mm256_castsi256_si128(acc), _mm256_extracti128_si256(acc, 1));
    s = _mm_add_epi32(s, _mm_shuffle_epi32(s, 0x4E));
    s = _mm_add_epi32(s, _mm_shuffle_epi32(s, 0xB1));
    std::int32_t sum = _mm_cvtsi128_si32(s);
    for (; i < n; ++i) sum += std::int32_t(w[i]) * std::int32_t(x[i]);
    return sum;
#elif defined(__AVX2__)
    __m256i acc = _mm256_setzero_si256();
    const __m256i ones = _mm256_set1_epi16(1);
    int i = 0;
    for (; i + 32 <= n; i += 32) {
        const __m256i vw = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(w + i));
        const __m256i vx = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(x + i));
        const __m256i prod = _mm256_maddubs_epi16(vx, vw);
        acc = _mm256_add_epi32(acc, _mm256_madd_epi16(prod, ones));
    }
    __m128i s = _mm_add_epi32(_mm256_castsi256_si128(acc), _mm256_extracti128_si256(acc, 1));
    s = _mm_add_epi32(s, _mm_shuffle_epi32(s, 0x4E));
    s = _mm_add_epi32(s, _mm_shuffle_epi32(s, 0xB1));
    std::int32_t sum = _mm_cvtsi128_si32(s);
    for (; i < n; ++i) sum += std::int32_t(w[i]) * std::int32_t(x[i]);
    return sum;
#else
    std::int32_t sum = 0;
    for (int i = 0; i < n; ++i) sum += std::int32_t(w[i]) * std::int32_t(x[i]);
    return sum;
#endif
}

// Column updates used by full refresh and the scalar incremental fallback.
inline void acc_add_i16(std::int16_t* acc, const std::int16_t* w, int sign) {
    for (int o = 0; o < L1; ++o)
        acc[o] = std::int16_t(std::uint16_t(acc[o]) +
                              std::uint16_t(sign > 0 ? w[o] : -w[o]));
}

inline void acc_add_i8(std::int16_t* acc, const std::int8_t* w, int sign) {
#if defined(__AVX2__)
    for (int o = 0; o < L1; o += 16) {
        __m256i cur = _mm256_load_si256(reinterpret_cast<const __m256i*>(acc + o));
        __m256i col = _mm256_cvtepi8_epi16(
            _mm_loadu_si128(reinterpret_cast<const __m128i*>(w + o)));
        cur = sign > 0 ? _mm256_add_epi16(cur, col) : _mm256_sub_epi16(cur, col);
        _mm256_store_si256(reinterpret_cast<__m256i*>(acc + o), cur);
    }
#else
    for (int o = 0; o < L1; ++o)
        acc[o] = std::int16_t(std::uint16_t(acc[o]) +
                              std::uint16_t(std::int16_t(sign * int(w[o]))));
#endif
}

inline void acc_add_i16_simd(std::int16_t* acc, const std::int16_t* w, int sign) {
#if defined(__AVX2__)
    for (int o = 0; o < L1; o += 16) {
        __m256i cur = _mm256_load_si256(reinterpret_cast<const __m256i*>(acc + o));
        __m256i col = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(w + o));
        cur = sign > 0 ? _mm256_add_epi16(cur, col) : _mm256_sub_epi16(cur, col);
        _mm256_store_si256(reinterpret_cast<__m256i*>(acc + o), cur);
    }
#else
    acc_add_i16(acc, w, sign);
#endif
}

#ifdef SF19_PROFILE
namespace {
std::atomic<unsigned long long> p_calls{0}, p_cached{0}, p_forward{0}, p_backward{0}, p_refresh{0};
std::atomic<unsigned long long> p_fwdSteps{0}, p_bwdSteps{0}, p_copySteps{0}, p_ns{0};
std::atomic<unsigned long long> p_cyc[16];
std::atomic<unsigned long long> p_refCyc{0}, p_incCyc{0}, p_bwdCyc{0};
std::atomic<unsigned long long> p_incCalls{0}, p_bwdCalls{0};
std::atomic<unsigned long long> p_refPsqRows{0}, p_refThrRows{0};
std::atomic<unsigned long long> p_incPsqRows{0}, p_incThrRows{0};
std::atomic<unsigned long long> p_bwdPsqRows{0}, p_bwdThrRows{0};
struct ProfilePrinter {
    ~ProfilePrinter() {
        const unsigned long long calls = p_calls.load();
        std::fprintf(stderr,
            "SF19_PROFILE calls=%llu cached=%llu refresh=%llu fwd=%llu bwd=%llu "
            "fwdSteps=%llu bwdSteps=%llu copySteps=%llu avg_ns=%.1f\n",
            calls, p_cached.load(), p_refresh.load(), p_forward.load(), p_backward.load(),
            p_fwdSteps.load(), p_bwdSteps.load(), p_copySteps.load(),
            calls ? double(p_ns.load()) / double(calls) : 0.0);
        const unsigned long long rc = p_refCyc.load(), ic = p_incCyc.load(),
                                  bc = p_bwdCyc.load();
        const unsigned long long refN = std::max<std::uint64_t>(1, p_refresh.load());
        const unsigned long long incN = std::max<std::uint64_t>(1, p_incCalls.load());
        const unsigned long long bwdN = std::max<std::uint64_t>(1, p_bwdCalls.load());
        std::fprintf(stderr,
            "  ENSURE_DETAIL ref calls=%llu cyc=%llu avg=%.0f psqRows=%llu thrRows=%llu "
            "avgPsq=%.1f avgThr=%.1f\n", p_refresh.load(), rc,
            double(rc) / double(refN), p_refPsqRows.load(), p_refThrRows.load(),
            double(p_refPsqRows.load()) / double(refN),
            double(p_refThrRows.load()) / double(refN));
        std::fprintf(stderr,
            "  ENSURE_DETAIL inc calls=%llu cyc=%llu avg=%.0f psqRows=%llu thrRows=%llu "
            "avgPsq=%.2f avgThr=%.2f\n", p_incCalls.load(), ic,
            double(ic) / double(incN), p_incPsqRows.load(), p_incThrRows.load(),
            double(p_incPsqRows.load()) / double(incN),
            double(p_incThrRows.load()) / double(incN));
        std::fprintf(stderr,
            "  ENSURE_DETAIL bwd calls=%llu cyc=%llu avg=%.0f psqRows=%llu thrRows=%llu\n",
            p_bwdCalls.load(), bc, double(bc) / double(bwdN),
            p_bwdPsqRows.load(), p_bwdThrRows.load());
        const char* names[16] = {
            "ensure", "transform", "fc0", "fc1", "fc2", "eval_tail",
            "unused6", "unused7", "unused8", "unused9",
            "unused10", "unused11", "unused12", "unused13", "unused14", "unused15"};
        unsigned long long tot = 0;
        for (int i = 0; i < 16; ++i) tot += p_cyc[i].load();
        for (int i = 0; i < 6; ++i) {
            const unsigned long long v = p_cyc[i].load();
            std::fprintf(stderr, "  %-16s cycles=%llu avg=%.0f pct=%.1f\n", names[i], v,
                         calls ? double(v) / double(calls) : 0.0,
                         tot ? 100.0 * double(v) / double(tot) : 0.0);
        }
    }
} p_printer;
inline unsigned long long rdtsc_now() { return __rdtsc(); }
}  // namespace
#endif

// ---------------------------------------------------------------------------
// SF19 lazy incremental accumulator (SFNNv16: FullThreats + PP_3Wide + HalfKAv2_hm)
// ---------------------------------------------------------------------------

// Shared changed-index lists mirror SF19's FeatureSet::IndexList capacities.
using FeatureList = ValueList<std::uint16_t, 256>;
using PsqList     = ValueList<std::uint16_t, 32>;

inline void append_psq_changed(int perspective, Square ksq,
                               const DirtyPiece& diff,
                               PsqList& removed, PsqList& added) {
    // A zeroed DirtyPiece is an empty transition (null move / fresh root).
    // SF19 never updates across null moves because they do not push an
    // accumulator state; our StateInfo chain records one transparently.
    if (diff.pc == NO_PIECE)
        return;

    removed.push_back(std::uint16_t(make_psq_index(perspective, diff.from, diff.pc, ksq)));
    if (diff.to != SQ_NONE)
        added.push_back(std::uint16_t(make_psq_index(perspective, diff.to, diff.pc, ksq)));

    if (diff.remove_sq != SQ_NONE)
        removed.push_back(std::uint16_t(
            make_psq_index(perspective, diff.remove_sq, diff.remove_pc, ksq)));

    if (diff.add_sq != SQ_NONE)
        added.push_back(std::uint16_t(
            make_psq_index(perspective, diff.add_sq, diff.add_pc, ksq)));
}

inline void append_threat_pp_changed(int perspective, Square ksq,
                                     const DirtyThreats& dirtyThreats,
                                     const DirtyPawnPairs& dirtyPawnPairs,
                                     FeatureList& removed, FeatureList& added) {
    // FullThreats::append_changed_indices
    for (const DirtyThreat& dirty : dirtyThreats.list) {
        const std::uint32_t index = make_threat_index(
            perspective, dirty.pc(), dirty.pc_sq(),
            dirty.threatened_sq(), dirty.threatened_pc(), ksq);
        FeatureList& out = dirty.add() ? added : removed;
        if (index < std::uint32_t(THREAT_DIM))
            out.push_back(std::uint16_t(index));
    }

    // PP_3Wide::append_changed_indices
    const Bitboard whiteBefore = dirtyPawnPairs.before[WHITE];
    const Bitboard blackBefore = dirtyPawnPairs.before[BLACK];
    const Bitboard whiteAfter  = dirtyPawnPairs.after[WHITE];
    const Bitboard blackAfter  = dirtyPawnPairs.after[BLACK];

    if (whiteBefore == whiteAfter && blackBefore == blackAfter)
        return;

    auto generate = [&](Bitboard updatedW, Bitboard updatedB,
                        Bitboard pawnsW, Bitboard pawnsB, FeatureList& out) {
        const Bitboard unchanged = (pawnsW | pawnsB) & ~(updatedW | updatedB);
        for (Bitboard updated = updatedW | updatedB; updated;) {
            const Square   from = pop_lsb(updated);
            const Bitboard mask = g_pp_bb[int(from)] & (unchanged | updated);
            const Color    color = (pawnsB & square_bb(from)) ? BLACK : WHITE;
            for (Bitboard pb = pawnsB & mask; pb;) {
                const Square to = pop_lsb(pb);
                out.push_back(std::uint16_t(
                    make_pp_index(perspective, color, from, to, BLACK, ksq)));
            }
            for (Bitboard pw = pawnsW & mask; pw;) {
                const Square to = pop_lsb(pw);
                out.push_back(std::uint16_t(
                    make_pp_index(perspective, color, from, to, WHITE, ksq)));
            }
        }
    };

    generate(whiteAfter & ~whiteBefore, blackAfter & ~blackBefore,
             whiteAfter, blackAfter, added);
    generate(whiteBefore & ~whiteAfter, blackBefore & ~blackAfter,
             whiteBefore, blackBefore, removed);
}

// Accumulator update from one computed state to a child/parent state using
// the minimal changed feature lists (SF19 apply_combined).
inline void apply_combined_incremental(const Network& net, int perspective,
                                       const SF19AccState& from, SF19AccState& to,
                                       const PsqList& psqRemoved,
                                       const PsqList& psqAdded,
                                       const FeatureList& thrRemoved,
                                       const FeatureList& thrAdded) {
#if defined(__AVX2__)
    // Keep a tile of accumulator lanes resident in YMM registers while
    // walking every changed feature row, mirroring the dense accumulation
    // tiling used by full refresh.
    constexpr int TILE = 128;
    constexpr int NT   = TILE / 16;
    for (int o = 0; o < L1; o += TILE) {
        __m256i s[NT];
        #pragma GCC unroll 8
        for (int k = 0; k < NT; ++k)
            s[k] = _mm256_loadu_si256(
                reinterpret_cast<const __m256i*>(from.acc[perspective] + o + 16 * k));

        for (std::uint16_t idx : psqRemoved) {
            const std::int16_t* w = &net.psq_w[std::size_t(idx) * L1 + std::size_t(o)];
            #pragma GCC unroll 8
            for (int k = 0; k < NT; ++k)
                s[k] = _mm256_sub_epi16(s[k], _mm256_loadu_si256(
                    reinterpret_cast<const __m256i*>(w + 16 * k)));
        }
        for (std::uint16_t idx : psqAdded) {
            const std::int16_t* w = &net.psq_w[std::size_t(idx) * L1 + std::size_t(o)];
            #pragma GCC unroll 8
            for (int k = 0; k < NT; ++k)
                s[k] = _mm256_add_epi16(s[k], _mm256_loadu_si256(
                    reinterpret_cast<const __m256i*>(w + 16 * k)));
        }
        for (std::uint16_t idx : thrRemoved) {
            const std::int8_t* w = &net.threat_pp_w[std::size_t(idx) * L1 + std::size_t(o)];
            #pragma GCC unroll 8
            for (int k = 0; k < NT; ++k)
                s[k] = _mm256_sub_epi16(s[k], _mm256_cvtepi8_epi16(
                    _mm_loadu_si128(reinterpret_cast<const __m128i*>(w + 16 * k))));
        }
        for (std::uint16_t idx : thrAdded) {
            const std::int8_t* w = &net.threat_pp_w[std::size_t(idx) * L1 + std::size_t(o)];
            #pragma GCC unroll 8
            for (int k = 0; k < NT; ++k)
                s[k] = _mm256_add_epi16(s[k], _mm256_cvtepi8_epi16(
                    _mm_loadu_si128(reinterpret_cast<const __m128i*>(w + 16 * k))));
        }

        #pragma GCC unroll 8
        for (int k = 0; k < NT; ++k)
            _mm256_storeu_si256(
                reinterpret_cast<__m256i*>(to.acc[perspective] + o + 16 * k), s[k]);
    }
#else
    std::memcpy(to.acc[perspective], from.acc[perspective], L1 * sizeof(std::int16_t));
    for (std::uint16_t idx : psqRemoved)
        acc_add_i16_simd(to.acc[perspective], &net.psq_w[std::size_t(idx) * L1], -1);
    for (std::uint16_t idx : psqAdded)
        acc_add_i16_simd(to.acc[perspective], &net.psq_w[std::size_t(idx) * L1], +1);
    for (std::uint16_t idx : thrRemoved)
        acc_add_i8(to.acc[perspective], &net.threat_pp_w[std::size_t(idx) * L1], -1);
    for (std::uint16_t idx : thrAdded)
        acc_add_i8(to.acc[perspective], &net.threat_pp_w[std::size_t(idx) * L1], +1);
#endif

    std::int32_t* psqtOut = to.psqtAccumulation[perspective];
    const std::int32_t* psqtIn = from.psqtAccumulation[perspective];
    for (int b = 0; b < PSQT_BUCKETS; ++b)
        psqtOut[b] = psqtIn[b];

    for (std::uint16_t idx : psqRemoved) {
        const std::int32_t* w = &net.psq_psqt[std::size_t(idx) * PSQT_BUCKETS];
        for (int b = 0; b < PSQT_BUCKETS; ++b)
            psqtOut[b] -= w[b];
    }
    for (std::uint16_t idx : psqAdded) {
        const std::int32_t* w = &net.psq_psqt[std::size_t(idx) * PSQT_BUCKETS];
        for (int b = 0; b < PSQT_BUCKETS; ++b)
            psqtOut[b] += w[b];
    }
    for (std::uint16_t idx : thrRemoved) {
        const std::int32_t* w = &net.threat_pp_psqt[std::size_t(idx) * PSQT_BUCKETS];
        for (int b = 0; b < PSQT_BUCKETS; ++b)
            psqtOut[b] -= w[b];
    }
    for (std::uint16_t idx : thrAdded) {
        const std::int32_t* w = &net.threat_pp_psqt[std::size_t(idx) * PSQT_BUCKETS];
        for (int b = 0; b < PSQT_BUCKETS; ++b)
            psqtOut[b] += w[b];
    }
}

// Full refresh feature collection: all active PSQ, FullThreats and PP_3Wide
// indices. PSQ indices are distinct; threat/PP indices are enumerated in the
// same order as collect_threat_pp_indices. 1024 slots cover the worst legal
// attack/pair fan-out with large headroom (typical positions well under 200).
using RefreshList = ValueList<std::uint16_t, 1024>;

// Full refresh for one perspective from scratch (retained for scalar/fallback
// builds and validation: no cache dependency).
void collect_refresh_indices(int perspective, const Position& pos,
                             PsqList& psqList, RefreshList& thrList) {
    const Square ksq = lsb(pos.pieces(Color(perspective), KING));
    for (Bitboard bb = pos.pieces(); bb;) {
        const Square s = pop_lsb(bb);
        psqList.push_back(std::uint16_t(
            make_psq_index(perspective, s, pos.piece_on(s), ksq)));
    }
    collect_threat_pp_indices(perspective, pos, [&](std::uint32_t idx) {
        thrList.push_back(std::uint16_t(idx));
    });
}

// Full refresh for one perspective: enumerate all active PSQ + FullThreats +
// PP_3Wide features from the board and rebuild the i16 accumulator and all
// eight PSQT buckets from scratch. Accumulator tiles stay resident in YMM
// registers across every feature row (same tiling as the incremental path),
// avoiding one full load/store sweep of the 2 KiB accumulator per feature.
void full_refresh_perspective(const Network& net, const Position& pos, int perspective,
                              SF19AccState& target, std::uint64_t generation) {
#ifdef SF19_PROFILE
    const unsigned long long p_t0 = rdtsc_now();
#endif
    PsqList psqList;
    RefreshList thrList;
    collect_refresh_indices(perspective, pos, psqList, thrList);

    std::int16_t* acc = target.acc[perspective];
#if defined(__AVX2__)
    constexpr int TILE = 128;
    constexpr int NT   = TILE / 16;
    for (int o = 0; o < L1; o += TILE) {
        __m256i s[NT];
        #pragma GCC unroll 8
        for (int k = 0; k < NT; ++k)
            s[k] = _mm256_loadu_si256(
                reinterpret_cast<const __m256i*>(net.ft_bias.data() + o + 16 * k));

        for (std::uint16_t idx : psqList) {
            const std::int16_t* w = &net.psq_w[std::size_t(idx) * L1 + std::size_t(o)];
            #pragma GCC unroll 8
            for (int k = 0; k < NT; ++k)
                s[k] = _mm256_add_epi16(s[k], _mm256_loadu_si256(
                    reinterpret_cast<const __m256i*>(w + 16 * k)));
        }
        for (std::uint16_t idx : thrList) {
            const std::int8_t* w = &net.threat_pp_w[std::size_t(idx) * L1 + std::size_t(o)];
            #pragma GCC unroll 8
            for (int k = 0; k < NT; ++k)
                s[k] = _mm256_add_epi16(s[k], _mm256_cvtepi8_epi16(
                    _mm_loadu_si128(reinterpret_cast<const __m128i*>(w + 16 * k))));
        }

        #pragma GCC unroll 8
        for (int k = 0; k < NT; ++k)
            _mm256_store_si256(
                reinterpret_cast<__m256i*>(acc + o + 16 * k), s[k]);
    }
#else
    std::memcpy(acc, net.ft_bias.data(), L1 * sizeof(std::int16_t));
    for (std::uint16_t idx : psqList)
        acc_add_i16_simd(acc, &net.psq_w[std::size_t(idx) * L1], +1);
    for (std::uint16_t idx : thrList)
        acc_add_i8(acc, &net.threat_pp_w[std::size_t(idx) * L1], +1);
#endif

    std::int32_t* psqt = target.psqtAccumulation[perspective];
    for (int b = 0; b < PSQT_BUCKETS; ++b)
        psqt[b] = 0;
    for (std::uint16_t idx : psqList) {
        const std::int32_t* pw = &net.psq_psqt[std::size_t(idx) * PSQT_BUCKETS];
        for (int b = 0; b < PSQT_BUCKETS; ++b)
            psqt[b] += pw[b];
    }
    for (std::uint16_t idx : thrList) {
        const std::int32_t* pw = &net.threat_pp_psqt[std::size_t(idx) * PSQT_BUCKETS];
        for (int b = 0; b < PSQT_BUCKETS; ++b)
            psqt[b] += pw[b];
    }

    target.computed[perspective] = true;
    target.generation[perspective] = generation;
#ifdef SF19_PROFILE
    p_refCyc.fetch_add(rdtsc_now() - p_t0, std::memory_order_relaxed);
    p_refPsqRows.fetch_add(psqList.size(), std::memory_order_relaxed);
    p_refThrRows.fetch_add(thrList.size(), std::memory_order_relaxed);
#endif
}

template<bool Forward>
void update_incremental_state(const Network& net, int perspective, Square ksq,
                              StateInfo& target, const StateInfo& computed,
                              std::uint64_t generation);

void replay_forward_chain(const Network& net, int perspective, Square ksq,
                          StateInfo* target, const StateInfo* boundary,
                          std::uint64_t generation) {
    if (target == boundary)
        return;
    replay_forward_chain(net, perspective, ksq, target->previous, boundary, generation);
    update_incremental_state<true>(net, perspective, ksq,
                                   *target, *target->previous, generation);
}

template<bool Forward>
void update_incremental_state(const Network& net, int perspective, Square ksq,
                              StateInfo& target, const StateInfo& computed,
                              std::uint64_t generation) {
    SF19AccState& to = target.nnue.sf19;
    const SF19AccState& from = computed.nnue.sf19;

    const DirtyPiece&     dp   = Forward ? to.dirtyPiece     : from.dirtyPiece;
    const DirtyThreats&   dts  = Forward ? to.dirtyThreats   : from.dirtyThreats;
    const DirtyPawnPairs& dpps = Forward ? to.dirtyPawnPairs : from.dirtyPawnPairs;

    const bool empty = dp.pc == NO_PIECE
                    && dts.list.size() == 0
                    && dpps.before[WHITE] == dpps.after[WHITE]
                    && dpps.before[BLACK] == dpps.after[BLACK];
    if (empty) {
#ifdef SF19_PROFILE
        p_copySteps.fetch_add(1, std::memory_order_relaxed);
#endif
        std::memcpy(to.acc[perspective], from.acc[perspective],
                    sizeof(to.acc[perspective]));
        std::memcpy(to.psqtAccumulation[perspective], from.psqtAccumulation[perspective],
                    sizeof(to.psqtAccumulation[perspective]));
        to.computed[perspective] = true;
        to.generation[perspective] = generation;
        return;
    }

    PsqList psqRemoved, psqAdded;
    FeatureList thrRemoved, thrAdded;
#ifdef SF19_PROFILE
    const unsigned long long p_t0 = rdtsc_now();
#endif
    if constexpr (Forward) {
        append_threat_pp_changed(perspective, ksq, dts, dpps, thrRemoved, thrAdded);
        append_psq_changed(perspective, ksq, dp, psqRemoved, psqAdded);
#ifdef SF19_PROFILE
        p_fwdSteps.fetch_add(1, std::memory_order_relaxed);
#endif
    } else {
        append_threat_pp_changed(perspective, ksq, dts, dpps, thrAdded, thrRemoved);
        append_psq_changed(perspective, ksq, dp, psqAdded, psqRemoved);
#ifdef SF19_PROFILE
        p_bwdSteps.fetch_add(1, std::memory_order_relaxed);
#endif
    }

    apply_combined_incremental(net, perspective, from, to,
                               psqRemoved, psqAdded, thrRemoved, thrAdded);
    to.computed[perspective] = true;
    to.generation[perspective] = generation;
#ifdef SF19_PROFILE
    const unsigned long long p_dt = rdtsc_now() - p_t0;
    if constexpr (Forward) {
        p_incCyc.fetch_add(p_dt, std::memory_order_relaxed);
        p_incCalls.fetch_add(1, std::memory_order_relaxed);
        p_incPsqRows.fetch_add(psqRemoved.size() + psqAdded.size(),
                               std::memory_order_relaxed);
        p_incThrRows.fetch_add(thrRemoved.size() + thrAdded.size(),
                               std::memory_order_relaxed);
    } else {
        p_bwdCyc.fetch_add(p_dt, std::memory_order_relaxed);
        p_bwdCalls.fetch_add(1, std::memory_order_relaxed);
        p_bwdPsqRows.fetch_add(psqRemoved.size() + psqAdded.size(),
                               std::memory_order_relaxed);
        p_bwdThrRows.fetch_add(thrRemoved.size() + thrAdded.size(),
                               std::memory_order_relaxed);
    }
#endif
}

// Runtime-dispatched AVX-VNNI kernel for the dominant FC0 layer (1024 -> 32).
// Portable default builds remain x86-64-avx2; vpdpbusd (unsigned bytes *
// signed bytes -> int32 accumulate) gives the exact same integer dot product
// as the AVX2 maddubs/madd path but with one instruction per 32-byte chunk.
#if defined(__GNUC__) && (defined(__x86_64__) || defined(__amd64__)) && \
    !defined(SF19_DISABLE_RUNTIME_VNNI)
__attribute__((target("avxvnni"), noinline))
static void fc0_vnni(const LayerStack& ls, const std::uint8_t* x,
                     std::int32_t* out) {
    for (int o = 0; o < FC0_OUT; o += 8) {
        __m256i a0 = _mm256_setzero_si256();
        __m256i a1 = _mm256_setzero_si256();
        __m256i a2 = _mm256_setzero_si256();
        __m256i a3 = _mm256_setzero_si256();
        __m256i a4 = _mm256_setzero_si256();
        __m256i a5 = _mm256_setzero_si256();
        __m256i a6 = _mm256_setzero_si256();
        __m256i a7 = _mm256_setzero_si256();
        const std::int8_t* w0 = &ls.fc0_w[(o + 0) * FC0_IN];
        const std::int8_t* w1 = &ls.fc0_w[(o + 1) * FC0_IN];
        const std::int8_t* w2 = &ls.fc0_w[(o + 2) * FC0_IN];
        const std::int8_t* w3 = &ls.fc0_w[(o + 3) * FC0_IN];
        const std::int8_t* w4 = &ls.fc0_w[(o + 4) * FC0_IN];
        const std::int8_t* w5 = &ls.fc0_w[(o + 5) * FC0_IN];
        const std::int8_t* w6 = &ls.fc0_w[(o + 6) * FC0_IN];
        const std::int8_t* w7 = &ls.fc0_w[(o + 7) * FC0_IN];
        for (int i = 0; i < FC0_IN; i += 32) {
            const __m256i vx = _mm256_loadu_si256(
                reinterpret_cast<const __m256i*>(x + i));
            a0 = _mm256_dpbusd_epi32(a0, vx, _mm256_loadu_si256(
                reinterpret_cast<const __m256i*>(w0 + i)));
            a1 = _mm256_dpbusd_epi32(a1, vx, _mm256_loadu_si256(
                reinterpret_cast<const __m256i*>(w1 + i)));
            a2 = _mm256_dpbusd_epi32(a2, vx, _mm256_loadu_si256(
                reinterpret_cast<const __m256i*>(w2 + i)));
            a3 = _mm256_dpbusd_epi32(a3, vx, _mm256_loadu_si256(
                reinterpret_cast<const __m256i*>(w3 + i)));
            a4 = _mm256_dpbusd_epi32(a4, vx, _mm256_loadu_si256(
                reinterpret_cast<const __m256i*>(w4 + i)));
            a5 = _mm256_dpbusd_epi32(a5, vx, _mm256_loadu_si256(
                reinterpret_cast<const __m256i*>(w5 + i)));
            a6 = _mm256_dpbusd_epi32(a6, vx, _mm256_loadu_si256(
                reinterpret_cast<const __m256i*>(w6 + i)));
            a7 = _mm256_dpbusd_epi32(a7, vx, _mm256_loadu_si256(
                reinterpret_cast<const __m256i*>(w7 + i)));
        }
        const __m256i accs[8] = {a0, a1, a2, a3, a4, a5, a6, a7};
        for (int k = 0; k < 8; ++k) {
            __m128i s = _mm_add_epi32(_mm256_castsi256_si128(accs[k]),
                                      _mm256_extracti128_si256(accs[k], 1));
            s = _mm_add_epi32(s, _mm_shuffle_epi32(s, 0x4E));
            s = _mm_add_epi32(s, _mm_shuffle_epi32(s, 0xB1));
            out[o + k] = ls.fc0_bias[o + k] + _mm_cvtsi128_si32(s);
        }
    }
}

static bool runtime_has_avxvnni() {
    static const bool supported = []() {
        __builtin_cpu_init();
        return __builtin_cpu_supports("avxvnni");
    }();
    return supported;
}
#endif

// Canonical inference. The transformed feature vector is 1024 bytes:
// perspective 0 (side to move) in [0,512), perspective 1 in [512,1024).
EvalOut forward(const Network& net, const Position& pos, int optimism) {
#ifdef SF19_PROFILE
    unsigned long long p_local[16] = {};
    unsigned long long p_last = rdtsc_now();
#define SF19_LAP(idx) do { const unsigned long long p_now = rdtsc_now(); \
    p_local[(idx)] += p_now - p_last; p_last = p_now; } while (0)
#else
#define SF19_LAP(idx) do {} while (0)
#endif
    const Color stm = pos.side_to_move();
    const int bucket = (popcount(pos.pieces()) - 1) / 4;

    StateInfo* const latest = pos.state();
    SF19AccState& s19 = latest->nnue.sf19;
    const std::uint64_t generation =
        g_generation.load(std::memory_order_acquire);

    auto is_usable = [&](int perspective) {
        return s19.computed[perspective] && s19.generation[perspective] == generation;
    };

#ifdef SF19_PROFILE
    if (is_usable(0) && is_usable(1))
        p_cached.fetch_add(1, std::memory_order_relaxed);
#endif

    for (int perspective = 0; perspective < 2; ++perspective) {
        if (is_usable(perspective))
            continue;

        // SF19 find_last_usable_accumulator: walk back to the newest state
        // that is already computed for this perspective, or to a refresh
        // boundary (king move requiring HalfKAv2 refresh / fresh FEN barrier /
        // start of the StateInfo chain).
        const Piece kingPc = make_piece(Color(perspective), KING);
        StateInfo* boundary = latest;
        for (;;) {
            const SF19AccState& a = boundary->nnue.sf19;
            if (a.computed[perspective] && a.generation[perspective] == generation)
                break;
            if (a.barrier || boundary->previous == nullptr)
                break;
            if (a.dirtyPiece.pc == kingPc)
                break;
            boundary = boundary->previous;
        }

        const Square ksq = lsb(pos.pieces(Color(perspective), KING));
        const SF19AccState& ba = boundary->nnue.sf19;
        if (ba.computed[perspective] && ba.generation[perspective] == generation) {
#ifdef SF19_PROFILE
            p_forward.fetch_add(1, std::memory_order_relaxed);
#endif
            // Replay the sub-chain boundary -> latest forward. The common case
            // is a single move from the already-computed parent, so update it
            // directly without materializing a path array or recursing.
            if (latest->previous == boundary) {
                update_incremental_state<true>(
                    net, perspective, ksq, *latest, *latest->previous, generation);
            } else {
                replay_forward_chain(net, perspective, ksq, latest, boundary, generation);
            }
        } else {
#ifdef SF19_PROFILE
            p_refresh.fetch_add(1, std::memory_order_relaxed);
#endif
            // Full refresh at the latest state, then replay backwards down to
            // the boundary (inclusive) using each child's dirties reversed.
            full_refresh_perspective(net, pos, perspective, s19, generation);
            for (StateInfo* s = latest; s != boundary;) {
                StateInfo* parent = s->previous;
                update_incremental_state<false>(
                    net, perspective, ksq, *parent, *s, generation);
                s = parent;
            }
        }
    }
    SF19_LAP(0);

    const std::int32_t ps[2] = {
        s19.psqtAccumulation[0][bucket],
        s19.psqtAccumulation[1][bucket],
    };

    // FeatureTransformer::transform_perspective: for each perspective, pair
    // accumulation[j] with accumulation[j + 512].
    // s19.acc is int16, values are clamped to [0, 255] before the pair
    // product / 512 (exact integer division, i.e. logical >> 9).
    alignas(32) std::array<std::uint8_t, L1> transformed{};
    for (int p = 0; p < 2; ++p) {
        const Color persp = (p == 0) ? stm : Color(stm ^ 1);
        const auto& accp = s19.acc[int(persp)];
#if defined(__AVX2__)
        const __m256i vzero = _mm256_setzero_si256();
        const __m256i vmax  = _mm256_set1_epi16(FT_MAX_VAL);
        for (int j = 0; j < L1 / 2; j += 32) {
            __m256i a0 = _mm256_load_si256(reinterpret_cast<const __m256i*>(accp + j));
            __m256i b0 = _mm256_load_si256(reinterpret_cast<const __m256i*>(accp + L1 / 2 + j));
            __m256i a1 = _mm256_load_si256(reinterpret_cast<const __m256i*>(accp + j + 16));
            __m256i b1 = _mm256_load_si256(reinterpret_cast<const __m256i*>(accp + L1 / 2 + j + 16));
            a0 = _mm256_min_epi16(_mm256_max_epi16(a0, vzero), vmax);
            b0 = _mm256_min_epi16(_mm256_max_epi16(b0, vzero), vmax);
            a1 = _mm256_min_epi16(_mm256_max_epi16(a1, vzero), vmax);
            b1 = _mm256_min_epi16(_mm256_max_epi16(b1, vzero), vmax);
            const __m256i r0 =
                _mm256_srli_epi16(_mm256_mullo_epi16(a0, b0), 9);
            const __m256i r1 =
                _mm256_srli_epi16(_mm256_mullo_epi16(a1, b1), 9);
            __m256i packed = _mm256_packus_epi16(r0, r1);
            packed = _mm256_permute4x64_epi64(packed, 0xD8);
            _mm256_store_si256(reinterpret_cast<__m256i*>(transformed.data()
                                                           + p * (L1 / 2) + j),
                               packed);
        }
#else
        for (int j = 0; j < L1 / 2; ++j) {
            const int a = std::clamp<int>(accp[j], 0, FT_MAX_VAL);
            const int b = std::clamp<int>(accp[j + L1 / 2], 0, FT_MAX_VAL);
            transformed[p * (L1 / 2) + j] =
                std::uint8_t(unsigned(a * b) / 512u);
        }
#endif
    }
    SF19_LAP(1);

    const LayerStack& ls = net.stacks[bucket];

    // fc_0: 1024 -> 32 (raw stream weights are canonical [out][in])
    std::int32_t fc0[FC0_OUT];
#if defined(__GNUC__) && (defined(__x86_64__) || defined(__amd64__)) && \
    !defined(SF19_DISABLE_RUNTIME_VNNI)
    if (runtime_has_avxvnni()) {
        fc0_vnni(ls, transformed.data(), fc0);
    } else
#endif
    {
        for (int o = 0; o < FC0_OUT; ++o)
            fc0[o] = ls.fc0_bias[o] + dot_i8_u8(&ls.fc0_w[o * FC0_IN],
                                                transformed.data(), FC0_IN);
    }
    SF19_LAP(2);

    // ac_sqr_0 / ac_0 pair activations (WeightScaleBits + 1 = 7)
    std::array<std::uint8_t, FC1_IN> concat1{};
    for (int o = 0; o < FC0_OUT; ++o) {
        concat1[o]             = sqr_act(fc0[o], 7);
        concat1[FC0_OUT + o]   = clip_act(fc0[o], 7);
    }

    // fc_1: 64 -> 32
    std::int32_t fc1[FC1_OUT];
    for (int o = 0; o < FC1_OUT; ++o)
        fc1[o] = ls.fc1_bias[o] + dot_i8_u8(&ls.fc1_w[o * FC1_IN],
                                            concat1.data(), FC1_IN);
    SF19_LAP(3);

    // ac_sqr_1 / ac_1 pair activations (WeightScaleBits = 6)
    // FC2 canonical input ordering is [sqr(fc0), clip(fc0), sqr(fc1), clip(fc1)].
    std::array<std::uint8_t, FC2_IN> concat2{};
    for (int o = 0; o < FC0_OUT; ++o) {
        concat2[o]                    = concat1[o];
        concat2[FC0_OUT + o]          = concat1[FC0_OUT + o];
    }
    for (int o = 0; o < FC1_OUT; ++o) {
        concat2[FC0_OUT * 2 + o]      = sqr_act(fc1[o], 6);
        concat2[FC0_OUT * 2 + FC1_OUT + o] = clip_act(fc1[o], 6);
    }

    // fc_2: 128 -> 1
    const std::int32_t fc2 = ls.fc2_bias[0] +
        dot_i8_u8(ls.fc2_w.data(), concat2.data(), FC2_IN);
    SF19_LAP(4);

    const std::int32_t fwdOut = fc2 + (fc0[FC0_OUT - 2] - fc0[FC0_OUT - 1]);
    constexpr std::int64_t multiplier = 600 * OUTPUT_SCALE;
    constexpr std::int64_t denominator = 128 * (1 << 6) * 2; // 16384
    const std::int32_t outputValue =
        std::int32_t((std::int64_t(fwdOut) * multiplier) / denominator);

    // Network::evaluate returns Value(psqt / OutputScale) and
    // Value(positional / OutputScale). ps[stm] is the side-to-move
    // perspective and ps[stm ^ 1] is the opposite perspective.
    const std::int32_t psqtRaw =
        (ps[int(stm)] - ps[int(stm) ^ 1]) / 2;
    const std::int32_t psqt = psqtRaw / OUTPUT_SCALE;
    const std::int32_t positional = outputValue / OUTPUT_SCALE;

    // Eval::evaluate with optimism from the search root (SF19 formula).
    std::int32_t nnue = psqt + positional;
    const int nnueComplexity = std::abs(psqt - positional);
    optimism += int(std::int64_t(optimism) * std::int64_t(nnueComplexity) / 476);
    nnue = std::int32_t(std::int64_t(nnue) -
                        (std::int64_t(nnue) * std::int64_t(nnueComplexity)) / 18236);

    const int material = 534 * popcount(pos.pieces(PAWN)) + int(pos.non_pawn_material());
    std::int32_t v = std::int32_t(
        std::int64_t(nnue) +
        (std::int64_t(nnue) * std::int64_t(material) +
         std::int64_t(optimism) * std::int64_t(7675)) / 91000);
    v -= int(std::int64_t(v) * pos.rule50_count() / 199);
    v = std::clamp(v, VALUE_TB_LOSS_IN_MAX_PLY + 1, VALUE_TB_WIN_IN_MAX_PLY - 1);
    SF19_LAP(5);
#ifdef SF19_PROFILE
    for (int pi = 0; pi < 16; ++pi)
        p_cyc[pi].fetch_add(p_local[pi], std::memory_order_relaxed);
#undef SF19_LAP
#endif

    return EvalOut{int(psqt), int(positional), int(v)};
}
}  // namespace

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------
void init_tables() {
    std::call_once(g_tables_once, [] { build_tables(); });
}

bool has_sf19_version(const std::string& path) {
    std::ifstream f(path, std::ios::binary);
    if (!f) return false;
    std::uint32_t version = 0;
    if (!read_u32(f, version)) return false;
    return version == SF19_VERSION;
}

bool load(const std::string& path) {
    init_tables();

    std::ifstream f(path, std::ios::binary);
    if (!f) {
        std::cerr << "info string nnue_sf19: cannot open " << path << '\n';
        return false;
    }

    auto candidate = std::make_shared<Network>();
    if (const char* stage = parse_network(f, *candidate)) {
        std::cerr << "info string nnue_sf19: invalid or incompatible network " << path
                  << " (" << stage << ")\n";
        return false;
    }

    std::shared_ptr<const Network> constNet = candidate;
    {
        std::lock_guard<std::mutex> lock(g_load_mutex);
        std::atomic_store_explicit(&g_active, constNet, std::memory_order_release);
        g_generation.fetch_add(1, std::memory_order_release);
    }
    std::cerr << "info string nnue_sf19: loaded SFNNv16 network " << path << '\n';
    return true;
}

bool is_loaded() {
    return std::atomic_load_explicit(&g_active, std::memory_order_acquire) != nullptr;
}

void unload() {
    std::lock_guard<std::mutex> lock(g_load_mutex);
    std::atomic_store_explicit(&g_active, std::shared_ptr<const Network>{},
                               std::memory_order_release);
    g_generation.fetch_add(1, std::memory_order_release);
}

EvalOut evaluate_raw(const Position& pos, int optimism) {
    init_tables();
    std::shared_ptr<const Network> net =
        std::atomic_load_explicit(&g_active, std::memory_order_acquire);
    if (!net) return EvalOut{};
#ifdef SF19_PROFILE
    auto p_t0 = std::chrono::steady_clock::now();
    EvalOut out = forward(*net, pos, optimism);
    auto p_t1 = std::chrono::steady_clock::now();
    p_calls.fetch_add(1, std::memory_order_relaxed);
    p_ns.fetch_add((unsigned long long)std::chrono::duration_cast<std::chrono::nanoseconds>(p_t1 - p_t0).count(),
                   std::memory_order_relaxed);
    return out;
#else
    return forward(*net, pos, optimism);
#endif
}

Value evaluate(const Position& pos, int optimism) {
    return Value(evaluate_raw(pos, optimism).finalValue);
}

}  // namespace hypersion::NNUE::SF19
