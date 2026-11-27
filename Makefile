PY ?= .venv/bin/python
PORT ?= 8741

.PHONY: install test lint demo serve loadtest stripe-setup ci

install:
	python3 -m venv .venv
	.venv/bin/pip install -U pip
	.venv/bin/pip install -e ".[dev]"

test:
	$(PY) -m pytest

lint:
	$(PY) -m ruff check kiln tests scripts
	$(PY) -m ruff format --check kiln tests scripts

ci: lint test

demo:
	$(PY) -m kiln.bootstrap demo --reset
	@echo "Desk http://127.0.0.1:$(PORT)/"
	$(PY) -m uvicorn kiln.api:app --host 0.0.0.0 --port $(PORT)

serve:
	$(PY) -m uvicorn kiln.api:app --host 0.0.0.0 --port $(PORT)

loadtest:
	$(PY) scripts/load_test.py

stripe-setup:
	$(PY) scripts/setup_stripe.py
