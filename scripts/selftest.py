"""End-to-end sanity check that does not need Telegram.

    python scripts/selftest.py "frieren"
    python scripts/selftest.py "frieren" --download 480
"""
import argparse
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.sources import anikoto
from app import downloader


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("query")
    ap.add_argument("--download", choices=["480", "720"], default=None)
    args = ap.parse_args()

    t0 = time.time()
    host = anikoto.live_host()
    print(f"host: {host} ({time.time()-t0:.2f}s)")

    t0 = time.time()
    results = anikoto.search(args.query)
    print(f"search: {len(results)} results ({time.time()-t0:.2f}s)")
    for r in results[:5]:
        print("  -", r["slug"], "|", r["title"])

    if not results:
        raise SystemExit("no results")

    slug = results[0]["slug"]
    t0 = time.time()
    meta = anikoto.anime_meta(slug)
    print(f"meta: {meta['title']} id={meta['ani_id']} ({time.time()-t0:.2f}s)")

    t0 = time.time()
    eps = anikoto.episodes(meta["ani_id"])
    print(f"episodes: {len(eps)} ({time.time()-t0:.2f}s) sub={sum(e['sub'] for e in eps)} dub={sum(e['dub'] for e in eps)}")
    print("  first:", eps[0], "last:", eps[-1])

    if args.download:
        ep = eps[0]["num"]
        audio = "dub" if eps[0]["dub"] else "sub"
        print(f"downloading ep {ep} {audio} {args.download}p ...")

        async def go():
            res = await downloader.download(meta["title"], slug, ep, audio, args.download, 9999,
                                            progress=lambda s: print("  ..", s))
            return res

        res = asyncio.run(go())
        print("file:", res["path"])
        print("size:", round(res["size"] / 1048576, 1), "MB")
        print("subs:", res["subs"])


if __name__ == "__main__":
    main()
