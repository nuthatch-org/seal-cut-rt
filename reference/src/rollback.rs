//! The decision `rollback_reorg` makes, from nuthatch `core/src/cursor.rs` (commit 634cc121, lines
//! 219-262 and 330-333), with the store's three meta reads passed in. The expressions are the
//! original's; what it then does to the store and the views is left out.
//!
//! `start_block`, `last_block` and `sealed_through` are the parsed `START_BLOCK_KEY`,
//! `LAST_BLOCK_KEY` and `SEALED_THROUGH_KEY` meta values (`None` when missing or unparseable, as
//! `.and_then(|s| s.parse::<u64>().ok())` gives).

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Rollback {
    /// The nest hasn't reached past the fork: nothing to undo; continue from `resume`.
    Noop { resume: u64 },
    /// Blocks `resume..=last_indexed` are rolled back, `LAST_BLOCK_KEY` becomes `resume - 1`.
    Rewind { resume: u64, last_indexed: u64 },
    /// A fork below the sealed watermark: a `TerminalFault`, and nothing is touched.
    Terminal { deepest: bool, ancestor: u64, sealed_through: u64 },
}

pub fn rollback_decision(
    ancestor: u64,
    start_block: Option<u64>,
    last_block: Option<u64>,
    sealed_through: Option<u64>,
) -> Rollback {
    let deepest = ancestor == 0;
    let ancestor = ancestor.max(start_block.unwrap_or(0).saturating_sub(1));
    let last_indexed = last_block.unwrap_or(ancestor);
    if last_indexed <= ancestor {
        return Rollback::Noop { resume: ancestor + 1 };
    }
    let sealed_through = sealed_through.unwrap_or(0);
    if ancestor < sealed_through {
        return Rollback::Terminal { deepest, ancestor, sealed_through };
    }
    // `nest.metrics.record_reorg(last_indexed - ancestor)` is defined: `ancestor < last_indexed`.
    Rollback::Rewind { resume: ancestor + 1, last_indexed }
}
