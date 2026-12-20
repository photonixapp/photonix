# Photonix

## Current State
**Last updated:** 2026-12-20
**Status:** Active. `master` holds the settings area, demo low-memory mode and the ML improvements (ONNX classifiers, CLIP semantic search, events, optional `photonix-ml` sidecar; PR #519). The shared working tree is on `master`.
**Next:** object storage — plan `docs/plans/object-storage.md`, ticket #12 (Ready), branch `feat/object-storage`. Waits on the founder's steps below.
**Blockers (founder):** host the `20260719` model files listed in `MODELS_HOSTING.md` and add them to `https://photonix.org/models.json` (until then `:edge` images can't download the new models); decide the InsightFace weights licensing question (details in `MODELS_HOSTING.md`); create the Backblaze B2 EU account and buckets (object storage plan M0).
**Tracking:** tickets and plans use the epix skills with `.agent/project.yml` (board: photonixapp Kanban). Status lives on the board, not in this file.
**Dev-env notes:** several Claude sessions share this working tree — stage only your own files and don't switch branches in it (use a git worktree). The running compose project is `docker` (e2e helpers need `COMPOSE_PROJECT_NAME=docker`). Verify UI changes in an isolated Playwright instance, not the shared playwright-mcp browser.


## Public docs

User and developer docs live in a separate repo, `~/projects/photonix-website` (`docs/*.md`, mkdocs, served at photonix.org/docs; homepage copy in `templates/index.html`). This repo's README only covers running from source and a few operator notes. When a change alters something a user or operator sees (a new image or container, an environment variable, memory or hardware needs, the install or upgrade steps, a classifier or model, a headline feature), file a docs ticket in `photonixapp/photonix-website` from the same session, naming the pages to change, and link it from the PR. Don't edit the website repo from a photonix session unless asked; it has its own branches and `CLAUDE.md`.

## Development Setup

- **Build**: `make build` (Docker Compose dev)
- **Start**: `make start` (must be running before tests)
- **Stop**: `make stop`
- **Shell**: `make shell` (exec into container)
- **Tests**: `make test` (runs pytest inside Docker container via `docker compose run`)
- Tests run inside Docker — the dev containers (`make start`) must be running first
- Test runner: `python test.py` which invokes pytest with `tests/` directory
- Test config: `tests/pytest.ini` sets `DJANGO_SETTINGS_MODULE = photonix.web.test_settings`
- Tests use SQLite in-memory DB and real Redis
- Raw processing tests may skip if raw photo files can't be downloaded from external URLs
