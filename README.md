# seal-cut-rt

Nuthatch's Seal-Cut, AdaptiveWindow and reorg/finality rollback decision, written in [Rattle](https://github.com/anthropics/rattle) and formally verified.

- src/lib.rt: the kernels, with contracts (each computes its model in specs/, never panics, terminates), and `serve`, the stdin/stdout oracle
- src/main.rt: the `seal_cut_oracle` binary, which only calls `seal_cut::serve`
- specs/: AnTT models of the kernels; lemmas/: theorems about them
- proofs/: the proofs of src/lib.rt's goals. `Lib.antt` sets the default tactic and `Invariants.antt` gives the loops' invariants and measures
- vectors/: golden cases produced by Nuthatch's own Rust code (reference/, via scripts/gen_vectors.py)
- reference/: that Rust code, copied verbatim behind the same wire protocol (a Cargo crate)
- scripts/check_specs.py: checks every lemma with the antt checker and runs the models on the golden vectors by refl
- scripts/differential.sh: compares the proved oracle with reference/, on the golden vectors and on random requests

## Build and prove

You need Bazel 9.3.1 (`.bazelversion`) and a Rattle checkout with a built compiler (`build/rattle`, from its `./bootstrap.sh`).
MODULE.bazel looks for it at `../rattle/rattle`. If your checkout is somewhere else, pass `--override_module` to every bazel command:

```sh
RATTLE=/path/to/rattle/rattle      # holds build/rattle
bazel build //... --override_module=rattle=$RATTLE
bazel test //... --override_module=rattle=$RATTLE
```

`bazel build //...` is the proved build. For `//:seal_cut` it runs the contracts, typing and theorem actions. The theorem action discharges every goal of src/lib.rt with proofs/. It also runs these actions for the Rattle libraries below it. For `//:seal_cut_oracle` it also writes the verdict. A goal that isn't proved fails the build. proofs/ has no axioms and no admitted goals.

## Run

```sh
bazel run //:seal_cut_oracle --override_module=rattle=$RATTLE < vectors/oracle_cases.in
bazel test //:golden_vectors --override_module=rattle=$RATTLE      # the golden vectors
BAZEL_FLAGS=--override_module=rattle=$RATTLE scripts/differential.sh [SEED] [COUNT]
python3 scripts/check_specs.py                                     # the specs alone, with the antt checker
```

`//:golden_vectors` feeds vectors/oracle_cases.in to the oracle and compares its replies with vectors/oracle_cases.out, which reference/ printed. scripts/differential.sh builds reference/ with cargo and checks it against the same golden replies. Then it checks that the oracle and reference/ answer COUNT random requests (default 20000) from scripts/random_requests.py with the same bytes.

## Wire protocol

There is one request per line on standard input, and one reply per line on standard output, in order. Blank lines and lines whose first token starts with `#` get no reply. Tokens are split on spaces and tabs, and one trailing `\r` is dropped. Numbers are decimal `u64`s, and `-` stands for none where an option is allowed. A group is three numbers, `BLOCK COUNT LEN`: `COUNT` rows at `BLOCK`, each with `LEN` bytes of JSON.

| Request | Reply after `OK` |
|---|---|
| `ceiling depth\|tag DEPTH TIP TAG\|-` | the seal ceiling |
| `rollback ANCESTOR START\|- LAST\|- SEALED\|-` | `noop RESUME`, `rewind RESUME LAST_INDEXED` or `terminal deepest\|reorg ANCESTOR SEALED_THROUGH` |
| `provisional ROWS BYTES FLOOR OLDEST\|- CUT_TIME\|-` | `provisional` or `final` |
| `scan push\|at FRONTIER SPAN GROUP...` | `CUT\|- FIRST\|- ROWS STOPPED` |
| `take HOLD_FROM RANGE_TO SPAN GROUP...` (blocks sorted) | `CUT ROWS`, or `none` |
| `drain HOLD_FROM RANGE_TO SPAN GROUP...` (blocks sorted) | `K` then `CUT ROWS` K times, then the rows left |
| `window INITIAL TARGET MIN MAX OP...` | `WINDOW MAX HARD_MAX SERVED_WHOLE LEARNED\|- WHOLE_STREAK STREAK_NEEDED PROBING HALVED` |

The window operations are `observed N`, `served_whole N`, `served_by_splitting N`, `too_large`, `served N`, `set_max N` and `capped_at N|-`.

Other replies are `ERR` followed by one of `unknown-command`, `missing-argument`, `bad-number`, `trailing-argument`, `bad-mode`, `zero-count`, `too-many-rows`, `unsorted`, `unknown-op` or `line-too-long`. A request on which Nuthatch's Rust code would panic gets `PANIC overflow` or `PANIC clamp`. The verified kernel returns that outcome as a value. `drain` would answer `PANIC nontermination` if a take didn't advance, but `take_sealable`'s `advances` contract rules that out.

## CI

.github/workflows/ci.yml builds and runs reference/ against the golden vectors. It also checks the scripts' syntax. The runners have no Rattle compiler, so the proved bazel build and `//:golden_vectors` run locally, as above.

License: MIT OR Apache-2.0
