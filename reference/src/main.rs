//! The reference side of the differential oracle: Nuthatch's own Rust logic, copied verbatim into
//! this crate's other modules, behind the same stdin/stdout line protocol as `seal_cut_oracle`
//! (README.md, "Wire protocol"). `vectors/oracle_cases.out` is this program's output for
//! `vectors/oracle_cases.in`, and the Rattle oracle must print the same bytes.
//!
//! A request that would make the Rust code panic (an overflow under the debug and test profiles, or
//! `u64::clamp` with `min > max`) answers `PANIC <kind>`, where the verified kernel returns that
//! outcome as a value.

mod chunker;
mod cut;
mod finality;
mod rollback;
mod sealing;

use std::io::{self, BufRead, Write};

use chunker::AdaptiveWindow;
use cut::CutScan;
use finality::{seal_ceiling, Finality};
use rollback::{rollback_decision, Rollback};
use sealing::{drain_all_sealable, take_sealable, SealRow};

/// The longest request line, in bytes, before `\n`.
const MAX_LINE: usize = 4 * 1024 * 1024;
/// The most rows that one request's groups may stand for.
const MAX_ROWS: u64 = 10_000_000;

enum Reply {
    Ok(String),
    Err(&'static str),
}

fn main() {
    std::panic::set_hook(Box::new(|_| {}));
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut input = stdin.lock();
    let mut output = stdout.lock();
    let mut line = Vec::new();
    loop {
        line.clear();
        match input.read_until(b'\n', &mut line) {
            Ok(0) => break,
            Ok(_) => {}
            Err(_) => std::process::exit(2),
        }
        if line.last() == Some(&b'\n') {
            line.pop();
        }
        if let Some(reply) = answer(&line) {
            if output.write_all(reply.as_bytes()).is_err() || output.flush().is_err() {
                std::process::exit(2);
            }
        }
    }
}

/// The reply to one line, with its `\n`, or `None` for a blank line or a comment.
fn answer(raw: &[u8]) -> Option<String> {
    if raw.len() > MAX_LINE {
        return Some("ERR line-too-long\n".to_string());
    }
    let mut line = raw;
    if line.last() == Some(&b'\r') {
        line = &line[..line.len() - 1];
    }
    let tokens: Vec<&[u8]> = line
        .split(|b| *b == b' ' || *b == b'\t')
        .filter(|t| !t.is_empty())
        .collect();
    if tokens.is_empty() || tokens[0].first() == Some(&b'#') {
        return None;
    }
    let owned: Vec<Vec<u8>> = tokens.iter().map(|t| t.to_vec()).collect();
    let reply = std::panic::catch_unwind(move || {
        let tokens: Vec<&[u8]> = owned.iter().map(|t| t.as_slice()).collect();
        dispatch(&tokens)
    });
    Some(match reply {
        Ok(Reply::Ok(text)) => format!("OK {text}\n"),
        Ok(Reply::Err(why)) => format!("ERR {why}\n"),
        Err(payload) => {
            let message = payload
                .downcast_ref::<String>()
                .cloned()
                .or_else(|| payload.downcast_ref::<&str>().map(|s| s.to_string()))
                .unwrap_or_default();
            if message.contains("overflow") {
                "PANIC overflow\n".to_string()
            } else if message.contains("min <= max") || message.contains("min > max") {
                "PANIC clamp\n".to_string()
            } else {
                "PANIC other\n".to_string()
            }
        }
    })
}

struct Args<'a> {
    tokens: &'a [&'a [u8]],
    next: usize,
}

impl<'a> Args<'a> {
    fn word(&mut self) -> Result<&'a [u8], &'static str> {
        let t = self.tokens.get(self.next).ok_or("missing-argument")?;
        self.next += 1;
        Ok(t)
    }

    fn number(&mut self) -> Result<u64, &'static str> {
        number(self.word()?).ok_or("bad-number")
    }

    fn option(&mut self) -> Result<Option<u64>, &'static str> {
        let t = self.word()?;
        if t == b"-" {
            Ok(None)
        } else {
            number(t).map(Some).ok_or("bad-number")
        }
    }

    fn done(&self) -> Result<(), &'static str> {
        if self.next < self.tokens.len() {
            Err("trailing-argument")
        } else {
            Ok(())
        }
    }

    fn more(&self) -> bool {
        self.next < self.tokens.len()
    }
}

/// Decimal digits only, at most `u64::MAX`.
fn number(token: &[u8]) -> Option<u64> {
    if token.is_empty() {
        return None;
    }
    let mut value: u64 = 0;
    for &b in token {
        if !b.is_ascii_digit() {
            return None;
        }
        value = value.checked_mul(10)?.checked_add(u64::from(b - b'0'))?;
    }
    Some(value)
}

fn opt(v: Option<u64>) -> String {
    v.map_or_else(|| "-".to_string(), |n| n.to_string())
}

fn bit(b: bool) -> u8 {
    u8::from(b)
}

fn dispatch(tokens: &[&[u8]]) -> Reply {
    let mut args = Args { tokens, next: 1 };
    let result = match tokens[0] {
        b"ceiling" => ceiling(&mut args),
        b"rollback" => rollback(&mut args),
        b"provisional" => provisional(&mut args),
        b"scan" => scan(&mut args),
        b"take" => take(&mut args),
        b"drain" => drain(&mut args),
        b"window" => window(&mut args),
        _ => Err("unknown-command"),
    };
    match result {
        Ok(text) => Reply::Ok(text),
        Err(why) => Reply::Err(why),
    }
}

fn ceiling(args: &mut Args) -> Result<String, &'static str> {
    let mode = args.word()?;
    let depth = args.number()?;
    let tip = args.number()?;
    let tag = args.option()?;
    args.done()?;
    let finality = match mode {
        b"depth" => Finality::Depth(depth),
        b"tag" => Finality::FinalizedTag {
            fallback_depth: depth,
        },
        _ => return Err("bad-mode"),
    };
    Ok(seal_ceiling(finality, tip, tag).to_string())
}

fn rollback(args: &mut Args) -> Result<String, &'static str> {
    let ancestor = args.number()?;
    let start = args.option()?;
    let last = args.option()?;
    let sealed = args.option()?;
    args.done()?;
    Ok(match rollback_decision(ancestor, start, last, sealed) {
        Rollback::Noop { resume } => format!("noop {resume}"),
        Rollback::Rewind {
            resume,
            last_indexed,
        } => format!("rewind {resume} {last_indexed}"),
        Rollback::Terminal {
            deepest,
            ancestor,
            sealed_through,
        } => format!(
            "terminal {} {ancestor} {sealed_through}",
            if deepest { "deepest" } else { "reorg" }
        ),
    })
}

fn provisional(args: &mut Args) -> Result<String, &'static str> {
    let rows = args.number()?;
    let bytes = args.number()?;
    let floor = args.number()?;
    let oldest = args.option()?;
    let cut_time = args.option()?;
    args.done()?;
    let held = cut::provisional_from(rows as usize, bytes as usize, floor as usize, oldest, cut_time);
    Ok(if held { "provisional" } else { "final" }.to_string())
}

/// `(block, count, json_len)` groups, each standing for `count` rows.
fn groups(args: &mut Args, sorted: bool) -> Result<Vec<(u64, u64, u64)>, &'static str> {
    let mut out = Vec::new();
    let mut total: u64 = 0;
    let mut last: Option<u64> = None;
    while args.more() {
        let block = args.number()?;
        let count = args.number()?;
        let len = args.number()?;
        if count == 0 {
            return Err("zero-count");
        }
        total = total.saturating_add(count);
        if total > MAX_ROWS {
            return Err("too-many-rows");
        }
        if sorted && last.is_some_and(|l| block < l) {
            return Err("unsorted");
        }
        last = Some(block);
        out.push((block, count, len));
    }
    Ok(out)
}

fn scan(args: &mut Args) -> Result<String, &'static str> {
    let mode = args.word()?;
    let frontier = args.number()?;
    let span = args.number()?;
    let at = match mode {
        b"push" => false,
        b"at" => true,
        _ => return Err("bad-mode"),
    };
    let groups = groups(args, false)?;
    let mut scan = CutScan::new(frontier, span);
    let mut stopped = false;
    'rows: for &(block, count, len) in &groups {
        for _ in 0..count {
            let more = if at {
                scan.push_at(len as usize, block)
            } else {
                scan.push(len as usize, || block)
            };
            if !more {
                stopped = true;
                break 'rows;
            }
        }
    }
    Ok(format!(
        "{} {} {} {}",
        opt(scan.cut()),
        opt(scan.first()),
        scan.rows(),
        bit(stopped)
    ))
}

fn buffer(groups: &[(u64, u64, u64)]) -> Vec<SealRow> {
    let mut buf = Vec::new();
    for &(block, count, len) in groups {
        for i in 0..count {
            buf.push((block, i, len as usize));
        }
    }
    buf
}

fn take(args: &mut Args) -> Result<String, &'static str> {
    let hold_from = args.number()?;
    let range_to = args.number()?;
    let span = args.number()?;
    let groups = groups(args, true)?;
    let mut buf = buffer(&groups);
    Ok(match take_sealable(&mut buf, hold_from, range_to, span) {
        None => "none".to_string(),
        Some((rows, cut)) => format!("{cut} {}", rows.len()),
    })
}

fn drain(args: &mut Args) -> Result<String, &'static str> {
    let hold_from = args.number()?;
    let range_to = args.number()?;
    let span = args.number()?;
    let groups = groups(args, true)?;
    let mut buf = buffer(&groups);
    let mut segments: Vec<(u64, usize)> = Vec::new();
    drain_all_sealable(&mut buf, hold_from, range_to, span, |rows, cut| {
        segments.push((cut, rows.len()));
        Ok(())
    })
    .expect("the oracle's sink never fails");
    let mut text = segments.len().to_string();
    for (cut, rows) in &segments {
        text.push_str(&format!(" {cut} {rows}"));
    }
    text.push_str(&format!(" {}", buf.len()));
    Ok(text)
}

fn window(args: &mut Args) -> Result<String, &'static str> {
    let initial = args.number()?;
    let target = args.number()?;
    let min = args.number()?;
    let max = args.number()?;
    // Parse every operation before running any, so a malformed line never half-runs.
    enum Op {
        Observed(u64),
        ServedWhole(u64),
        ServedBySplitting(u64),
        TooLarge,
        Served(u64),
        SetMax(u64),
        CappedAt(Option<u64>),
    }
    let mut ops = Vec::new();
    while args.more() {
        let op = match args.word()? {
            b"observed" => Op::Observed(args.number()?),
            b"served_whole" => Op::ServedWhole(args.number()?),
            b"served_by_splitting" => Op::ServedBySplitting(args.number()?),
            b"too_large" => Op::TooLarge,
            b"served" => Op::Served(args.number()?),
            b"set_max" => Op::SetMax(args.number()?),
            b"capped_at" => Op::CappedAt(args.option()?),
            _ => return Err("unknown-op"),
        };
        ops.push(op);
    }
    let mut w = AdaptiveWindow::new(initial, target, min, max);
    for op in ops {
        match op {
            Op::Observed(n) => w.observed(n),
            Op::ServedWhole(n) => w.served_whole(n),
            Op::ServedBySplitting(n) => w.served_by_splitting(n),
            Op::TooLarge => w.too_large(),
            Op::Served(n) => w.served(n),
            Op::SetMax(n) => w.set_max(n),
            Op::CappedAt(c) => w = w.capped_at(c),
        }
    }
    let s = chunker::probe::state(&w);
    Ok(format!(
        "{} {} {} {} {} {} {} {} {}",
        s.window,
        s.ceiling,
        s.hard_max,
        s.served_whole,
        opt(s.learned),
        s.whole_streak,
        s.streak_needed,
        bit(s.probing),
        bit(s.halved)
    ))
}
