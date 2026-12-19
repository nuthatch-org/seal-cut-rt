#!/usr/bin/env python3
"""Writes vectors/: the golden cases for seal-cut-rt, from Nuthatch's unit tests.

Each case is a transcription of a test (or an edge case beside one) into a request of the wire
protocol (README.md, "Wire protocol"). The expected reply is what `reference/` prints: Nuthatch's own
Rust code, copied verbatim. Where the Rust test asserts a value, the case carries it as `pinned`, and
this script refuses to write anything unless the reference agrees, so a transcription mistake cannot
become a golden vector.

    python3 scripts/gen_vectors.py [--reference PATH]

Without `--reference`, it builds `reference/` with cargo, into a target directory outside the tree.
"""

import argparse
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NUTHATCH_COMMIT = "634cc121"
U64_MAX = 2**64 - 1

SPAN_OFF = U64_MAX
SPAN_REAL = 10_800
ARBITRUM_SPAN = 86_400
SEAL_DIRECT_BATCH = 20_000
SEAL_DIRECT_BYTES = 64 * 1024 * 1024
RECOVERY_STREAK = 4
MAX_RECOVERY_STREAK = 64


# ---- Rows, as Nuthatch's tests build them -------------------------------------------------------


def entity_json(block, i):
    """src/indexer.rs tests: `entity_json`."""
    return '{"table":"t__x","block_number":%d,"log_index":%d,"v":"%d"}' % (block, i, i)


def doc_json_len(block, i, size):
    """src/indexer.rs tests: `doc_json`, whose length is all the cut reads."""
    return len('{"table":"t__doc","block_number":%d,"log_index":%d,"doc":""}' % (block, i)) + size


def corpus_row(block, i):
    """src/indexer.rs tests: `corpus`."""
    return '{"block":%d,"i":%d}' % (block, i)


def groups_of(rows):
    """(block, json_len) rows in order, as run-length groups (block, count, json_len)."""
    out = []
    for block, length in rows:
        if out and out[-1][0] == block and out[-1][2] == length:
            out[-1][1] += 1
        else:
            out.append([block, 1, length])
    return out


def entities_for(blocks, per_block):
    return [(b, len(entity_json(b, i))) for b in range(blocks) for i in range(per_block)]


def corpus(blocks):
    return [(b, len(corpus_row(b, i))) for b in range(blocks) for i in range((b % 7) + 1)]


def opt(v):
    return "-" if v is None else str(v)


def flat(groups):
    return " ".join("%d %d %d" % tuple(g) for g in groups)


# ---- A model of AdaptiveWindow, only to choose the operations a looping test issues --------------
# The expected replies still come from the reference; `check_model` compares the two on every case.


class Window:
    def __init__(self, initial, target, lo, hi):
        lo1 = max(lo, 1)
        if lo1 > hi:
            raise OverflowError("clamp")
        self.window = min(max(initial, lo1), hi)
        self.target = max(target, 1)
        self.min = lo1
        self.max = hi
        self.served_whole_ = 0
        self.hard_max = hi
        self.learned = None
        self.whole_streak = 0
        self.streak_needed = RECOVERY_STREAK
        self.probing = False
        self.halved = False

    def served_whole(self, width):
        self.served_whole_ = max(self.served_whole_, width)
        if self.max < self.hard_max and width == self.max:
            self.whole_streak += 1
            if self.whole_streak >= self.streak_needed:
                if self.probing:
                    self.streak_needed = RECOVERY_STREAK
                self.probing = True
                self.max = min(min(self.max * 2, U64_MAX), self.hard_max)
                if self.learned is None or self.max > self.learned:
                    self.learned = self.max if self.max < self.hard_max else None
                self.whole_streak = 0

    def observed(self, logs):
        w = self.window
        if logs == 0:
            nxt = min(w * 4, U64_MAX)
        else:
            scaled = (w * self.target // logs) % 2**64
            nxt = min(max(scaled, max(w // 4, 1)), min(w * 4, U64_MAX))
        ec = self.max if self.served_whole_ == 0 else min(min(self.served_whole_ * 4, U64_MAX), self.max)
        self.window = min(max(nxt, self.min), max(ec, self.min))

    def served_by_splitting(self, narrowest):
        w = max(narrowest, self.min)
        self.max = min(self.max, w)
        self.window = min(self.window, self.max)
        self.learned = w if self.learned is None else min(self.learned, w)
        self.whole_streak = 0
        if self.probing:
            self.streak_needed = min(self.streak_needed * 2, MAX_RECOVERY_STREAK)
            self.probing = False

    def too_large(self):
        self.window = max(self.window // 2, self.min)
        self.whole_streak = 0
        self.halved = True

    def served(self, width):
        if not self.halved:
            self.served_whole(width)
        elif width == self.window:
            self.halved = False
            self.served_by_splitting(width)

    def set_max(self, m):
        self.hard_max = max(m, self.min)
        self.max = self.hard_max if self.learned is None else min(self.learned, self.hard_max)
        self.window = min(self.window, self.max)

    def capped_at(self, c):
        if c is not None:
            self.set_max(min(c, self.hard_max))

    def apply(self, op):
        name, arg = op
        if name == "observed":
            self.observed(arg)
        elif name == "served_whole":
            self.served_whole(arg)
        elif name == "served_by_splitting":
            self.served_by_splitting(arg)
        elif name == "too_large":
            self.too_large()
        elif name == "served":
            self.served(arg)
        elif name == "set_max":
            self.set_max(arg)
        elif name == "capped_at":
            self.capped_at(arg)
        else:
            raise ValueError(name)

    def reply(self):
        return "OK %d %d %d %d %s %d %d %d %d" % (
            self.window, self.max, self.hard_max, self.served_whole_, opt(self.learned),
            self.whole_streak, self.streak_needed, int(self.probing), int(self.halved))


def window_line(params, ops):
    words = ["window"] + [str(p) for p in params]
    for name, arg in ops:
        words.append(name)
        if name == "capped_at":
            words.append(opt(arg))
        elif name != "too_large":
            words.append(str(arg))
    return " ".join(words)


class WindowScript:
    """Builds a test's operations step by step, so an argument can read the state (`w.ceiling()`)."""

    def __init__(self, *params):
        self.params = params
        self.model = Window(*params)
        self.ops = []

    def do(self, name, arg=None, times=1):
        for _ in range(times):
            value = arg(self.model) if callable(arg) else arg
            self.ops.append((name, value))
            self.model.apply((name, value))
        return self

    def line(self):
        return window_line(self.params, self.ops)


# ---- Cases --------------------------------------------------------------------------------------


class Case:
    def __init__(self, name, origin, request, input, pinned=None, issue=None, note=None):
        self.name = name
        self.origin = origin
        self.request = request
        self.input = input
        self.pinned = pinned or {}
        self.issue = issue
        self.note = note


def ceiling_cases():
    t = "src/indexer.rs::tests::"
    cases = []

    def add(name, origin, mode, depth, tip, tag, pinned=None, issue=None, note=None):
        cases.append(Case(name, origin, "ceiling %s %d %d %s" % (mode, depth, tip, opt(tag)),
                          {"finality": mode, "depth": depth, "tip": tip, "finalized_tag": tag},
                          {"ceiling": pinned} if pinned is not None else None, issue, note))

    add("depth_behind_tip", t + "depth_finality_seals_behind_the_tip", "depth", 64, 1000, None, 936)
    add("depth_never_underflows_near_genesis", t + "depth_finality_seals_behind_the_tip",
        "depth", 64, 10, None, 0)
    add("tag_used_when_present", t + "finalized_tag_is_used_when_present_else_falls_back",
        "tag", 1800, 10_000, 8_500, 8_500)
    add("tag_absent_falls_back", t + "finalized_tag_is_used_when_present_else_falls_back",
        "tag", 1800, 10_000, None, 8_200)
    for tag in (10_000, 10_050):
        add("tag_at_or_past_tip_%d_distrusted" % tag,
            t + "a_finalized_tag_at_or_past_the_tip_falls_back_to_depth", "tag", 1800, 10_000, tag,
            8_200, "#1667")
    add("tag_just_below_tip_trusted", t + "a_finalized_tag_at_or_past_the_tip_falls_back_to_depth",
        "tag", 1800, 10_000, 9_998, 9_998, "#1667")
    edge = "core/src/window.rs::seal_ceiling (edge)"
    add("depth_ignores_a_tag", edge, "depth", 64, 1000, 999, 936)
    add("tag_equal_to_tip_with_zero_fallback", edge, "tag", 0, 5, 5, 5, "#1667",
        "distrusted, and the fallback depth is 0, so the tip itself")
    add("tag_at_genesis", edge, "tag", 1800, 0, 0, 0)
    add("tag_zero_below_tip", edge, "tag", 1800, 10_000, 0, 0)
    add("depth_max", edge, "depth", U64_MAX, U64_MAX, None, 0)
    add("depth_zero_at_max_tip", edge, "depth", 0, U64_MAX, None, U64_MAX)
    add("tag_below_max_tip", edge, "tag", 7, U64_MAX, U64_MAX - 1, U64_MAX - 1)
    add("tag_at_max_tip", edge, "tag", 7, U64_MAX, U64_MAX, U64_MAX - 7)
    return cases


def rollback_cases():
    t = "core/src/cursor.rs::tests::"
    edge = "core/src/cursor.rs::rollback_reorg (edge)"
    cases = []

    def add(name, origin, ancestor, start, last, sealed, pinned=None, issue=None, note=None):
        req = "rollback %d %s %s %s" % (ancestor, opt(start), opt(last), opt(sealed))
        cases.append(Case(name, origin, req, {"ancestor": ancestor, "start_block": start,
                                              "last_block": last, "sealed_through": sealed},
                          pinned, issue, note))

    # The fixture: START_BLOCK_KEY 1, LAST_BLOCK_KEY 12, nothing sealed.
    add("rewinds_the_cursor", t + "a_rollback_retracts_what_the_fork_took_and_rewinds_the_cursor",
        11, 1, 12, None, {"outcome": "rewind", "resume": 12})
    add("never_reached_the_fork", t + "a_nest_that_never_reached_the_fork_is_left_alone",
        12, 1, 12, None, {"outcome": "noop", "resume": 13})
    add("below_sealed_is_terminal", t + "a_fork_below_the_sealed_watermark_is_terminal_and_touches_nothing",
        10, 1, 12, 11, {"outcome": "terminal", "fork": "reorg", "ancestor": 10})
    add("at_sealed_rewinds", edge, 11, 1, 12, 11, {"outcome": "rewind", "resume": 12},
        note="an ancestor equal to the watermark is not below it")
    add("deepest_fork_rewinds_to_origin", edge, 0, 1, 12, None, {"outcome": "rewind", "resume": 1},
        "#2174", "detect_reorg's Some(0): no checkpoint survived")
    add("deepest_fork_below_sealed", edge, 0, 1, 12, 5,
        {"outcome": "terminal", "fork": "deepest", "ancestor": 0})
    add("deepest_fork_resumes_at_start_block", edge, 0, 100, 150, None,
        {"outcome": "rewind", "resume": 100}, "#2174")
    add("origin_floor_lifts_ancestor_past_last", edge, 5, 100, 50, None,
        {"outcome": "noop", "resume": 100}, "#2174")
    add("missing_last_block_is_noop", edge, 40, 1, None, None, {"outcome": "noop", "resume": 41})
    add("start_block_zero", edge, 0, 0, 3, None, {"outcome": "rewind", "resume": 1})
    add("missing_start_block", edge, 7, None, 9, 7, {"outcome": "rewind", "resume": 8})
    add("sealed_past_last_terminal", edge, 20, 1, 30, 25,
        {"outcome": "terminal", "fork": "reorg", "ancestor": 20})
    add("noop_even_below_sealed", edge, 12, 1, 12, 100, {"outcome": "noop", "resume": 13},
        note="a nest that never reached the fork is left alone before the watermark is read")
    add("max_ancestor_overflows", edge, U64_MAX, None, None, None, {"outcome": "panic"},
        note="`ancestor + 1` overflows: Nuthatch's debug and test builds panic")
    add("max_ancestor_rewind_impossible", edge, U64_MAX - 1, None, U64_MAX, None,
        {"outcome": "rewind", "resume": U64_MAX})
    return cases


def provisional_cases():
    edge = "seal/src/cut.rs::provisional"
    cases = []

    def add(name, rows, nbytes, floor, oldest, cut_time, pinned, issue=None):
        cases.append(Case(name, edge, "provisional %d %d %d %s %s" % (rows, nbytes, floor, opt(oldest), opt(cut_time)),
                          {"rows": rows, "bytes": nbytes, "floor": floor, "oldest": oldest, "cut_time": cut_time},
                          {"provisional": pinned}, issue))

    add("under_every_floor", 999, 1000, 1000, None, None, True, "#1150")
    add("at_the_row_floor", 1000, 1000, 1000, None, None, False, "#1150")
    add("at_the_byte_floor", 3, 16 * 1024 * 1024, 1000, None, None, False)
    add("just_under_the_byte_floor", 3, 16 * 1024 * 1024 - 1, 1000, None, None, True)
    add("aged_tail_is_final", 3, 100, 1000, 0, 10_800, False, "#2084")
    add("almost_aged_tail_is_provisional", 3, 100, 1000, 1, 10_800, True, "#2084")
    add("no_timestamps_keep_the_row_floor", 3, 100, 1000, None, 99_999, True, "#2084")
    add("cut_time_before_oldest", 3, 100, 1000, 50_000, 10, True)
    add("zero_floor_is_never_provisional", 0, 0, 0, None, None, False)
    return cases


def cut_cases():
    t = "src/indexer.rs::tests::"
    cases = []

    def scan(name, origin, mode, frontier, span, rows, pinned=None, issue=None, note=None, groups=None):
        g = groups if groups is not None else groups_of(rows)
        req = ("scan %s %d %d %s" % (mode, frontier, span, flat(g))).rstrip()
        cases.append(Case(name, origin, req, {"command": "scan", "mode": mode, "frontier": frontier,
                                              "seal_span": span, "groups": g}, pinned, issue, note))

    def take(name, origin, cmd, hold, range_to, span, rows, pinned=None, issue=None, note=None, groups=None):
        g = groups if groups is not None else groups_of(rows)
        req = ("%s %d %d %d %s" % (cmd, hold, range_to, span, flat(g))).rstrip()
        cases.append(Case(name, origin, req, {"command": cmd, "hold_from": hold, "range_to": range_to,
                                              "seal_span": span, "groups": g}, pinned, issue, note))

    short = entities_for(100, 3)
    scan("tip_holds_below_batch", t + "the_tip_path_holds_below_the_batch_threshold",
         "push", 99, SPAN_OFF, short, {"cut": None}, "#1067")
    scan("tip_empty_range", t + "the_tip_path_holds_below_the_batch_threshold",
         "push", 99, SPAN_OFF, [], {"cut": None})

    # The test's corpus runs to block 29,999. The scan stops at the cut (5,001), so blocks past
    # 5,100 cannot change any answer here; the ceiling stays the test's.
    dense = [(b, len(entity_json(b, i))) for b in range(5_100) for i in range((b % 7) + 1)]
    note = "corpus truncated at block 5,100; the cut is at 5,001 and the ceiling is the test's 29,999"
    origin = t + "the_tip_path_cuts_at_the_same_block_as_the_backfill_path"
    scan("tip_dense_span_real", origin, "push", 29_999, SPAN_REAL, dense, {"cut": 5_001}, "#1199", note)
    scan("tip_dense_span_off", origin, "push", 29_999, SPAN_OFF, dense, {"cut": 5_001}, None, note)
    take("backfill_dense_span_real", origin, "take", U64_MAX, 29_999, SPAN_REAL, dense, {"cut": 5_001}, "#1199", note)
    take("backfill_dense_span_off", origin, "take", U64_MAX, 29_999, SPAN_OFF, dense, {"cut": 5_001}, None, note)
    take("backfill_dense_unbounded", origin, "take", U64_MAX, U64_MAX, SPAN_OFF, dense, {"cut": 5_001}, None, note)

    sparse = [(b, len(entity_json(b, 0))) for b in range(0, 60_000, 500)]
    scan("tip_sparse_span_cut", origin, "push", 59_999, SPAN_REAL, sparse, {"cut": 10_799}, "#1199")
    take("backfill_sparse_span_cut", origin, "take", 60_000, 59_999, SPAN_REAL, sparse, {"cut": 10_799}, "#1199")

    docs = [(b, doc_json_len(b, 0, 1024 * 1024)) for b in range(100)]
    total, expected = 0, None
    for b, length in docs:
        total += length
        if total >= SEAL_DIRECT_BYTES:
            expected = b
            break
    origin = t + "rows_carrying_documents_are_cut_by_bytes"
    scan("tip_byte_cut", origin, "push", 99, SPAN_OFF, docs, {"cut": expected})
    take("backfill_byte_cut", origin, "take", U64_MAX, 99, SPAN_OFF, docs, {"cut": expected})

    byte_rows = [(b, doc_json_len(b, i, 200_000 + ((b * 7_919 + i) % 500_000)))
                 for b in range(240) for i in range((b % 2) + 1)]
    take("byte_cuts_drain", t + "a_byte_cut_is_the_same_however_the_range_was_fetched", "drain",
         U64_MAX, U64_MAX, SPAN_OFF, byte_rows, {"min_segments": 2}, None,
         "the final pass of seal_through_windows: nothing held back")

    eight = [(b, len("%d:0" % b)) for b in range(1, 9)]
    origin = t + "the_span_cut_does_not_reach_past_the_range"
    take("span_cut_not_past_range", origin, "take", U64_MAX, 8, ARBITRUM_SPAN, eight, {"cut": None}, "#1199")
    scan("span_cut_not_past_frontier", origin, "at", 8, ARBITRUM_SPAN, eight, {"cut": None}, "#1199")

    nine = entities_for(9_000, 5)
    origin = t + "two_tip_schedules_produce_the_same_cuts"
    take("tip_schedule_cuts_span_off", origin, "drain", U64_MAX, 8_999, SPAN_OFF, nine,
         {"cuts": [3_999, 7_999]}, "#1067", "cuts_of: every finalized row at once")
    take("tip_schedule_cuts_span_real", origin, "drain", U64_MAX, 8_999, SPAN_REAL, nine,
         {"cuts": [3_999, 7_999]}, "#1067")

    scan("dropping_the_tip_threshold_is_visible", t + "dropping_the_tip_threshold_is_visible",
         "push", 99, SPAN_OFF, entities_for(3, 10), {"cut": None}, "#1067")

    tail = corpus(5_200)
    would_cut = tail[SEAL_DIRECT_BATCH - 1][0]
    origin = t + "take_sealable_holds_the_refetched_tail_back"
    note = "corpus truncated at block 5,200; the cut is at %d" % would_cut
    take("tail_held_at_cut", origin, "take", would_cut, U64_MAX, SPAN_OFF, tail, {"cut": None}, "#1144", note)
    take("tail_held_below_cut", origin, "take", would_cut - 1, U64_MAX, SPAN_OFF, tail, {"cut": None}, "#1144", note)
    take("tail_released_past_cut", origin, "take", would_cut + 1, U64_MAX, SPAN_OFF, tail,
         {"cut": would_cut, "min_rows": SEAL_DIRECT_BATCH}, "#1144", note)

    take("drain_is_while_not_if", t + "seal_boundaries_are_identical_across_fetch_windows", "drain",
         U64_MAX, U64_MAX, SPAN_OFF, corpus(12_000), {"min_segments": 2}, "#980 #1015",
         "corpus truncated at block 12,000; one call must take every sealable segment")

    edge = "seal/src/cut.rs::CutScan (edge)"
    scan("push_at_stops_past_span_end", edge, "at", 100, 10, [(5, 1), (14, 1), (15, 1)],
         {"cut": 14, "rows": 2, "stopped": 1}, "#1199")
    scan("push_ignores_span_end", edge, "push", 100, 10, [(5, 1), (14, 1), (15, 1)],
         {"cut": 14, "rows": 3, "stopped": 0}, "#1199")
    scan("span_end_beyond_frontier", edge, "at", 13, 10, [(5, 1), (14, 1), (15, 1)],
         {"cut": None, "rows": 3}, "#1199")
    scan("zero_span_is_off", edge, "at", 100, 0, [(5, 1), (500, 1)], {"cut": None})
    scan("span_one_cuts_at_first", edge, "at", 100, 1, [(5, 1), (5, 1), (6, 1)],
         {"cut": 5, "rows": 2, "stopped": 1})
    scan("row_threshold_exact", edge, "push", 0, SPAN_OFF, [], {"cut": 7, "rows": SEAL_DIRECT_BATCH},
         groups=[[7, SEAL_DIRECT_BATCH, 1], [8, 5, 1]])
    scan("row_threshold_minus_one", edge, "push", 0, SPAN_OFF, [], {"cut": None},
         groups=[[7, SEAL_DIRECT_BATCH - 1, 1]])
    scan("byte_threshold_in_one_row", edge, "push", 0, SPAN_OFF, [], {"cut": 9, "rows": 2},
         groups=[[3, 1, 10], [9, 1, SEAL_DIRECT_BYTES - 10], [10, 1, 1]])
    scan("bytes_saturate", edge, "push", 0, SPAN_OFF, [], {"cut": 4, "rows": 1},
         groups=[[4, 1, U64_MAX], [5, 1, U64_MAX]])
    scan("size_and_span_cut_take_the_earlier", edge, "at", 1_000, 50, [], {"cut": 20},
         groups=[[10, 19_999, 1], [20, 1, 1]])
    scan("span_end_saturates", edge, "at", U64_MAX, U64_MAX, [], {"cut": U64_MAX},
         groups=[[U64_MAX - 3, 1, 1], [U64_MAX, 1, 1]])
    scan("first_row_past_span_frontier", edge, "at", 5, 1, [], {"cut": 5, "first": 5},
         groups=[[5, 1, 1], [9, 1, 1]])
    take("nothing_eligible", "src/indexer.rs::take_sealable (edge)", "take", 3, U64_MAX, SPAN_OFF, [],
         {"cut": None}, "#1144", groups=[[3, 1, 1], [4, 1, 1]])
    take("hold_zero", "src/indexer.rs::take_sealable (edge)", "take", 0, U64_MAX, 1, [],
         {"cut": None}, "#1144", groups=[[0, 1, 1]])
    take("frontier_is_hold_minus_one", "src/indexer.rs::take_sealable (edge)", "take", 11, U64_MAX, 5, [],
         {"cut": 10}, "#1144 #1199", groups=[[6, 1, 1], [10, 2, 1], [12, 1, 1]])
    take("drain_with_tail_held", "src/indexer.rs::drain_all_sealable (edge)", "drain", 11, U64_MAX, 2, [],
         {"cuts": [2, 4, 6, 8, 10]}, "#980 #1144",
         groups=[[1, 1, 1], [2, 1, 1], [3, 1, 1], [4, 1, 1], [5, 1, 1], [6, 1, 1], [7, 1, 1],
                 [8, 1, 1], [9, 1, 1], [10, 1, 1], [11, 1, 1], [12, 1, 1]])
    take("drain_nothing", "src/indexer.rs::drain_all_sealable (edge)", "drain", U64_MAX, U64_MAX, SPAN_OFF,
         [], {"cuts": []}, groups=[])
    return cases


def window_cases():
    t = "src/chunker.rs::tests::"
    cases = []

    def add(name, origin, script, pinned=None, issue=None, note=None):
        cases.append(Case(name, origin, script.line(),
                          {"new": list(script.params),
                           "ops": [[n, a] for n, a in script.ops]}, pinned, issue, note))

    W = WindowScript
    add("shrinks_on_overshoot", t + "shrinks_on_overshoot_grows_on_undershoot",
        W(100, 2000, 1, 100_000).do("observed", 8000), {"window": 25})
    add("grows_on_undershoot", t + "shrinks_on_overshoot_grows_on_undershoot",
        W(100, 2000, 1, 100_000).do("observed", 8000).do("observed", 500), {"window": 100})
    add("zero_logs_grows_4x", t + "zero_logs_grows_capped_at_4x",
        W(1000, 2000, 1, 100_000).do("observed", 0), {"window": 4000})
    add("damped_shrink_above_min", t + "respects_bounds_and_damping",
        W(1000, 2000, 10, 5000).do("observed", 1_000_000), {"window": 250})
    add("growth_capped_at_max", t + "respects_bounds_and_damping",
        W(4000, 2000, 1, 5000).do("observed", 0), {"window": 5000})
    add("too_large_halves", t + "too_large_halves", W(2000, 2000, 1, 100_000).do("too_large"),
        {"window": 1000})

    origin = t + "a_ceiling_lowered_by_a_refusal_recovers_after_clean_windows"
    s = W(1000, 2000, 1, 100_000).do("served_by_splitting", 10)
    add("refusal_lowers_ceiling", origin, s, {"ceiling": 10, "window": 10}, "#672 #1170")
    s.do("served_whole", 10, RECOVERY_STREAK)
    add("four_clean_windows_double", origin, s, {"ceiling": 20}, "#1170")
    s.do("observed", 0)
    add("window_climbs_through_damping", origin, s, {"window": 20}, "#1170")
    s.do("served_whole", 20, RECOVERY_STREAK)
    add("doubles_again", origin, s, {"ceiling": 40}, "#1170")
    s.do("served_whole", lambda w: w.max, 200)
    add("recovery_bounded_by_construction", origin, s, {"ceiling": 100_000}, "#1170")

    origin = t + "a_recovery_refused_again_waits_longer_before_the_next"
    s = W(1000, 2000, 1, 100_000).do("served_by_splitting", 250)
    refusals = 0
    for _ in range(1000):
        width = s.model.window
        if width > 300:
            refusals += 1
            s.do("served_by_splitting", width // 2)
        else:
            s.do("served_whole", width).do("observed", 0)
    assert refusals == 18, refusals
    add("refused_recovery_waits_longer", origin, s, {"streak_needed": MAX_RECOVERY_STREAK}, "#1787",
        "the 1,000 windows of the test, unrolled: 18 refusals")

    origin = t + "a_recovered_ceiling_that_holds_ends_the_longer_wait"
    s = W(1000, 2000, 1, 100_000).do("served_by_splitting", 250).do("served_whole", 250, RECOVERY_STREAK)
    add("recovered_to_500", origin, s, {"ceiling": 500}, "#1787")
    s.do("served_by_splitting", 250)
    add("refused_at_500", origin, s, {"ceiling": 250}, "#1787")
    s.do("served_whole", 250, RECOVERY_STREAK)
    add("refused_recovery_waits", origin, s, {"ceiling": 250}, "#1787")
    s.do("served_whole", 250, RECOVERY_STREAK)
    add("longer_wait_served", origin, s, {"ceiling": 500}, "#1787")
    s.do("served_whole", 500, RECOVERY_STREAK * 2)
    add("held_for_the_longer_streak", origin, s, {"ceiling": 1000}, "#1787")
    s.do("served_whole", 1000, RECOVERY_STREAK)
    add("wait_back_to_four", origin, s, {"ceiling": 2000}, "#1787")

    origin = t + "stale_wider_windows_completing_after_a_refusal_are_not_recovery_evidence"
    s = W(1000, 2000, 1, 100_000).do("served_by_splitting", 10).do("served_whole", 6250, RECOVERY_STREAK * 2)
    add("stale_wider_windows_ignored", origin, s, {"ceiling": 10}, "#1170")
    s.do("served_whole", 10, RECOVERY_STREAK)
    add("windows_at_ceiling_count", origin, s, {"ceiling": 20}, "#1170")

    add("narrower_success_not_evidence",
        t + "a_window_served_whole_below_the_ceiling_is_not_evidence_about_the_ceiling",
        W(1000, 2000, 1, 100_000).do("served_by_splitting", 100).do("served_whole", 50, RECOVERY_STREAK * 3),
        {"ceiling": 100}, "#1170")

    origin = t + "a_fresh_refusal_restarts_the_recovery_count"
    s = (W(1000, 2000, 1, 100_000).do("served_by_splitting", 10).do("served_whole", 10, RECOVERY_STREAK - 1)
         .do("too_large").do("served_whole", 10, RECOVERY_STREAK - 1))
    add("refusal_resets_count", origin, s, {"ceiling": 10}, "#1170")
    s.do("served_whole", 10)
    add("count_restarted", origin, s, {"ceiling": 20}, "#1170")

    origin = t + "reapplying_the_configured_cap_keeps_a_learned_ceiling"
    s = W(1000, 2000, 1, 100_000).do("served_by_splitting", 10).do("set_max", 100_000)
    add("reapplied_cap_keeps_lesson", origin, s, {"ceiling": 10}, "#1170")
    s.do("set_max", 5)
    add("lower_cap_binds", origin, s, {"ceiling": 5}, "#458 #1170")
    s.do("set_max", 100_000)
    add("lifted_cap_returns_to_lesson", origin, s, {"ceiling": 10}, "#1170")
    s.do("set_max", 40).do("served_whole", lambda w: w.max, RECOVERY_STREAK * 8)
    add("recovery_climbs_to_current_cap", origin, s, {"ceiling": 40}, "#1170")
    v = (W(1000, 2000, 1, 100_000).do("served_by_splitting", 10).do("set_max", 5)
         .do("served_whole", lambda w: w.max, RECOVERY_STREAK * 3))
    add("recovery_under_lower_cap_stops_at_cap", origin, v, {"ceiling": 5}, "#1170")
    v.do("set_max", 100_000)
    add("recovery_under_lower_cap_keeps_lesson", origin, v, {"ceiling": 10}, "#1170")
    u = W(1000, 2000, 1, 100_000).do("set_max", 800)
    add("unlearned_follows_cap_down", origin, u, {"ceiling": 800}, "#458")
    u.do("set_max", 100_000)
    add("unlearned_follows_cap_up", origin, u, {"ceiling": 100_000}, "#458")

    add("unlowered_ceiling_does_not_grow", t + "an_unlowered_ceiling_does_not_grow_past_its_construction",
        W(1000, 2000, 1, 5000).do("served_whole", 5000, RECOVERY_STREAK * 4), {"ceiling": 5000}, "#1170")

    origin = t + "a_recovered_ceiling_survives_the_cap_being_reapplied"
    s = W(1000, 2000, 1, 100_000).do("served_by_splitting", 10).do("served_whole", 10, RECOVERY_STREAK)
    add("partial_recovery", origin, s, {"ceiling": 20}, "#1170")
    s.do("set_max", 100_000)
    add("partial_recovery_survives_cap", origin, s, {"ceiling": 20}, "#1170")
    v = W(1000, 2000, 1, 40).do("served_by_splitting", 10).do("served_whole", lambda w: w.max, RECOVERY_STREAK * 2)
    add("full_recovery", origin, v, {"ceiling": 40}, "#1170")
    v.do("set_max", 100_000)
    add("full_recovery_spends_lesson", origin, v, {"ceiling": 100_000}, "#1170")

    origin = t + "windows_served_at_a_cap_below_the_lesson_are_not_recovery_evidence"
    s = (W(1000, 2000, 1, 100_000).do("served_by_splitting", 10).do("set_max", 5)
         .do("served_whole", 5, RECOVERY_STREAK - 1).do("set_max", 100_000))
    add("cap_below_lesson", origin, s, {"ceiling": 10}, "#1170")
    s.do("served_whole", 10)
    add("windows_at_lower_cap_not_counted", origin, s, {"ceiling": 10}, "#1170")

    add("tip_cut_window_keeps_halving", t + "a_tip_cut_window_keeps_the_halving_for_the_next_full_one",
        W(16_000, 2000, 1, 100_000).do("too_large").do("served", 3000).do("served", 8000),
        {"ceiling": 8000}, "#2700")

    edge = "src/chunker.rs::AdaptiveWindow (edge)"
    add("for_window_with_headers", edge + " for_window_with_headers(20000)", W(800, 2000, 1, 800), {"window": 800})
    add("for_window_with_documents", edge + " for_window_with_documents(150)", W(150, 2000, 1, 400), {"window": 150})
    add("set_max_clamps_window_live", edge, W(50_000, 2000, 1, 100_000).do("set_max", 800), {"window": 800}, "#458")
    add("lifted_cap_regrows_through_damping", edge,
        W(50_000, 2000, 1, 100_000).do("set_max", 800).do("set_max", 100_000).do("observed", 0),
        {"window": 3200}, "#458", "the window climbs 4x, never back to its old drift")
    add("evidence_ceiling_bounds_growth", edge,
        W(1000, 2000, 1, 100_000).do("served_whole", 1000).do("observed", 0).do("observed", 0),
        {"window": 4000}, "#672")
    add("cold_start_grows_freely", edge, W(1000, 2000, 1, 100_000).do("observed", 0).do("observed", 0),
        {"window": 16_000}, "#672")
    add("capped_at_lowers", edge + " capped_at", W(1000, 2000, 1, 100_000).do("capped_at", 300), {"ceiling": 300}, "#1853")
    add("capped_at_never_raises", edge + " capped_at", W(1000, 2000, 1, 500).do("capped_at", 9000), {"ceiling": 500}, "#1853")
    add("capped_at_none", edge + " capped_at", W(1000, 2000, 1, 500).do("capped_at", None), {"ceiling": 500}, "#1853")
    add("served_after_halving_splits", edge + " served", W(1000, 2000, 1, 100_000).do("too_large").do("served", 500),
        {"ceiling": 500}, "#2700")
    add("zero_min_and_target_lift_to_one", edge, W(0, 0, 0, 1), {"window": 1})
    add("observed_truncates_like_rust", edge, W(100_000, 2**63, 1, U64_MAX).do("observed", 1), {"window": 25_000},
        note="`(window * target / logs) as u64` keeps the low 64 bits: 100,000 * 2^63 wraps to 0")
    add("observed_at_u64_max", edge, W(U64_MAX, 1, 1, U64_MAX).do("observed", 0), {"window": U64_MAX})
    add("doubling_saturates", edge,
        W(10, 2000, 1, U64_MAX).do("served_by_splitting", 2**63 + 1)
        .do("served_whole", 2**63 + 1, RECOVERY_STREAK), {"ceiling": U64_MAX, "learned": None},
        note="2 * (2^63 + 1) saturates at u64::MAX, the configured ceiling, so the lesson is spent")
    add("probing_wait_caps_at_64", edge,
        W(1000, 2000, 1, 100_000).do("served_by_splitting", 8)
        .do("served_whole", lambda w: w.max, 4).do("served_by_splitting", 8)
        .do("served_whole", lambda w: w.max, 8).do("served_by_splitting", 8)
        .do("served_whole", lambda w: w.max, 16).do("served_by_splitting", 8)
        .do("served_whole", lambda w: w.max, 32).do("served_by_splitting", 8)
        .do("served_whole", lambda w: w.max, 64).do("served_by_splitting", 8),
        {"streak_needed": 64}, "#1787")
    cases.append(Case("new_panics_when_min_exceeds_max", edge + " new", "window 1 2000 5 0",
                      {"new": [1, 2000, 5, 0], "ops": []}, {"outcome": "panic"},
                      note="`u64::clamp` asserts min <= max"))
    cases.append(Case("new_panics_when_max_is_zero", edge + " new", "window 1 2000 0 0",
                      {"new": [1, 2000, 0, 0], "ops": []}, {"outcome": "panic"},
                      note="min lifts to 1, above max"))
    return cases


def protocol_cases():
    """The wire protocol's own errors. Both oracles answer these identically."""
    origin = "README.md#wire-protocol"
    rows = [
        ("unknown_command", "seal 1 2 3"),
        ("missing_argument", "ceiling depth 64 1000"),
        ("bad_number", "ceiling depth 64 1x00 -"),
        ("number_too_large", "ceiling depth 18446744073709551616 1000 -"),
        ("negative_number", "rollback -5 - - -"),
        ("trailing_argument", "ceiling depth 64 1000 - 7"),
        ("bad_ceiling_mode", "ceiling deep 64 1000 -"),
        ("bad_scan_mode", "scan pull 1 1 1 1 1"),
        ("group_missing_length", "scan push 1 1 5 1"),
        ("zero_count", "take 9 9 9 5 0 1"),
        ("unsorted", "take 9 9 9 5 1 1 4 1 1"),
        ("too_many_rows", "drain 9 9 9 1 10000000 1 2 1 1"),
        ("unknown_op", "window 1 2000 1 10 grow 4"),
        ("op_missing_argument", "window 1 2000 1 10 observed"),
        ("parse_errors_before_clamp", "window 1 2000 5 0 observed x"),
        ("tabs_and_spaces", "ceiling\tdepth  64\t\t1000   -"),
        ("carriage_return", "ceiling depth 64 1000 -\r"),
        ("leading_zeros", "ceiling depth 0064 0001000 -"),
        ("max_number", "ceiling depth 0 18446744073709551615 -"),
    ]
    return [Case(n, origin, r, {"line": r}) for n, r in rows]


# ---- Writing ------------------------------------------------------------------------------------


def build_reference():
    target = os.environ.get("CARGO_TARGET_DIR", "/tmp/seal-cut-rt-reference-target")
    subprocess.run(["cargo", "build", "--release", "--quiet", "--manifest-path",
                    os.path.join(ROOT, "reference", "Cargo.toml")],
                   check=True, env=dict(os.environ, CARGO_TARGET_DIR=target))
    return os.path.join(target, "release", "seal-cut-reference")


def run_reference(path, requests):
    text = "".join(r + "\n" for r in requests)
    out = subprocess.run([path], input=text.encode(), stdout=subprocess.PIPE, check=True).stdout
    lines = out.decode().split("\n")
    assert lines[-1] == "", "the reply does not end in a newline"
    lines = lines[:-1]
    assert len(lines) == len(requests), (len(lines), len(requests))
    return lines


def parse_reply(kind, reply):
    words = reply.split(" ")
    if words[0] == "ERR":
        return {"outcome": "error", "error": words[1]}
    if words[0] == "PANIC":
        return {"outcome": "panic", "panic": words[1]}
    assert words[0] == "OK", reply
    w = words[1:]

    def o(s):
        return None if s == "-" else int(s)

    if kind == "ceiling":
        return {"outcome": "ok", "ceiling": int(w[0])}
    if kind == "rollback":
        if w[0] == "noop":
            return {"outcome": "noop", "resume": int(w[1])}
        if w[0] == "rewind":
            return {"outcome": "rewind", "resume": int(w[1]), "last_indexed": int(w[2])}
        return {"outcome": "terminal", "fork": w[1], "ancestor": int(w[2]), "sealed_through": int(w[3])}
    if kind == "provisional":
        return {"outcome": "ok", "provisional": w[0] == "provisional"}
    if kind == "scan":
        return {"outcome": "ok", "cut": o(w[0]), "first": o(w[1]), "rows": int(w[2]), "stopped": int(w[3])}
    if kind == "take":
        if w[0] == "none":
            return {"outcome": "ok", "cut": None}
        return {"outcome": "ok", "cut": int(w[0]), "rows": int(w[1])}
    if kind == "drain":
        k = int(w[0])
        segments = [[int(w[1 + 2 * i]), int(w[2 + 2 * i])] for i in range(k)]
        return {"outcome": "ok", "segments": segments, "cuts": [s[0] for s in segments],
                "remaining": int(w[1 + 2 * k])}
    if kind == "window":
        return {"outcome": "ok", "window": int(w[0]), "ceiling": int(w[1]), "hard_max": int(w[2]),
                "served_whole": int(w[3]), "learned": o(w[4]), "whole_streak": int(w[5]),
                "streak_needed": int(w[6]), "probing": int(w[7]), "halved": int(w[8])}
    return {"outcome": "ok", "reply": w}


def check_pinned(case, expected):
    for key, want in case.pinned.items():
        if key == "min_segments":
            ok = len(expected["segments"]) >= want
        elif key == "min_rows":
            ok = expected["rows"] >= want
        else:
            ok = expected.get(key) == want
        if not ok:
            sys.exit("case %s: the Rust test pins %s = %r, the reference answered %r"
                     % (case.name, key, want, expected))


def check_model(case, reply):
    """The Python model must agree with the reference on every window case."""
    params = case.input["new"]
    try:
        model = Window(*params)
    except OverflowError:
        assert reply == "PANIC clamp", (case.name, reply)
        return
    for op in case.input["ops"]:
        model.apply(tuple(op))
    assert model.reply() == reply, (case.name, model.reply(), reply)


def kind_of(case):
    return case.request.split()[0] if case.request.split() else ""


def dumps(doc):
    """Pretty at the top, one case per line, so a file of large row groups stays readable."""
    head = {k: v for k, v in doc.items() if k != "cases"}
    text = json.dumps(head, indent=1)[:-2] + ',\n "cases": [\n'
    text += ",\n".join("  " + json.dumps(c, separators=(", ", ": ")) for c in doc["cases"])
    return text + "\n ]\n}\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--reference", help="a built seal-cut-reference")
    args = parser.parse_args()
    reference = args.reference or build_reference()

    groups = [
        ("reorg_rollback.json", "seal_ceiling and the reorg/finality rollback decision",
         ceiling_cases() + rollback_cases()),
        ("seal_cut.json", "CutScan, take_sealable, drain_all_sealable and the provisional floors",
         cut_cases() + provisional_cases()),
        ("adaptive_window.json", "AdaptiveWindow", window_cases()),
        ("protocol.json", "the wire protocol's errors and lexing", protocol_cases()),
    ]
    all_cases = [c for _, _, cases in groups for c in cases]
    names = [c.name for c in all_cases]
    assert len(names) == len(set(names)), "duplicate case names"
    replies = run_reference(reference, [c.request for c in all_cases])
    by_name = dict(zip(names, replies))

    out_dir = os.path.join(ROOT, "vectors")
    os.makedirs(out_dir, exist_ok=True)
    in_lines, out_lines = [], []
    for file_name, title, cases in groups:
        records = []
        in_lines.append("# ---- %s (%s)" % (file_name, title))
        for case in cases:
            reply = by_name[case.name]
            kind = kind_of(case)
            expected = parse_reply(kind, reply)
            check_pinned(case, expected)
            if kind == "window" and "new" in case.input:
                check_model(case, reply)
            record = {"name": case.name, "origin": case.origin}
            if case.issue:
                record["issue"] = case.issue
            if case.note:
                record["note"] = case.note
            record["input"] = case.input
            record["request"] = case.request
            record["expected"] = expected
            record["response"] = reply
            records.append(record)
            in_lines.append("# %s: %s" % (case.name, case.origin))
            in_lines.append(case.request)
            out_lines.append(reply)
        doc = {
            "schema": "seal-cut-rt/vectors/v1",
            "title": title,
            "source": {"repository": "nuthatch-org/nuthatch", "commit": NUTHATCH_COMMIT},
            "generated_by": "scripts/gen_vectors.py, replies from reference/ (Nuthatch's code, verbatim)",
            "cases": records,
        }
        with open(os.path.join(out_dir, file_name), "w") as f:
            f.write(dumps(doc))
    with open(os.path.join(out_dir, "oracle_cases.in"), "w") as f:
        f.write("# seal-cut-rt golden requests. Comment and blank lines get no reply, so line N of\n")
        f.write("# oracle_cases.out answers the Nth request. Regenerate with scripts/gen_vectors.py.\n")
        f.write("\n".join(in_lines) + "\n")
    with open(os.path.join(out_dir, "oracle_cases.out"), "w") as f:
        f.write("\n".join(out_lines) + "\n")
    print("%d cases, %d bytes of requests" % (len(all_cases), sum(len(c.request) + 1 for c in all_cases)))


if __name__ == "__main__":
    main()
