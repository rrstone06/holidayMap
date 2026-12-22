.PHONY: dev db migrate test lint job
PY := .venv/bin/python
export DATABASE_URL ?= postgresql://holidaymap:holidaymap@localhost:5433/holidaymap
export SESSION_SECRET ?= local-dev-only
export TEST_DATABASE_URL ?= $(DATABASE_URL)
-include .env

.venv: requirements.txt requirements-dev.txt
	python3.12 -m venv .venv
	$(PY) -m pip install -q -r requirements-dev.txt
	touch .venv

db:
	docker compose up -d --wait db

migrate: .venv db
	$(PY) -m shared.migrate

dev: migrate   ## API on http://localhost:8000
	$(PY) -m uvicorn api.main:app --reload --port 8000

test: .venv db
	$(PY) -m pytest -q

lint: .venv
	$(PY) -m ruff check .

job: migrate   ## make job NAME=scrape
	$(PY) -m jobs.$(NAME)
