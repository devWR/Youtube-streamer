# Youtube-streamer

A small private web app. You paste a video link, pick MP4 or MP3, and download the file.
FastAPI and yt-dlp run in one Docker container. The design is in the spec under `docs/superpowers/specs/` (local only, not committed).
This file lists the rules for working on the code.

## Stack

- Python 3.12, managed with `uv`.
- FastAPI with uvicorn. One page, no frontend framework.
- yt-dlp does the downloading. ffmpeg merges and converts, so it must be in the image.
- Docker and Docker Compose run the app.
- pytest for tests, ruff for lint and format.

## Hard rules

- Only http and https links. Block non-public addresses and 168.63.129.16. Never install curl_cffi.
- One job at a time. Starting a new job deletes the previous file.
- Limits (file size, job folder size, timeout, file lifetime, max height, MP3 bitrate) live in config with defaults, each overridable by an environment variable. A prompt or the page is not a limit.
- Logs never contain URLs, titles or login headers. Raw yt-dlp text never reaches the page.
- Never read, print or commit secrets. Keys come from environment variables. `.env` is ignored by git.
- The repository is public. Never add personal data, work or company details, or real IDs.
- Write comments only to explain why. Do not restate what the code does.

## Workflow

- Work on a branch named like `feat/app` or `docs/readme`. Never push to `main` and never force-push it.
- Never push without the owner's explicit yes. Changes reach `main` through a pull request.
- Commit messages use Conventional Commits with a scope: `type(scope): description`. Use the imperative, lowercase, no trailing period, at most 72 characters.
- Never commit anything under `docs/superpowers/` or `.superpowers/`.
- When creating a pull request, use the `show-me` skill to visualize the changes in its description. Use only markdown that GitHub renders: never HTML files or HTML tags.
- Before merging, run `/code-review` and `/security-review` on the branch.

## Skills

Use the `superpowers` skills and the skills of this repository:
- `brainstorming` before adding a new part.
- `writing-plans` for work with several steps.
- `test-driven-development` for logic that can be tested: URL checks, size and time limits, file cleanup.
- `systematic-debugging` before fixing a bug.
- `verification-before-completion` before claiming that something works.
- `requesting-code-review` before merging.
- `grill-me` to stress-test a design.
- `show-me` to explain a change visually, always when creating a pull request.
- `/setup` to prepare a new machine before the first run.

## Commands

- Install: `uv sync`
- Unit tests: `uv run pytest` (tests marked `media` are skipped when ffmpeg is not installed)
- Lint: `uv run ruff check .` and `uv run ruff format --check .`
- Run the app: `docker compose up --build`, then open http://localhost:8000
- All tests, including `media`: `docker build --target test .`
- Smoke test of a built image: `scripts/smoke_test.sh youtube-streamer`
- Running without Docker needs ffmpeg installed on the machine.
