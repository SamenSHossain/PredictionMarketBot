# Git Guidelines

Use small branches and commits. Each commit should have one reason to exist.

## Branches

```bash
git switch -c feat/research-report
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
make check
```

## Useful Commit Messages

```text
Add a paired replay comparison
Fix replay queue accounting
```
