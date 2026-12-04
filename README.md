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
without re-encoding, then re-encodes the video to x265 (HEVC) on GitHub Actions,
muxes the full English dialogue subtitle as a soft track, and delivers the file to
Telegram, Google Drive or GitHub Releases.

The H.264 source is only an intermediate: it is verified (duration, audio) before a
temporary release upload, the encode workflow checks the result (hevc, duration,
audio, subtitle) before the bot downloads it, and the release is cleaned up after.
Set `X265=0` to skip the encode and deliver the source codec.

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
episodes and any failure keep the proven one-runner path.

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
| `ENCODE_REPO` | no | repo holding `encode.yml`; default `<owner>/anime-bot` |

## Run locally

```bash
pip install -r requirements.txt
cp .env.example .env
python scripts/drive_auth.py      # one time, writes token.json
python main.py
```
