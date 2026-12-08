# Project working instructions

- Read `docs/architecture.md` and `docs/decisions.md` before changing module boundaries
  or recorded data formats. Keep architecture, usage examples, and decision status
  aligned with the implemented behavior. Add a dated decision entry for material changes.
- The user wants continued implementation in small, reviewable slices. After each
  completed slice, report what changed, how it was verified, and a suggested commit
  message. Supply messages; create commits only when the user requests commits.
- The user handles legal and religious review locally. Continue authorized development
  without repeatedly asking about that review. Do not assert Shariah compliance or
  profitability without supporting evidence. Current implementation has no execution.
- Keep secrets out of source, logs, and chat. Public REST research currently needs
  no credentials. For future authenticated development, use local configuration paths
  rather than asking the user to paste private keys.
- Use synthetic data for offline tests. State whether live connectivity was actually
  verified. Preserve failed observations and explicit uncertainty in research results.
- Run checks appropriate to a change. Current suite:
  `PYTHONPATH=src python3 -W error::ResourceWarning -m unittest discover -s tests -v`.
  Also run `git diff --check` before reporting a completed slice.
