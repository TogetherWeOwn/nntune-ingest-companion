SHELL := bash
.DEFAULT_GOAL := check

.PHONY: setup deps deps-fmt fmt fmt-check lint typecheck test test-watcher build check check-changed staged

setup: deps-fmt
	npm ci
	git config core.hooksPath .githooks

deps: deps-fmt
	npm ci
	npx --no-install playwright install --with-deps chromium

deps-fmt:
	python3 -m venv .venv
	.venv/bin/pip install --quiet --disable-pip-version-check -r requirements-dev.txt

PRETTIER_FILES := 'worker/*.js' 'public/*.{js,html,css}' 'tests/*.js'
PY_FILES := ci container kit scripts tests

fmt:
	npx --no-install prettier --write $(PRETTIER_FILES)
	.venv/bin/ruff format $(PY_FILES)

fmt-check:
	npx --no-install prettier --check $(PRETTIER_FILES)
	.venv/bin/ruff format --check $(PY_FILES)

lint:
	shellcheck ci/*.sh scripts/*.sh .githooks/*
	@if git ls-files -- '*.flac' '*.wav' '*.mp3' '*.m4a' '*.ogg' '*.aiff' | grep .; then \
	  echo 'Commit no audio: tests generate their FLACs at run time.' >&2; exit 1; fi
	bash ci/pqc-tls-guard.sh
	python3 -I ci/wrangler-guard.py

typecheck:
	for f in worker/*.js public/*.js tests/*.js; do node --check "$$f" || exit 1; done
	python3 -I -c 'import ast, sys; [ast.parse(open(p, encoding="utf-8").read(), p) for p in sys.argv[1:]]' ci/*.py container/*.py kit/*.py scripts/*.py tests/*.py tests/fixture/*.py ci/t3-pqc-tls-guard

test:
	node --test tests/worker.test.js
	python3 tests/validator_test.py
	python3 -I -S tests/server_upload_test.py
	python3 -I -S tests/dropbox_client_test.py
	node --test tests/integration.test.js
	docker build --target pqc-test --progress=plain .
	docker build --target cover-test --progress=plain .

# Needs only Python, so CI runs it in its own job without the audio tools.
test-watcher:
	python3 -I -S tests/watcher_test.py -v

build:
	npx --no-install wrangler deploy --dry-run --env staging
	npx --no-install wrangler deploy --dry-run --env production

check: fmt-check lint typecheck test test-watcher

check-changed:
	bash scripts/check-changed.sh

staged: fmt-check lint
