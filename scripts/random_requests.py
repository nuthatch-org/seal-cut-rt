#!/usr/bin/env python3
"""Prints random requests of the wire protocol (README.md, "Wire protocol"), one per line, for
scripts/differential.sh to feed to the oracle and to reference/ alike. The same seed gives the same
requests.

    python3 scripts/random_requests.py [--seed N] [--count N]
"""

import argparse
import random

U64_MAX = 2**64 - 1


def number(rng):
    """Mostly small numbers, with the edges that overflow and saturate."""
    pick = rng.random()
    if pick < 0.6:
        return rng.randrange(0, 200)
    if pick < 0.8:
        return rng.randrange(0, 100_000)
    if pick < 0.9:
        return rng.choice([0, 1, 2, 3, 4, 19_999, 20_000, 20_001, 10_800, 86_400, 64 * 1024 * 1024])
    return rng.choice([U64_MAX, U64_MAX - 1, U64_MAX // 2, U64_MAX // 4, 2**32])


def option(rng):
    return "-" if rng.random() < 0.3 else str(number(rng))


def groups(rng, sorted_blocks):
    out, block = [], rng.randrange(0, 50)
    for _ in range(rng.randrange(0, 12)):
        if sorted_blocks:
            block += rng.choice([0, 1, 1, 2, 5, 50, 1000])
        else:
            block = rng.randrange(0, 200)
        count = rng.choice([1, 1, 2, 3, 100, 5000, 19_999, 20_000]) if rng.random() < 0.95 else 0
        length = rng.choice([17, 55, 1000, 200_000, 64 * 1024 * 1024, 3 * 1024 * 1024])
        out += [str(block), str(count), str(length)]
    return " ".join(out)


def request(rng):
    kind = rng.choice(["ceiling", "rollback", "provisional", "scan", "take", "drain", "window", "window"])
    n = lambda: str(number(rng))
    if kind == "ceiling":
        return "ceiling %s %s %s %s" % (rng.choice(["depth", "tag"]), n(), n(), option(rng))
    if kind == "rollback":
        return "rollback %s %s %s %s" % (n(), option(rng), option(rng), option(rng))
    if kind == "provisional":
        return "provisional %s %s %s %s %s" % (n(), n(), n(), option(rng), option(rng))
    if kind == "scan":
        return "scan %s %s %s %s" % (rng.choice(["push", "at"]), n(), n(), groups(rng, rng.random() < 0.7))
    if kind in ("take", "drain"):
        return "%s %s %s %s %s" % (kind, n(), n(), n(), groups(rng, rng.random() < 0.9))
    lo = rng.randrange(1, 100)
    hi = rng.choice([lo, lo + rng.randrange(0, 100_000), U64_MAX]) if rng.random() < 0.95 else lo - 1
    ops = []
    for _ in range(rng.randrange(0, 30)):
        op = rng.choice(["observed", "served_whole", "served_by_splitting", "too_large", "served", "set_max", "capped_at"])
        if op == "too_large":
            ops.append(op)
        elif op == "capped_at":
            ops.append("capped_at %s" % option(rng))
        else:
            ops.append("%s %s" % (op, n()))
    return "window %s %s %s %s %s" % (n(), n(), lo, hi, " ".join(ops))


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--count", type=int, default=20_000)
    args = parser.parse_args()
    rng = random.Random(args.seed)
    for _ in range(args.count):
        print(request(rng).rstrip())


if __name__ == "__main__":
    main()
