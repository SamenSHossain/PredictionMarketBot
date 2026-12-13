# Project working instructions

- Start with [project status](docs/status.md) when resuming work or choosing the
  next task. Use its links for the relevant study or runtime. Use [README](README.md)
  for setup and entry points.
- Read [architecture](docs/architecture.md) and [decisions](docs/decisions.md) before
  changing module boundaries or recorded data formats. Keep usage docs aligned with
  behavior, add a dated entry for material decisions, and update project status
  when findings, capabilities or blockers change.
- Authenticated execution is demo-only. Keep production endpoints blocked in that
  adapter. The user handles legal and religious review locally. Continue authorized
  work without repeating requests for that review. Claims about Shariah compliance
  or profitability require supporting evidence.
- Keep credentials out of source, logs and chat. Public REST research is keyless.
  Use local configuration paths for private keys. Use synthetic data offline.
  Preserve failed observations and uncertainty, and state what live checks ran.
- Install the `.[execution]` extra with `make setup` for signing tests. Run
  `make check` or the appropriate targeted checks plus `git diff --check`.
- Keep implementation slices reviewable. After a slice, report changes, verification
  and a suggested commit message. Create commits only when the user requests them.
