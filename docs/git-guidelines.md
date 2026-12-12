# Git Guidelines

Use small branches and commits. Each commit should have one reason to exist.

## Branches

```bash
git checkout -b feat/phase-0-foundation
git checkout -b feat/kalshi-market-data
git checkout -b feat/index-threshold-model
```

## Commit Rules

- Do not commit `.env`, private keys, logs, local data, or generated caches.
- Commit project structure separately from strategy logic.
- Commit tests with the code they verify.
- Use a short imperative subject for one change: `Add strategy comparisons` or
  `Fix queue accounting`. Put supporting detail in the body when needed.
- Do not concatenate several commit subjects into one line.
- Before committing, run:

```bash
git status --short
PYTHONPATH=src python -m unittest discover -s tests
```

## Useful Commit Messages

```text
Add local configuration validation
Add JSON logging baseline
Add Kalshi market data client
Add index threshold fair value model
```
