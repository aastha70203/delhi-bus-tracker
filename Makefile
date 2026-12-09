.PHONY: install dev test lint fmt backtest loadtest docker
install:  ; python -m venv .venv && .venv/bin/pip install -e ".[dev]"
dev:      ; MODE=sim bustracker serve --port 8000
test:     ; pytest -q
lint:     ; ruff check src tests && ruff format --check src tests
fmt:      ; ruff format src tests && ruff check --fix src tests
backtest: ; bustracker backtest
loadtest: ; python scripts/loadtest.py --clients 1000 --seconds 30
docker:   ; docker build -t delhi-bus-tracker . && docker run --rm -p 8000:8000 delhi-bus-tracker
