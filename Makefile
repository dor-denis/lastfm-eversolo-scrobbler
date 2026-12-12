VENV := .venv
PYTHON := $(VENV)/bin/python
PYTEST := $(VENV)/bin/pytest
RUFF := $(VENV)/bin/ruff
MYPY := $(VENV)/bin/mypy

.PHONY: check lint typecheck test install

check: lint typecheck test

lint:
	$(RUFF) check .

typecheck:
	$(MYPY) src/eversolo_scrobbler

test:
	$(PYTEST)

install:
	python3 -m venv $(VENV)
	$(PYTHON) -m pip install -e '.[dev]'