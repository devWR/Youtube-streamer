#!/usr/bin/env bash
# Checks a built image without contacting the internet.
# Usage: scripts/smoke_test.sh [image]
set -euo pipefail

image=${1:-youtube-streamer}
containers=()

cleanup() {
  for id in ${containers[@]+"${containers[@]}"}; do
    docker rm --force --volumes "$id" >/dev/null || true
  done
}
trap cleanup EXIT

fail() {
  echo "FAILED: $1" >&2
  exit 1
}

# Sets $container. The options match compose.yaml, and Docker picks a free port.
start() {
  container=$(docker run --detach --pull never --read-only --volume /data \
    --cap-drop ALL --security-opt no-new-privileges:true \
    --publish 127.0.0.1::8000 "$@" "$image") || fail "the container does not start"
  containers+=("$container")
}

start
for _ in {1..60}; do
  running=$(docker inspect --format '{{.State.Running}}' "$container")
  [[ $running == false ]] && break
  sleep 0.5
done
[[ $running == false ]] || fail "the app starts without a login setting"
[[ $(docker inspect --format '{{.State.ExitCode}}' "$container") != 0 ]] ||
  fail "a refused start must end with an error"
docker logs "$container" 2>&1 | grep -q "Set ALLOWED_PRINCIPAL_ID" ||
  fail "the app stopped for another reason than the missing login setting"
echo "ok: refuses to start without a login setting"

start --env ALLOW_ANONYMOUS=true
address=http://$(docker port "$container" 8000/tcp)
health=
for _ in {1..60}; do
  health=$(curl --silent --max-time 5 "$address/healthz") && break
  sleep 0.5
done
[[ $health == '{"status":"ok"}' ]] || fail "/healthz does not respond"
page=$(curl --silent --fail --max-time 5 "$address/") || fail "the page does not respond"
[[ $page == *"<form"* ]] || fail "the page has no form"
echo "ok: page and /healthz"

inside() {
  docker exec --interactive "$container" "$@"
}

[[ $(inside id -u) != 0 ]] || fail "the app runs as root"
[[ $(inside ls -A /app | sort | xargs) == ".venv app" ]] || fail "unexpected files in /app"
echo "ok: normal user, only the app in the image"

inside sh -ec '
  cd /data
  ffmpeg -nostdin -loglevel error -f lavfi -i testsrc=duration=1:size=320x240:rate=10 \
    -f lavfi -i sine=duration=1 -c:v libx264 -pix_fmt yuv420p -c:a aac clip.mp4
  ffmpeg -nostdin -loglevel error -i clip.mp4 -vn -c:a libmp3lame -b:a 192k clip.mp3
' || fail "ffmpeg cannot convert a clip"
codec=$(inside ffprobe -v error -show_entries stream=codec_name -of csv=p=0 /data/clip.mp3)
[[ $codec == mp3 ]] || fail "the converted clip is not an MP3"
echo "ok: ffmpeg converts a clip"

# `deno --version` would not show that yt-dlp finds Deno, accepts its scripts and gets an answer.
# This solves a made-up YouTube challenge, which is to reverse a text.
answer=$(inside python - <<'PYTHON'
import os
from pathlib import Path

from yt_dlp.extractor.youtube.jsc._builtin.deno import DenoJCP
from yt_dlp.extractor.youtube.jsc.provider import (
    JsChallengeRequest,
    JsChallengeType,
    NChallengeInput,
)

from app.settings import load_settings
from app.ytdlp import Downloader, build_options

PLAYER = """(function(){
class Url{constructor(){this.v={}}set(k,v){this.v[k]=v}get(k){return this.v[k]}
turn(){this.v.n=[...this.v.n].reverse().join("")}}
function make(address,key,sig){const url=new Url;url.set("alr","yes");url.set(key,sig);return url}
}).call(this)"""


class Solver(DenoJCP):
    def _get_player(self, video_id, player_url):
        return PLAYER


class Quiet:
    def __getattr__(self, name):
        return lambda *args, **kwargs: None


options = build_options("mp4", "best", Path("/data"), load_settings(os.environ), print)
with Downloader(options) as ydl:
    solver = Solver(ydl.get_info_extractor("Youtube"), Quiet(), {})
    request = JsChallengeRequest(JsChallengeType.N, NChallengeInput("player", ["abc"]))
    (result,) = solver._real_bulk_solve([request])
    print(result.response.output.results["abc"] if result.response else result.error)
PYTHON
) || fail "Deno cannot run the scripts of yt-dlp"
[[ $answer == cba ]] || fail "Deno gave a wrong answer: $answer"
echo "ok: Deno runs the scripts of yt-dlp"

echo "Smoke test passed: $image"
