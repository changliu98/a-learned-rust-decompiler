# A learned Rust decompiler (RuleCrafter rulebase 4)

Decompiles one function of a stripped x86-64 ELF to Rust. LLM agents learned its rules (Datalog and Python). This
is a snapshot of those rules at rulebase 4's last revision (sequence 17139, `rules:5941928f80d2aae7129075c8`), plus
the framework that runs them.

## Usage

```
python decompile.py BINARY --entry 0x33c880 --end 0x33c898 [--out f.rs]
```

* The entry and end are virtual addresses; the end is exclusive.
* Rust is printed on stdout. A JSON summary on stderr gives the instruction coverage.

## Dependencies (not included)

* the FlowLog Datalog interpreter (`RLCRAFTER_FLOWLOG_INTERP_BIN`)
* Python 3.14 with capstone and PyYAML
* Docker or bubblewrap, to sandbox the learned readers
* `cc`
* Cargo, to build `tools/rustmetrics` once: `cargo build --release --locked`

## Training

* **Data:** 112 functions from uutils `dd` and `split`, each built at O0–O3 (448 binaries in all), compiled with
  rustc 1.99 and stripped.
* **Models:** gpt-6.1-sol, gpt-6-astra and gpt-6.2-astra (through the Codex SDK), and claude-opus-5-5.
* **Tokens:** about 9.58 B, roughly 9,300 USD at API list prices.
* **Edits:** 17,139 operations. The first 8,551 are the program it inherited from rulebase 2; 3,555 were made by
  rulebase 4's learners and the rest by framework migrations.
* **Duration:** 20 days (2026-11-03 to 11-23), about 169 hours of active learning.

## Results

Revision 17139 itself has not been evaluated. Revision 17136, three edits earlier, was run on HumanEval-Rust (644
functions, none of them in the training data):

* it emitted Rust for 636;
* 61 of those pass every test;
* 80.8% of the target instructions are covered.
