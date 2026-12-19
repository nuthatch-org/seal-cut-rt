# seal-cut-rt

Nuthatch's Seal-Cut, AdaptiveWindow and reorg/finality rollback decision, written in [Rattle](https://github.com/anthropics/rattle) and formally verified.

- src/lib.rt: the kernels, with contracts (no panics, termination)
- specs/: AnTT models of the kernels; lemmas/: theorems about them
- vectors/: golden cases produced by Nuthatch's own Rust code (reference/, via scripts/gen_vectors.py)
- scripts/check_specs.py: checks every lemma with the antt checker and runs the models on the golden vectors by refl

## Status

The specs and lemmas check today with the Stage 0 antt checker: python3 scripts/check_specs.py.
The full proved build (bazel build //...) needs a built Rattle compiler at ../rattle/rattle; it has not run yet.

License: MIT OR Apache-2.0
