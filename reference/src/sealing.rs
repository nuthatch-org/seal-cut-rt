//! `take_sealable` and `drain_all_sealable` from nuthatch `src/indexer.rs` (commit 634cc121, lines
//! 4325-4386). A buffered row there is `(block, log_index, json)` and only `json.len()` is read, so
//! here the third field is that length: `r.2.len()` reads `r.2`, and a taken row is its length.
//! Everything else is verbatim.

use crate::cut::CutScan;

pub type SealRow = (u64, u64, usize);

pub fn take_sealable(
    buf: &mut Vec<SealRow>,
    hold_from: u64,
    range_to: u64,
    seal_span: u64,
) -> Option<(Vec<usize>, u64)> {
    let eligible = buf.partition_point(|r| r.0 < hold_from);
    if eligible == 0 {
        return None;
    }
    let frontier = hold_from.saturating_sub(1).min(range_to);
    let mut scan = CutScan::new(frontier, seal_span);
    for r in &buf[..eligible] {
        if !scan.push_at(r.2, r.0) {
            break;
        }
    }
    let cut_block = scan.cut()?;
    let n = buf.partition_point(|r| r.0 <= cut_block);
    let rows = buf.drain(..n).map(|(_, _, j)| j).collect();
    Some((rows, cut_block))
}

pub fn drain_all_sealable(
    buf: &mut Vec<SealRow>,
    hold_from: u64,
    range_to: u64,
    seal_span: u64,
    mut f: impl FnMut(Vec<usize>, u64) -> Result<(), String>,
) -> Result<(), String> {
    while let Some((rows, seal_to)) = take_sealable(buf, hold_from, range_to, seal_span) {
        f(rows, seal_to)?;
    }
    Ok(())
}
