---
title: Anime Downloader Bot
emoji: 🎬
colorFrom: gray
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
---

# Anime Downloader Bot

Telegram bot that searches anime, resolves Sub/Dub episode lists, pulls the HLS stream
without re-encoding, then — when you choose **x265** — re-encodes the video to HEVC on
GitHub Actions, muxes the full English dialogue subtitle as a soft track, and delivers
the file to Telegram, Google Drive or GitHub Releases. Choosing **x264** delivers the
verified source as-is (no encode) with the same soft subtitle, so it is ready almost
instantly.

The H.264 source is only an intermediate for x265: it is verified (duration, audio)
before a temporary release upload, the encode workflow checks the result (hevc,
duration, audio, subtitle) before the bot downloads it, and the release is cleaned up
after. Set `X265=0` to hide the x265 choice and always deliver the source codec.

English subtitles arrive from the sources as WebVTT or ASS and are usually *typeset*:
next to the dialogue they carry a karaoke block where every single letter is its own
cue and vector-drawing coordinates. Both formats are parsed and that noise is stripped,
so the soft track contains full dialogue only. The track is flagged
`default+forced`, so players that ignore a plain default track (VLC, many TV and
mobile apps) still start the episode with the English subtitle already on.
Sub (Japanese) and dub episodes are
treated identically. If an upload to the chosen target fails, the finished file is
retried and delivered another way (Drive → GitHub → Telegram) within seconds instead of
re-running the download; GitHub orders return GitHub's own download link.

The free Render box talks to GitHub over a single slow stream, so episodes larger
than 48 MB are cut into byte ranges and uploaded (and later downloaded) several at
a time; if a range fails, the transfer falls back to one stream automatically. The
size never changes: the ranges are joined back byte-for-byte and checked with a
SHA-256 before encoding.

A long episode is also encoded faster: it is cut into evenly sized pieces and each
piece is encoded on its own GitHub runner at the same time, then joined back here
with the original audio and the chosen subtitle. Only episodes of 8 minutes or more
are split (`X265_CHUNKS`, default 4); the pieces are cut at exact timestamps so the
join has no gap or overlap, and if the parallel run fails or the joined file is
short, the bot automatically re-encodes the whole episode on a single runner. Short
episodes and any failure keep the proven one-runner path. The temporary release is
created once before the pieces are dispatched so the runners cannot race to create it,
and if the GitHub run finishes while a piece is still missing the bot falls back to the
single-runner encode instead of hanging.

## Storage limits and failover

- **Telegram** has no storage limit; only the 50 MB per-file bot cap, worked around
  with complete, lossless parts.
- **Google Drive** is the 15 GB free quota. When it is full the bot frees space
  itself: it deletes the oldest files it uploaded until the new episode fits, then
  uploads again, and the result card says the old bot uploads were rotated. Only
  files this bot created are ever touched. If even that is impossible, the episode
  is archived on GitHub instead of failing.
- **The source CDN** throttles the request *rate*, not the address: a single
  segment always answers 200. The bot therefore keeps a shared request budget
  (about two segments a second), slows down when the host pushes back, and keeps
  every downloaded segment on disk, so a retry resumes exactly where the last one
  stopped instead of starting the episode again. Only a real anti-bot challenge
  page (a named WAF block, not a plain 403/429) stops a job. The cooldown is kept
  **per CDN host**, so one walled show can never lock other anime out, and the bot
  tries the episode's other servers before giving up. A challenge on the first
  segment is retried after a short wait first, because Cloudflare serves the same
  page for a brief rate limit. Chrome TLS impersonation is tried automatically
  when plain HTTP is refused.
- **GitHub** keeps only the newest `GITHUB_KEEP_RELEASES` releases (default 80) and
  prunes the rest hourly, so the archive never grows without bound. Temporary encode
  releases are deleted too.
- **Render's temporary disk** is guarded: stale job folders are swept before a
  download when space is tight, and a clear message is shown instead of a raw
  "No space left on device".

The standby host is GitHub itself: `fallback-runner.yml` starts the same bot on
GitHub's free runners whenever the main Render host stops answering `/healthz`, and
hands back automatically once it returns. `keepalive.yml` keeps Render awake and
redeploys it if it dies. `scripts/failover_check.py` verifies that the standby is
ready (secrets, variables, workflows, health). For a real second host, create the same
Render service again from this repo with the same variables; jobs continue from the
database and Telegram's update queue.

## Environment secrets

| Key | Required | Notes |
| --- | --- | --- |
| `BOT_TOKEN` | yes | from @BotFather |
| `ADMIN_IDS` | no | comma separated telegram ids for /stats |
| `GITHUB_TOKEN` | yes for GitHub target and x265 | PAT with `repo` scope |
| `GITHUB_REPO` | no | default `anime--sotarge` |
| `GDRIVE_TOKEN_JSON` | yes for Drive target | full JSON of the authorized user token |
| `GDRIVE_FOLDER_ID` | no | target folder id |
| `BOT_API_URL` | no | local bot api server, lifts the 50 MB limit to 2 GB |
| `PROXY` | no | http/socks proxy for scraping |
| `MAX_CONCURRENT_DOWNLOADS` | no | default 2 |
| `DAILY_LIMIT_PER_USER` | no | default 15 |
| `X265` | no | `1` (default) encodes to HEVC on GitHub Actions |
| `X265_CRF_720` / `X265_CRF_480` | no | default 26 / 27 |
| `X265_PRESET` | no | default `fast` |
| `X265_CHUNKS` | no | `4` (default) parallel runners for episodes ≥ 8 min; `1` = one runner |
| `GITHUB_KEEP_RELEASES` | no | newest archive releases to keep, default 80; 0 = no count limit |
| `GITHUB_ARCHIVE_GB` | no | total archive size cap in GB, default 4; 0 = no size limit |
| `ENCODE_REPO` | no | repo holding `encode.yml`; default `<owner>/anime-bot` |

## Run locally

```bash
pip install -r requirements.txt
cp .env.example .env
python scripts/drive_auth.py      # one time, writes token.json
python main.py
```
