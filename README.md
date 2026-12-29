# Youtube-streamer

A small private web app. You paste a video link, pick MP4 or MP3, and download the file.
FastAPI, yt-dlp, ffmpeg and Deno run together in one Docker container.

This is a personal tool. Use it only for content you have the right to download.
Many sites, including YouTube, may forbid downloading in their terms.

## Quick start

You need Docker.

```
docker compose up --build
```

Open http://localhost:8000. The first build takes a few minutes.
Stop the app with `docker compose down`. A normal stop also deletes the downloaded files.
If the app was killed, they are deleted at the next start.

Compose runs the app without a login, so it is reachable only from your own computer.
Without a login the app answers only at `localhost`, `127.0.0.1` and `[::1]`, on any port. Other names are refused, so that a website cannot use the app through your browser.
Deployment to Azure is planned but not included yet.

## What you get

- **Video:** the best available quality up to 2160p (4K), or less if you choose so. It is counted on the shorter side, so a portrait video can be 1080x1920.
  - Up to 1080p you usually get H.264 with AAC sound in an MP4 file, which plays almost everywhere. Above that sites usually offer only AV1 or VP9, sometimes in a WebM file. Some players cannot open these, but VLC can.
  - When the size of a video is known to be over the limit, a lower resolution that fits is taken. The page shows the resolution you got.
  - When a video has nothing as small as your choice, you get its smallest version.
- **MP3:** 192 kbps, with title and cover art when available.

Shortly after the start the page shows the cover image, title and length of the video, so you can cancel when it is the wrong one. Not every site offers a cover image.

A file stays available for one hour. Starting a new download deletes the previous file.

## How it works

The web app never downloads a video itself. It starts a separate worker process for each download, so a stuck or cancelled one can be stopped completely.

```mermaid
sequenceDiagram
    actor User
    participant Page as Page in the browser
    participant App as Web app
    participant Worker as Worker process
    participant Site as Video site

    User->>Page: Paste a link, choose quality, click Video or MP3
    Page->>App: POST /jobs
    App->>App: Check the link, delete the previous file
    App->>Worker: Start
    App-->>Page: Job ID

    par The worker downloads
        Worker->>Site: Look up the video (yt-dlp)
        Site-->>Worker: Title, length, available formats
        Worker-->>App: Title and length
        Worker->>Site: Get the cover image
        Worker-->>App: Small JPEG, if there is one
        Worker->>Site: Download video and sound
        Worker-->>App: Progress
        Worker->>Worker: Merge or convert to MP3 (ffmpeg)
        Worker-->>App: File is ready, or the reason why it failed
    and The page asks every 2 seconds
        loop Until the job is ready or failed
            Page->>App: GET /jobs/ID
            App-->>Page: State, percent, title, length
        end
        Page->>App: GET /jobs/ID/image
        App-->>Page: Cover image
    end

    alt Wrong video, at any time before the end
        User->>Page: Click Cancel
        Page->>App: DELETE /jobs/ID
        App->>Worker: Stop it
        App->>App: Delete its files
    else File is ready
        User->>Page: Click Download file
        Page->>App: GET /jobs/ID/file
        App-->>User: Video or MP3 file
        Note over App: Deletes the file after one hour or at the next start
    end
```

Every connection of the worker is checked first. Addresses inside a private network are refused, also after a redirect.

## Settings

Set these as environment variables, for example under `environment` in `compose.yaml`.

| Variable | Default | Meaning |
|---|---|---|
| `ALLOW_ANONYMOUS` | not set | `true` runs the app without a login. For local use only |
| `ALLOWED_PRINCIPAL_ID` | not set | The only user ID that may use the app. It is compared with the `X-MS-CLIENT-PRINCIPAL-ID` header. Wins over `ALLOW_ANONYMOUS` |
| `MAX_FILE_BYTES` | 1500000000 | Largest download |
| `MAX_JOB_FOLDER_BYTES` | 3200000000 | Largest size of all working files of one download |
| `JOB_TIMEOUT_SECONDS` | 3600 | A download is stopped after this time |
| `FILE_LIFETIME_SECONDS` | 3600 | A finished file is deleted after this time |
| `MAX_HEIGHT` | 2160 | Highest video resolution, counted on the shorter side. The choice on the page cannot exceed it |
| `MP3_BITRATE_KBPS` | 192 | MP3 quality |
| `DATA_DIR` | `/data` | Folder for temporary files. It must be a mount that the app can write to |

Merging sound and video needs about twice the size of the file. If you raise `MAX_FILE_BYTES`, raise `MAX_JOB_FOLDER_BYTES` to more than twice that value.

The app refuses to start when neither of the first two is set.
Use `ALLOWED_PRINCIPAL_ID` only behind a login proxy that sets the header itself. Anyone who can reach the app directly can fake it.

## Known limits

- One download at a time. No playlists, live streams, subtitles or copy-protected videos.
- Sites can refuse a download at any time, and some refuse servers in data centers. The page then says so.
- No cookies or accounts, so private and age-restricted videos do not work.
- Sites change often. When downloads start to fail, update yt-dlp: `uv lock --upgrade-package yt-dlp`, then build again.
- Jobs live in memory. A restart loses the running download and the finished file.
- On a phone, keep the page open until the file is saved.

## Tests

With [uv](https://docs.astral.sh/uv/) installed:

```
uv sync
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

Tests that need ffmpeg are skipped when it is not installed. The image build runs all of them:

```
docker build --target test .
```

The smoke test checks a built image without contacting the internet:

```
docker compose build
scripts/smoke_test.sh youtube-streamer
```
