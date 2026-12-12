PYTHON ?= python3
VENV := .venv
RUN := $(VENV)/bin/python
CONFIG ?= experiments/maker.json
SAMPLES ?= 1800
MARKETS ?= 2

.PHONY: help setup test check example research compare

help:
	@echo "make setup       Create a local environment with demo signing support"
	@echo "make check       Run offline tests and whitespace checks"
	@echo "make example     Compare strategies on synthetic data (offline)"
	@echo "make research    Record public data and compare strategies (no key or orders)"
	@echo "                 Override SAMPLES=120 MARKETS=1 for a short check"
	@echo "make compare CAPTURES='path1 path2' OUTPUT=data/my-report"

setup:
	$(PYTHON) -m venv $(VENV)
	$(RUN) -m pip install -e '.[execution]'

test:
	PYTHONPATH=src $(RUN) -W error::ResourceWarning -m unittest discover -s tests -v

check: test
	git diff --check

example:
	PYTHONPATH=src $(RUN) -m kalshiquant.cli research-compare examples/maker-capture.jsonl --config $(CONFIG) --output-dir data/examples/run-$$(date +%Y%m%d-%H%M%S)

research:
	PYTHONPATH=src $(RUN) -m kalshiquant.cli research-run --config $(CONFIG) --samples $(SAMPLES) --markets $(MARKETS)

compare:
	@test -n "$(CAPTURES)" -a -n "$(OUTPUT)" || (echo "Set CAPTURES and a new OUTPUT directory"; exit 2)
	PYTHONPATH=src $(RUN) -m kalshiquant.cli research-compare $(CAPTURES) --config $(CONFIG) --output-dir $(OUTPUT)
