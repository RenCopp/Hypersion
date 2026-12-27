// Hypersion — Position class.
// Holds the board state and supports do_move / undo_move with a rollback stack
// of StateInfo nodes. Move generation, search and evaluation all read from the
// Position; only do_move / undo_move and FEN parsing mutate it.
//
// Supports orthodox chess and Chess960 (arbitrary king/rook castling setup,
// X-FEN castling rights, king-takes-rook UCI notation). Rook squares are
// tracked per castling right rather than assumed to be on corner files.
//

#ifndef HYPERSION_POSITION_H
#define HYPERSION_POSITION_H

#include <array>
#include <iosfwd>
#include <string>

#include "bitboard.h"
#include "types.h"

namespace hypersion {

// ---------------------------------------------------------------------------
// Fixed-capacity ValueList (Stockfish 19 misc.h::ValueList) -- no allocation.
// ---------------------------------------------------------------------------
template<typename T, int MaxSize>
class ValueList {
public:
    int size() const { return size_; }
    void clear() { size_ = 0; }
    void push_back(const T& value) {
        assert(size_ < MaxSize);
        values_[size_++] = value;
    }
    void push_back_if_lt(const T& value, const T& max) {
        assert(size_ < MaxSize);
        values_[size_] = value;
        size_ += (value < max);
    }
    const T* begin() const { return values_; }
    const T* end()   const { return values_ + size_; }
    const T& operator[](int i) const { return values_[i]; }
    T* make_space(int count) {
        T* result = &values_[size_];
        size_ += count;
        assert(size_ <= MaxSize);
        return result;
    }
private:
    T values_[MaxSize];
    int size_ = 0;
};

// ---------------------------------------------------------------------------
// DirtyPiece -- records a single piece transition produced by do_move so the
// NNUE accumulator can be updated incrementally without re-walking the board.
// Field layout and semantics match Stockfish 19 types.h::DirtyPiece.
// ---------------------------------------------------------------------------
struct DirtyPiece {
    Piece  pc;                    // moved piece (never NO_PIECE)
    Square from, to;              // to == SQ_NONE for promotions
    Square remove_sq, add_sq;     // castling / capture / promotion extras
    Piece  remove_pc, add_pc;
};

// ---------------------------------------------------------------------------
// DirtyThreat (Stockfish 19 types.h::DirtyThreat), packed into 32 bits.
// ---------------------------------------------------------------------------
struct DirtyThreat {
    static constexpr int PcSqOffset         = 0;
    static constexpr int ThreatenedSqOffset = 8;
    static constexpr int ThreatenedPcOffset = 16;
    static constexpr int PcOffset           = 20;

    DirtyThreat() { /* don't initialize data */ }
    explicit DirtyThreat(std::uint32_t raw) : data(raw) {}
    DirtyThreat(Piece pc, Piece threatened_pc, Square pc_sq, Square threatened_sq, bool add) {
        data = (std::uint32_t(add) << 31)
             | (std::uint32_t(pc) << PcOffset)
             | (std::uint32_t(threatened_pc) << ThreatenedPcOffset)
             | (std::uint32_t(threatened_sq) << ThreatenedSqOffset)
             | (std::uint32_t(pc_sq) << PcSqOffset);
    }

    Piece  pc()            const { return Piece((data >> PcOffset) & 0xf); }
    Piece  threatened_pc() const { return Piece((data >> ThreatenedPcOffset) & 0xf); }
    Square threatened_sq() const { return Square((data >> ThreatenedSqOffset) & 0xff); }
    Square pc_sq()         const { return Square((data >> PcSqOffset) & 0xff); }
    bool   add()           const { return (data >> 31) != 0; }
    std::uint32_t raw()    const { return data; }

private:
    std::uint32_t data;
};

// Stockfish 19 reserves 96 slots (80 max changes + 16 vector padding); use
// 128 for extra headroom without affecting the hot accumulator layout much.
using DirtyThreatList = ValueList<DirtyThreat, 128>;

struct DirtyThreats {
    DirtyThreatList list;
};

struct DirtyPawnPairs {
    Bitboard before[COLOR_NB];
    Bitboard after[COLOR_NB];
};

// NNUE accumulator state, one slot per StateInfo. Sole backend is SF19
// SFNNv16; there is no legacy SFNNv10 accumulator layout in this build.
// 64-byte alignment matches one cache line for the 1024-lane accumulator.
// SF19 (SFNNv16) lazy accumulator state: per-perspective i16 accumulator,
// all 8 PSQT buckets, per-perspective computed flags, and the dirties of the
// transition from the previous StateInfo to this one.
struct SF19AccState {
    alignas(64) std::int16_t acc[2][1024];  // lazily computed per perspective
    std::int32_t psqtAccumulation[2][8];    // all 8 piece-count buckets
    std::uint64_t generation[2];            // network generation per perspective
    bool computed[2];
    bool barrier;                           // NNUE chain barrier (fresh FEN root state)
    bool isNull;                            // transparent null-move state (no board change)
    DirtyPiece     dirtyPiece;              // transition from previous StateInfo
    DirtyThreats   dirtyThreats;
    DirtyPawnPairs dirtyPawnPairs;
};

struct NNUEAccState {
    SF19AccState sf19;
};

// StateInfo — one entry per ply on the rollback stack.
// Fields above the comment are needed for undo_move; below are derived caches
// that the next ply's set_check_info() recomputes (kept here so search can
// look at the parent ply without recomputing).
// ---------------------------------------------------------------------------
struct StateInfo {
    Key      pawnKey;
    Key      materialKey;
    Key      nonPawnKey[COLOR_NB];   // hash of all non-pawn pieces, per color
    Key      minorKey;               // for correction history (M6+)

    Value    nonPawnMaterial[COLOR_NB];
    int      castlingRights;
    int      rule50;
    int      pliesFromNull;
    Square   epSquare;

    // -------- Below: copied/recomputed each do_move ------------------------
    Key      key;
    Bitboard checkersBB;
    Piece    capturedPiece;
    int      repetition;             // # of times this key seen in stack (0,1,2)

    // Pin / check geometry — refreshed by Position::set_check_info() after each move.
    Bitboard blockersForKing[COLOR_NB];
    Bitboard pinners       [COLOR_NB];
    Bitboard checkSquares  [PIECE_TYPE_NB];

    StateInfo* previous;

    // Lazy NNUE accumulator + transition dirties. Filled by do_move, computed
    // lazily per perspective by src/nnue_sf19.cpp::forward().
    NNUEAccState nnue;
};

// Move list / undo stack capacity — enough for any realistic game length.
constexpr int MAX_GAME_PLIES = 2048;

// ---------------------------------------------------------------------------
// Position class
// ---------------------------------------------------------------------------
class Position {
public:
    static void init();

    Position() = default;
    Position(const Position&)            = delete;
    Position& operator=(const Position&) = delete;

    // FEN I/O ---------------------------------------------------------------
    Position& set(const std::string& fen, StateInfo* si);
    std::string fen() const;

    // Squares / pieces ------------------------------------------------------
    Piece    piece_on(Square s)             const { return board[s]; }
    const Piece* piece_array()              const { return board; }
    bool     empty(Square s)                const { return board[s] == NO_PIECE; }
    Square   ep_square()                    const { return st->epSquare; }

    Bitboard pieces()                       const { return byTypeBB[ALL_PIECES]; }
    Bitboard pieces(PieceType pt)           const { return byTypeBB[pt]; }
    Bitboard pieces(PieceType p1, PieceType p2) const { return byTypeBB[p1] | byTypeBB[p2]; }
    Bitboard pieces(Color c)                const { return byColorBB[c]; }
    Bitboard pieces(Color c, PieceType pt)  const { return byColorBB[c] & byTypeBB[pt]; }
    Bitboard pieces(Color c, PieceType p1, PieceType p2) const { return byColorBB[c] & (byTypeBB[p1] | byTypeBB[p2]); }

    template<PieceType Pt>
    Square square(Color c) const { return lsb(pieces(c, Pt)); }

    int      count(Color c, PieceType pt)   const { return popcount(pieces(c, pt)); }
    int      count(PieceType pt)            const { return popcount(pieces(pt)); }

    // State queries ---------------------------------------------------------
    Color    side_to_move()                 const { return sideToMove; }
    int      game_ply()                     const { return gamePly; }
    int      rule50_count()                 const { return st->rule50; }
    int      castling_rights(Color c)       const { return st->castlingRights & (c == WHITE ? WHITE_CASTLING : BLACK_CASTLING); }
    bool     can_castle(CastlingRights cr)  const { return st->castlingRights & cr; }
    // The actual square of the rook that participates in castling for `cr`.
    // In standard chess this is FILE_H (for OO) or FILE_A (for OOO) on the
    // home rank; in Chess960 it can be any file on the home rank.
    Square   castling_rook_square(CastlingRights cr) const { return castlingRookSquare[cr]; }
    // True when the current castling rights cannot be described by the
    // orthodox king-e/file-rook setup (Chess960 / X-FEN): a castling rook is
    // off its corner file or a king with castling rights is off the e-file.
    bool     is_chess960() const {
        for (CastlingRights cr : { WHITE_OO, WHITE_OOO, BLACK_OO, BLACK_OOO })
            if (st->castlingRights & cr) {
                const Color  c        = (cr == WHITE_OO || cr == WHITE_OOO) ? WHITE : BLACK;
                const Square rs       = castlingRookSquare[cr];
                const Square ksq      = square<KING>(c);
                const bool   kingSide = (cr == WHITE_OO || cr == BLACK_OO);
                if (file_of(ksq) != FILE_E) return true;
                if (kingSide  && file_of(rs) != FILE_H) return true;
                if (!kingSide && file_of(rs) != FILE_A) return true;
            }
        return false;
    }
    // Explicit UCI_Chess960 protocol mode (set by uci.cpp and copied into
    // search workers). Unlike is_chess960(), this does not depend on the
    // board: it requires king-takes-rook castling notation even from a
    // standard-looking setup and survives positions with no castling rights.
    bool     chess960_mode() const { return chess960Mode; }
    void     set_chess960_mode(bool enabled) { chess960Mode = enabled; }
    StateInfo* state()                      const { return st; }   // for NNUE incremental updates
    Bitboard checkers()                     const { return st->checkersBB; }
    Bitboard blockers_for_king(Color c)     const { return st->blockersForKing[c]; }
    Bitboard pinners(Color c)               const { return st->pinners[c]; }
    Bitboard check_squares(PieceType pt)    const { return st->checkSquares[pt]; }
    Key      key()                          const { return st->key; }
    Key      pawn_key()                     const { return st->pawnKey; }
    Key      material_key()                 const { return st->materialKey; }
    Key      minor_key()                    const { return st->minorKey; }
    Key      non_pawn_key(Color c)          const { return st->nonPawnKey[c]; }
    Value    non_pawn_material(Color c)     const { return st->nonPawnMaterial[c]; }
    Value    non_pawn_material()            const { return st->nonPawnMaterial[WHITE] + st->nonPawnMaterial[BLACK]; }
    Piece    captured_piece()               const { return st->capturedPiece; }
    int      repetition()                   const { return st->repetition; }
    bool     is_draw(int ply) const;
    // 2026-05-17 audit #4: SF18 position.cpp:1432 — returns true if a move
    // exists in this position that draws by repetition (cuckoo table lookup).
    // Lets search return an early VALUE_DRAW alpha-bump when alpha < 0,
    // catching forced-repetition draws that would otherwise be missed.
    bool     upcoming_repetition(int ply) const;

    // Attack queries --------------------------------------------------------
    Bitboard attackers_to(Square s)                   const { return attackers_to(s, pieces()); }
    Bitboard attackers_to(Square s, Bitboard occupied) const;

    // Move properties -------------------------------------------------------
    bool     legal(Move m)         const;
    bool     pseudo_legal(Move m)  const;
    bool     capture(Move m)       const;
    bool     capture_or_promotion(Move m) const;
    bool     gives_check(Move m)   const;
    Piece    moved_piece(Move m)   const { return board[m.from_sq()]; }

    // Static Exchange Evaluation — Stockfish-style swap-off, returns true iff
    // the SEE value of `m` is at least `threshold`. Implementation in
    // position.cpp (see_ge).
    bool     see_ge(Move m, Value threshold = VALUE_ZERO) const;

    // Mutation --------------------------------------------------------------
    void do_move  (Move m, StateInfo& newSt);
    void do_move  (Move m, StateInfo& newSt, bool givesCheck);
    void undo_move(Move m);
    void do_null_move  (StateInfo& newSt);
    void undo_null_move();

    // Recompute st->repetition based on the current StateInfo->previous chain.
    // Use after the chain is reattached externally (e.g. Worker::prepare
    // copying history from srcPos). set() runs this once at FEN parse but
    // can't see history that exists in StateInfos linked AFTER set() returns.
    void recompute_repetition();

    // Debug -----------------------------------------------------------------
    bool        pos_is_ok() const;
    std::string pretty()    const;

private:
    void put_piece (Piece pc, Square s, DirtyThreats* dts = nullptr);
    void remove_piece(Square s, DirtyThreats* dts = nullptr);
    void swap_piece(Square s, Piece pc, DirtyThreats* dts = nullptr);
    void move_piece(Square from, Square to, DirtyThreats* dts = nullptr);
    template<bool ComputeRay = true>
    void update_piece_threats(Piece pc, bool putPiece, Square s,
                              DirtyThreats* dts,
                              Bitboard noRaysContaining = ~Bitboard(0)) const;
    void set_castling_right(Color c, Square rfrom);
    void set_check_info();
    void set_state();

    // Slider blockers helper used both by set_check_info() and by
    // legal()/gives_check() probing of discovered checks.
    Bitboard slider_blockers(Bitboard sliders, Square s, Bitboard& pinners) const;

    // Board representation
    Piece     board[SQUARE_NB] = {};
    Bitboard  byTypeBB [PIECE_TYPE_NB] = {};
    Bitboard  byColorBB[COLOR_NB]      = {};
    int       pieceCount[PIECE_NB]     = {};

    // Castling — castlingRightsMask[s] tells which rights to clear when a piece
    // moves from (or onto) square s.  castlingRookSquare[cr] = origin rook sq.
    int       castlingRightsMask[SQUARE_NB] = {};
    Square    castlingRookSquare[CASTLING_RIGHT_NB] = {};
    Bitboard  castlingPath[CASTLING_RIGHT_NB] = {};

    Color     sideToMove = WHITE;
    int       gamePly    = 0;
    StateInfo* st        = nullptr;
    bool      chess960Mode = false;   // explicit UCI_Chess960 protocol mode
};

// Render a move as UCI text. Castling uses orthodox king-to-G/C notation
// (e1g1) by default, and king-takes-rook notation (e1h1) when the explicit
// UCI_Chess960 mode is active on `pos`. `pos` must be the position in which
// the move is to be played.
std::string move_to_uci(Move m, const Position& pos);

std::ostream& operator<<(std::ostream& os, const Position& pos);

}  // namespace hypersion

#endif  // HYPERSION_POSITION_H
