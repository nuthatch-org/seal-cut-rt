#!/usr/bin/env bash
# SPDX-License-Identifier: MIT OR Apache-2.0
# The differential check: builds the proved oracle with bazel and reference/ (Nuthatch's own Rust
# code) with cargo, then checks that
#   1. each answers the golden requests with the golden replies, and
#   2. both give the same replies to COUNT random requests (scripts/random_requests.py, SEED).
#
#   scripts/differential.sh [SEED] [COUNT]
#
# Extra bazel options, such as --override_module=rattle=/path/to/rattle/rattle, go in BAZEL_FLAGS.
set -euo pipefail

seed="${1:-1}"
count="${2:-20000}"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo"

work="$(mktemp -d "${TMPDIR:-/tmp}/seal-cut-differential.XXXXXX")"
trap 'rm -rf "$work"' EXIT

# shellcheck disable=SC2086
bazel build ${BAZEL_FLAGS:-} //:seal_cut_oracle
# shellcheck disable=SC2086
oracle="$(bazel cquery ${BAZEL_FLAGS:-} --output=files //:seal_cut_oracle 2>/dev/null)"
oracle="$repo/$oracle"

cargo build --quiet --release --manifest-path reference/Cargo.toml --target-dir "$work/target"
reference="$work/target/release/seal-cut-reference"

scripts/run_vectors.sh "$oracle" vectors/oracle_cases.in vectors/oracle_cases.out
scripts/run_vectors.sh "$reference" vectors/oracle_cases.in vectors/oracle_cases.out

python3 scripts/random_requests.py --seed "$seed" --count "$count" > "$work/requests"
"$reference" < "$work/requests" > "$work/reference.out"
"$oracle" < "$work/requests" > "$work/oracle.out"
if ! cmp -s "$work/reference.out" "$work/oracle.out"; then
    diff <(paste "$work/requests" "$work/reference.out") <(paste "$work/requests" "$work/oracle.out") | head -20 >&2
    echo "differential: the oracle and reference/ disagree on seed $seed (first lines above)" >&2
    exit 1
fi
echo "differential: oracle and reference/ agree on all $(wc -l < "$work/requests") random requests (seed $seed)"
