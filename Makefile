# Task names match every repo built from this blueprint (fmt, lint, typecheck, test, check,
# check-changed, staged), so CI and AGENTS.md commands do not depend on the language.
# Product overlay: the generic Makefile plus `deps`, which .github/actions/setup-ci-deps runs.
SHELL := bash
.DEFAULT_GOAL := check

.PHONY: setup deps deps-fmt fmt fmt-check lint typecheck test build check check-changed staged

setup: deps-fmt
	npm ci
	git config core.hooksPath .githooks

# CI's install: the lockfile's packages plus Chromium and its system libraries for the integration test.
deps: deps-fmt
	npm ci
	npx --no-install playwright install --with-deps chromium

# Ruff (Python) in a local virtualenv, pinned in requirements-dev.txt; Prettier (JS, HTML, CSS) comes from npm.
deps-fmt:
	python3 -m venv .venv
	.venv/bin/pip install --quiet --disable-pip-version-check -r requirements-dev.txt

PRETTIER_FILES := 'worker/*.js' 'public/*.{js,html,css}' 'tests/*.js'
PY_FILES := container kit scripts tests

fmt:
	npx --no-install prettier --write $(PRETTIER_FILES)
	.venv/bin/ruff format $(PY_FILES)

fmt-check:
	npx --no-install prettier --check $(PRETTIER_FILES)
	.venv/bin/ruff format --check $(PY_FILES)

lint:
	shellcheck ci/pqc-tls-guard.sh scripts/check-request-reference.sh
	bash ci/pqc-tls-guard.sh

typecheck:
	for f in worker/*.js public/*.js tests/*.js; do node --check "$$f" || exit 1; done
	python3 -I -c 'import ast, sys; [ast.parse(open(p, encoding="utf-8").read(), p) for p in sys.argv[1:]]' container/*.py kit/*.py scripts/*.py tests/*.py tests/fixture/*.py ci/t3-pqc-tls-guard

test:
	node --test tests/worker.test.js
	python3 tests/validator_test.py
	python3 tests/dropbox_client_test.py
	node --test tests/integration.test.js
	docker build --target pqc-test --progress=plain .

build:
	npx --no-install wrangler deploy --dry-run --env staging
	npx --no-install wrangler deploy --dry-run --env production

check: fmt-check lint typecheck test

check-changed:
	bash scripts/check-changed.sh

# What the pre-commit hook runs: fast checks only.
staged: fmt-check lint
