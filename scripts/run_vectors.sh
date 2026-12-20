#!/usr/bin/env bash
# SPDX-License-Identifier: MIT OR Apache-2.0
# Feeds the golden requests to an oracle and checks its replies, line for line, against the golden
# replies. Used by //:golden_vectors and by scripts/differential.sh.
#
#   scripts/run_vectors.sh ORACLE REQUESTS EXPECTED
set -euo pipefail

oracle="$1"
requests="$2"
expected="$3"

actual="$("$oracle" < "$requests")"
if ! diff -u "$expected" <(printf '%s\n' "$actual"); then
    echo "run_vectors: $oracle disagrees with $expected (diff above)" >&2
    exit 1
fi
echo "run_vectors: $(wc -l < "$expected") replies from $oracle match $expected"
