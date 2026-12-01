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
without re-encoding, and delivers the file to Telegram, Google Drive or GitHub Releases.

## Environment secrets

| Key | Required | Notes |
| --- | --- | --- |
| `BOT_TOKEN` | yes | from @BotFather |
| `ADMIN_IDS` | no | comma separated telegram ids for /stats |
| `GITHUB_TOKEN` | yes for GitHub target | PAT with `repo` scope |
| `GITHUB_REPO` | no | default `anime--sotarge` |
| `GDRIVE_TOKEN_JSON` | yes for Drive target | full JSON of the authorized user token |
| `GDRIVE_FOLDER_ID` | no | target folder id |
| `BOT_API_URL` | no | local bot api server, lifts the 50 MB limit to 2 GB |
| `PROXY` | no | http/socks proxy for scraping |
| `MAX_CONCURRENT_DOWNLOADS` | no | default 2 |
| `DAILY_LIMIT_PER_USER` | no | default 15 |

## Run locally

```bash
pip install -r requirements.txt
cp .env.example .env
python scripts/drive_auth.py      # one time, writes token.json
python main.py
```
