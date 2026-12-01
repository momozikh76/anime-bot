"""Keeps a Hugging Face Space awake.

Free Spaces pause after a period without requests. Point this script at the space
URL and run it from any machine that is on, or register the same URL on a free
cron pinger (cron-job.org, UptimeRobot) if you do not want to keep a machine on.

    python scripts/keepalive.py https://USER-SPACE.hf.space --every 600
"""
import argparse
import time

import httpx


def ping(url: str) -> bool:
    try:
        r = httpx.get(url, timeout=60, follow_redirects=True)
        return r.status_code < 500
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--every", type=int, default=600)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    while True:
        ok = ping(args.url)
        print(("up " if ok else "down ") + time.strftime("%H:%M:%S"), flush=True)
        if args.once:
            return
        time.sleep(args.every)


if __name__ == "__main__":
    main()
