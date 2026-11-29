.PHONY: install lock test lint format scan

install: ## create .venv, install the project, arm the pre-commit secret scan
	@if command -v uv >/dev/null 2>&1; then \
		uv sync --locked --extra dev --python 3.12; \
	else \
		echo "uv not found: using python3 -m venv and pip (needs Python 3.11 or newer)"; \
		python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || { \
			echo "Python 3.11 or newer is needed; python3 is $$(python3 --version 2>&1)"; exit 1; }; \
		python3 -m venv .venv && \
			.venv/bin/pip install -r requirements.dev.txt && \
			.venv/bin/pip install -e . --no-deps; \
	fi
	@if git rev-parse --git-dir >/dev/null 2>&1; then \
		git config core.hooksPath .githooks; \
		echo "pre-commit hook armed: a commit is refused while a secret is in the worktree (make scan)"; \
	else \
		echo "not a git clone: pre-commit hook not armed"; \
	fi

# A dependency changed in pyproject.toml: run `uv lock` first. It rewrites uv.lock.
# `make lock` then exports uv.lock, and refuses while uv.lock is out of date.
lock: ## write requirements.dev.txt from uv.lock for the pip fallback; after a dependency change, uv lock first
	uv export --locked --extra dev --no-hashes --no-emit-project --output-file requirements.dev.txt

test: ## run the test suite (it includes the secret scan of the repository)
	.venv/bin/python -m pytest

lint: ## ruff check, configuration in pyproject.toml
	.venv/bin/ruff check .

format: ## ruff format
	.venv/bin/ruff format .

scan: ## look for secrets in the index and in every file git does not ignore; exit 1 when one is found
	.venv/bin/python scripts/scan_secrets.py --staged . && .venv/bin/python scripts/scan_secrets.py .
