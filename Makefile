.PHONY: ci backend-ci frontend-ci arch dev-backend dev-frontend demo

ci: arch backend-ci frontend-ci

arch:
	./scripts/check-architecture.sh

backend-ci:
	cd backend && uv sync --frozen && uv run ruff format --check app tests evals && uv run ruff check app tests evals && uv run mypy && uv run pytest -q -n auto

frontend-ci:
	python3 scripts/check-contrast.py
	node --test "extension/tests/*.test.mjs"
	cd frontend && pnpm install --frozen-lockfile && pnpm lint && pnpm typecheck && pnpm test && pnpm build

dev-backend:
	cd backend && uv run app-server

dev-frontend:
	cd frontend && pnpm dev

# Synthetic demo install on http://127.0.0.1:8090 (scripts/demo/run.sh)
demo:
	bash scripts/demo/run.sh
