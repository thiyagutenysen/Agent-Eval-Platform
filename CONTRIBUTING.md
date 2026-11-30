# Contributing

Thanks for helping. Anything is welcome: a new scenario, a new fault kind, a better agent version, a fix, or an issue saying something is confusing.

## Setup

0. Python 3.11+ and Docker (or your own Postgres 17)
1. Install
   ```bash
   python -m venv .venv && source .venv/bin/activate
   pip install -e ".[dev]"
   cp .env.example .env
   docker compose up -d db jaeger
   ```
2. Run the tests. They don't need an API key
   ```bash
   pytest
   ```

## Adding a scenario

This is the easiest way to help, and the one that grows the project most.

0. Copy a scenario in `scenarios/` that is close to yours. The file name and the `id` must match.
1. Write the customer's messages in `turns`, and what should happen in `expect`. See the comments in `agenteval/scenarios.py` for every option.
2. If you need a customer or an order that isn't in `scenarios/seed.yaml`, add it under `seed_extra` in your own file. Please don't change rows in seed.yaml, other scenarios depend on them.
3. Lock it
   ```bash
   python -m agenteval lock
   ```
4. Record it. This needs a DeepSeek key (a full run costs a few cents)
   ```bash
   python -m agenteval record --agent v2 --scenario your_scenario
   ```
   No key? Open the PR anyway and say so. A maintainer will record it.

Changing an existing scenario: bump its `version`, then run `python -m agenteval lock`. Results are only compared between runs of the same scenario version, so a change never shows up as a regression by itself.

## Adding a fault kind

Add it to `FAULT_KINDS` and the middleware in `agenteval/faults.py`, add a test in `tests/test_faults.py`, and use it in a scenario.

## Adding an agent version

0. Copy `agents/v2.yaml` to `agents/v3.yaml` and change what you want: model, prompt, retries.
1. Record it: `python -m agenteval record --agent v3`
2. Commit the cassettes and `results/v3.json`. CI replays every version and fails if v3 is worse than v2.

## Code style

The code is written the way I write Python:

- snake_case for everything, plain long names (`first_class_index`, not `fci`)
- settings in UPPER_CASE at the top of the file
- a short lowercase comment above a block that says what it does or why, not a docstring on every function
- plain functions first, a class only when it holds state
- type hints on function signatures
- `logging` with the `asctime:levelname:name:message` format, `print` only for what the person running it should see
- no commented out code, no bare `except:`

Black and ruff keep the rest consistent:

```bash
black agenteval tests
ruff check agenteval tests
```

Commit messages short and plain, like `add a scenario for partial refunds`.

## Pull requests

- `pytest`, `black --check` and `ruff check` pass
- a new or changed scenario is locked (and recorded, or you said you couldn't)
- if behaviour changed, say what and why in the PR

## Questions

Open an issue. There are no silly ones.
