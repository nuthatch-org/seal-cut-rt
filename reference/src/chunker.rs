//! Verbatim copy of `AdaptiveWindow` from nuthatch `src/chunker.rs` (commit 634cc121, lines 10-277).
//! Do not edit by hand: re-copy it when Nuthatch changes, then regenerate the vectors.

#![allow(dead_code)]

/// Target logs per `getLogs` response. Providers cap on result count, so this is a log (not decoded
/// event) budget - comfortably under the common 10k caps, with headroom for a growth step.
pub const TARGET_LOGS_PER_RESPONSE: u64 = 2_000;
/// Never go below one block (a single very dense block can still exceed the target - that's fine, we
/// can't split a block) or above this ceiling (keeps sparse-chain growth sane).
pub const MIN_WINDOW: u64 = 1;
pub const MAX_WINDOW: u64 = 100_000;

/// Window ceiling for a nest that fetches a header per block (RFC-0036). Four batches of
/// `MAX_TIMESTAMP_BATCH` (200), so one window is one fan-out wave rather than a hundred.
pub const HEADER_WINDOW_CAP: u64 = 800;
/// Window ceiling for a seal-direct backfill that resolves IPFS documents inline. A window's documents
/// and the rows they become are held until the window is merged, and a 20,000-block Gnosis window held
/// about 1.2 million typed rows, 7.1 GB RSS, before its first cut (2026-09-13). The QoS oracle posts two
/// documents a minute, so 400 blocks names about thirteen.
pub const DOCUMENT_WINDOW_CAP: u64 = 400;

/// A block-window controller that converges on `target` logs per response.
#[derive(Debug, Clone)]
pub struct AdaptiveWindow {
    window: u64,
    target: u64,
    min: u64,
    max: u64,
    /// The widest range the provider has served **whole** - not one the splitter had to cut up.
    ///
    /// Growth is otherwise evidence-free: `observed(0)` multiplies the window fourfold on an empty
    /// range, and an empty range says nothing about capacity. From a 1,000-block start that reaches
    /// 100,000 in four steps, and discovering the real cap from there costs a binary search down -
    /// refused at 100k, 50k, 25k and 12.5k before anything succeeds, each refusal carrying a backoff
    /// against a real provider. Measured: 24 refusals reaching 100,000 blocks, against 4 reaching
    /// 16,000 once growth is bounded.
    ///
    /// One 4x step past proven capacity is exploration. Four steps past it is guessing.
    served_whole: u64,
    /// The ceiling the controller was constructed with (or last given by [`set_max`](Self::set_max)).
    /// `max` may sit below it after [`served_by_splitting`](Self::served_by_splitting) lowered it;
    /// recovery climbs back towards this, never past it.
    hard_max: u64,
    /// The width a refusal taught, if any (#672), kept apart from `max` so a configured cap that
    /// dips below it and lifts again does not erase the lesson (#1170, review). `None` once recovery
    /// has climbed back to the configured ceiling, or when nothing was ever refused.
    learned: Option<u64>,
    /// Consecutive windows served whole *at the lowered ceiling* (#1170). The evidence that the
    /// ceiling is too low now, whatever it was when a refusal set it.
    whole_streak: u32,
    /// The streak the next doubling needs: [`RECOVERY_STREAK`], doubled each time a recovered
    /// ceiling is refused again (#1787), up to [`MAX_RECOVERY_STREAK`].
    streak_needed: u32,
    /// The ceiling was last moved by a doubling that has not yet held for a streak of its own.
    probing: bool,
    /// [`too_large`](Self::too_large) halved since the last window a tip loop was served (#2700).
    halved: bool,
}

/// How many consecutive windows must be served whole at a lowered ceiling before it doubles (#1170).
///
/// A refusal halves in one step; recovery doubles in four. The asymmetry is deliberate: a ceiling
/// set by a provider's genuine result cap should stay put, and four clean windows at it are what
/// distinguishes "the pressure has passed" from one lucky answer. Measured on the gns nest,
/// 2026-09-05: an hour of pool-wide 429s from a co-tenant walked the ceiling down to ~10 blocks, and
/// with no path back up the backfill ran a hundred times slower for the next three hours until an
/// operator restarted it. This is that path.
pub const RECOVERY_STREAK: u32 = 4;

/// The longest streak a ceiling waits for after its recoveries keep being refused (#1787). A provider
/// whose cap sits just under a doubling is then asked past it once every 64 windows, not every 5.
pub const MAX_RECOVERY_STREAK: u32 = RECOVERY_STREAK * 16;

impl AdaptiveWindow {
    /// Start from `initial` (typically the chain's default window), targeting `target` logs/response.
    pub fn new(initial: u64, target: u64, min: u64, max: u64) -> Self {
        Self {
            window: initial.clamp(min.max(1), max),
            target: target.max(1),
            min: min.max(1),
            max,
            served_whole: 0,
            hard_max: max,
            learned: None,
            whole_streak: 0,
            streak_needed: RECOVERY_STREAK,
            probing: false,
            halved: false,
        }
    }

    /// A sensible controller for a chain whose default window is `initial`.
    pub fn for_window(initial: u64) -> Self {
        Self::new(initial, TARGET_LOGS_PER_RESPONSE, MIN_WINDOW, MAX_WINDOW)
    }

    /// The controller for a nest that also fetches **one header per block** (RFC-0036 `[extract]
    /// blocks`), which changes what a window costs.
    ///
    /// The ordinary controller sizes on *logs per response*, so a range with no matching logs grows to
    /// [`MAX_WINDOW`]. For a blocks nest that is exactly backwards: headers cost one request per block
    /// regardless of logs, so the emptiest ranges grow the window widest and then demand the most
    /// header requests. Measured on OBIB case 3 (blocks 0-100,000, no contracts, so *every* window is
    /// zero-log): the window reached 20,480, which at 200 blocks per batch is 102 batches for one
    /// window, times the window fan-out - and the provider rate-limited into partial responses.
    ///
    /// Narrowing cannot fix it, and that is the point: `batch_is_narrowable` deliberately refuses to
    /// split under a rate limit, because splitting doubles the request count in the wrong direction.
    /// The answer is *fewer* requests, not smaller ones, so the ceiling is lowered rather than the
    /// batch. `HEADER_WINDOW_CAP` keeps one window to a handful of header batches.
    pub fn for_window_with_headers(initial: u64) -> Self {
        Self::new(
            initial.min(HEADER_WINDOW_CAP),
            TARGET_LOGS_PER_RESPONSE,
            MIN_WINDOW,
            HEADER_WINDOW_CAP,
        )
    }

    /// The controller for a seal-direct backfill that resolves documents inline; see [`DOCUMENT_WINDOW_CAP`].
    pub fn for_window_with_documents(initial: u64) -> Self {
        Self::new(
            initial.min(DOCUMENT_WINDOW_CAP),
            TARGET_LOGS_PER_RESPONSE,
            MIN_WINDOW,
            DOCUMENT_WINDOW_CAP,
        )
    }

    /// The block span to request next.
    pub fn window(&self) -> u64 {
        self.window
    }

    /// Feed back how many logs the last response held; adjust toward the target. Change is damped to
    /// at most 4× per step so a single sparse (0-log) or spiky window doesn't swing the window wildly.
    /// A range the provider served **whole** at this width. Raises the evidence ceiling that bounds
    /// growth (#672), and - when the ceiling itself was lowered by a refusal - counts towards lifting
    /// it again (#1170): [`RECOVERY_STREAK`] windows served whole **at exactly** the ceiling double
    /// it, up to the ceiling the controller was built with.
    ///
    /// Exactly, not at least. A window served whole *below* the ceiling says nothing about the
    /// ceiling. A window *wider* than the ceiling can only have been issued before the refusal that
    /// lowered it - the pipelined backfill keeps several windows in flight, and the ones already out
    /// when a refusal lands still come back - so it is evidence about the provider before the
    /// pressure, not after it, and four of those arriving together must not double the ceiling the
    /// refusal has only just set.
    pub fn served_whole(&mut self, width: u64) {
        self.served_whole = self.served_whole.max(width);
        if self.max < self.hard_max && width == self.max {
            self.whole_streak += 1;
            if self.whole_streak >= self.streak_needed {
                // A doubled ceiling that held for a full streak has proved itself; the wait resets.
                if self.probing {
                    self.streak_needed = RECOVERY_STREAK;
                }
                self.probing = true;
                self.max = self.max.saturating_mul(2).min(self.hard_max);
                // The lesson moves only when recovery has climbed *past* it. Under a cap that sits
                // below the remembered width, reaching the cap says nothing about the refusal
                // (#1170, review): the width the provider refused is still the width it refused.
                if self.learned.is_none_or(|l| self.max > l) {
                    self.learned = (self.max < self.hard_max).then_some(self.max);
                }
                self.whole_streak = 0;
            }
        }
    }

    /// The current ceiling: the constructed one, or a lower one a refusal taught (#672) that
    /// [`served_whole`](Self::served_whole) has not yet lifted back (#1170).
    pub fn ceiling(&self) -> u64 {
        self.max
    }

    pub fn observed(&mut self, logs: u64) {
        let next = if logs == 0 {
            // Nothing came back - grow to cover more ground, but only 4× at a time.
            self.window.saturating_mul(4)
        } else {
            // Proportional to hit the target, clamped to a 4× move either direction.
            let scaled = (self.window as u128 * self.target as u128 / logs as u128) as u64;
            scaled.clamp((self.window / 4).max(1), self.window.saturating_mul(4))
        };
        // Never more than one 4x step past a width actually served whole (#672). Before any
        // evidence exists `served_whole` is 0, which leaves the cold start free to grow as before,
        // bounded only by `max`.
        let evidence_ceiling = if self.served_whole == 0 {
            self.max
        } else {
            self.served_whole.saturating_mul(4).min(self.max)
        };
        self.window = next.clamp(self.min, evidence_ceiling.max(self.min));
    }

    /// A fetch only succeeded because something below split it (#672).
    ///
    /// This is the signal the controller was missing, and the absence of it is the whole bug.
    /// `fetch_logs_splitting` recovers from a refused range by halving until the pieces are served,
    /// then hands back the merged result - so the caller sees `Ok` and, on an empty range, calls
    /// [`observed`](Self::observed) with zero and **grows the window fourfold**. The controller is
    /// being told the width was fine by the very code that had to cut it into eight pieces to make it
    /// work.
    ///
    /// Traced on a 200,000-block prefix behind a 10,000-block cap: the window climbed
    /// `1000 → 4000 → 16000 → 64000 → 100000`, pinned itself at the ceiling, and every window
    /// thereafter paid for four levels of recursive splitting and the backoff between them. Fifty-three
    /// requests in four minutes, almost all of them refusals being patiently halved.
    ///
    /// `narrowest_served` is the widest range that actually came back, which is the only width there
    /// is evidence for. Taking it as the ceiling can undershoot a provider's real cap; that is the
    /// intended direction, because too low is slow and too high does not terminate.
    pub fn served_by_splitting(&mut self, narrowest_served: u64) {
        let w = narrowest_served.max(self.min);
        self.max = self.max.min(w);
        self.window = self.window.min(self.max);
        self.learned = Some(self.learned.map_or(w, |l| l.min(w)));
        // A refusal is fresh evidence the ceiling is real; the recovery count starts again (#1170).
        self.whole_streak = 0;
        // Refused at a width recovery climbed to: the next attempt waits twice as long (#1787).
        if self.probing {
            self.streak_needed = (self.streak_needed * 2).min(MAX_RECOVERY_STREAK);
            self.probing = false;
        }
    }

    /// The provider rejected the range as too large - halve hard and (the caller) retry the range.
    pub fn too_large(&mut self) {
        self.window = (self.window / 2).max(self.min);
        self.whole_streak = 0;
        self.halved = true;
    }

    /// A tip loop's window of `width` came back (#2700). Its halving is [`too_large`](Self::too_large),
    /// not a splitter, so a window served after one is a split's evidence. A window the tip cut short
    /// says nothing about the cap, and leaves the lesson for the next full window.
    pub fn served(&mut self, width: u64) {
        if !self.halved {
            self.served_whole(width);
        } else if width == self.window {
            self.halved = false;
            self.served_by_splitting(width);
        }
    }

    /// Re-bound the ceiling for one iteration (RFC-0036, #458). A caller whose ceiling changes
    /// under it - the runtime tip loop's cursor gains and loses a header-costed nest as mounts
    /// arrive and retire - must bound the controller itself, not just the span it lets it issue:
    /// capping only the use still feeds `observed` results from the capped span into a `window`
    /// that is free to keep climbing, so it drifts to `max` unseen and hands back the whole drift
    /// in one step the moment the ceiling is lifted. Calling this every iteration keeps `window`
    /// clamped down live, so growth back up after a ceiling is lifted goes through `observed`'s own
    /// 4x-per-step damping instead of jumping straight to wherever it had silently drifted.
    pub fn set_max(&mut self, max: u64) {
        // The configured ceiling moves; the width a refusal taught (#672) is remembered on its own
        // and re-applied beneath whatever the cap now is, so a caller re-applying its cap every
        // iteration - as the runtime loop does - cannot undo the lesson, and neither can a cap that
        // dips below the lesson and lifts again (#1170, review). A controller that has learnt
        // nothing follows the configured ceiling exactly as before.
        self.hard_max = max.max(self.min);
        self.max = self.learned.map_or(self.hard_max, |l| l.min(self.hard_max));
        self.window = self.window.min(self.max);
    }

    /// Lower the ceiling to an operator's explicit `--window` (#1853), never raise it.
    pub fn capped_at(mut self, ceiling: Option<u64>) -> Self {
        if let Some(c) = ceiling {
            self.set_max(c.min(self.hard_max));
        }
        self
    }
}

// ---- Added for the reference oracle (not in Nuthatch) -------------------------------------------

/// Every field, for the oracle's report. A child module may read the private fields.
pub mod probe {
    pub struct State {
        pub window: u64,
        pub ceiling: u64,
        pub hard_max: u64,
        pub served_whole: u64,
        pub learned: Option<u64>,
        pub whole_streak: u32,
        pub streak_needed: u32,
        pub probing: bool,
        pub halved: bool,
    }

    pub fn state(w: &super::AdaptiveWindow) -> State {
        State {
            window: w.window,
            ceiling: w.max,
            hard_max: w.hard_max,
            served_whole: w.served_whole,
            learned: w.learned,
            whole_streak: w.whole_streak,
            streak_needed: w.streak_needed,
            probing: w.probing,
            halved: w.halved,
        }
    }
}
