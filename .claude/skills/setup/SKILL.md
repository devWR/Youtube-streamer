---
name: setup
description: Guide a new developer through preparing their machine before running Youtube-streamer for the first time. Checks uv and Docker, installs dependencies, runs the tests and starts the container. Use when someone is new to the repo, or says "set up my machine" or "first-time setup".
---

Walk the developer through setup one step at a time.
Check each step first, report the result, and only then help with what is missing.
Keep the language plain and short.

## Rules

- Never ask the developer to paste a key, token or password into the chat.
- Never read, print or echo the contents of `.env` or any other `.env*` file.
- Do not install software without an explicit yes for that action.
- If a step fails, show the shortest error line that explains it and suggest one fix. Do not retry in a loop.
- Stop only containers you started yourself.

## Steps

### 1. Check the tools (read-only)

| Tool | Check | Needed for |
|---|---|---|
| uv | `uv --version` | installs Python 3.12 and the dependencies, runs tests and lint |
| Docker | `docker --version` and `docker compose version` | runs the app with ffmpeg inside |
| Git | `git --version` | version control |

Show a short table of found and missing tools.

### 2. Install the dependencies

Run `uv sync`. It fetches Python 3.12 if needed.

### 3. Run the tests

Run `uv run pytest` and `uv run ruff check .`.
Tests marked `media` need ffmpeg and are skipped without it. If some were skipped, say so. `docker build --target test .` runs them all.

### 4. Start the app

Run `docker compose up --build`. The first build takes a few minutes.
Open http://localhost:8000 and check that the page loads.
When done, stop it with `docker compose down`.

### 5. Summarise

List what passed, what is missing and the next step.
