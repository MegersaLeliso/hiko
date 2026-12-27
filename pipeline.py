"""Full pipeline: scout -> resolve -> filter -> apply.

    python pipeline.py              # dry-run (default)
    python pipeline.py              # LIVE (default): submit clean forms
    python pipeline.py --dry-run    # fill only
    python pipeline.py --skip-scout # only process what's already in the DB
Output is mirrored to logs/pipeline.log (the dashboard tails it).
"""
import argparse
import asyncio
import sys
from datetime import datetime

from playwright.async_api import async_playwright

import db
from applier import run_applier_passes, sync_email_status
from browser import open_context
from config import HEADLESS_RESOLVE, LOG_DIR, MAX_APPLY_PER_RUN, MAX_RESOLVE_PER_RUN
from exclusions import sweep
from filter import run_filter
from scraper import resolve_urls, scout

LOG_FILE = LOG_DIR / "pipeline.log"


def log(msg: str):
    line = f"{datetime.now():%H:%M:%S} {msg}"
    print(line, flush=True)
    with LOG_FILE.open("a") as f:
        f.write(line + "\n")


async def main(a):
    LOG_DIR.mkdir(exist_ok=True)
    a.live = not a.dry_run
    LOG_FILE.write_text("")
    db.init_db()
    log(f"=== pipeline start ({'LIVE' if a.live else 'DRY-RUN'}) ===")
    if not a.skip_scout:
        from config import SOURCES
        if SOURCES.get("intern_list", True):
            await asyncio.to_thread(scout, log)
        if SOURCES.get("simplify_summer2027"):
            import simplify_source
            try:
                await asyncio.to_thread(simplify_source.scout, False, log)
            except Exception as e:
                log(f"[simplify] skipped this run: {type(e).__name__}: {str(e)[:160]}")
        if SOURCES.get("underclassmen_opportunities"):
            import underclassmen_source
            try:
                await asyncio.to_thread(underclassmen_source.scout, log)
            except Exception as e:
                log(f"[underclassmen] skipped this run: {type(e).__name__}: {str(e)[:160]}")
        if SOURCES.get("shelf"):
            import shelf_source
            try:
                await asyncio.to_thread(shelf_source.scout, False, log)
            except Exception as e:
                log(f"[shelf] skipped this run: {type(e).__name__}: {str(e)[:160]}")
    if (gone := sweep()):             # before resolve, so excluded companies don't use up its limit
        log(f"[exclude] {len(gone)} job(s) at excluded companies moved to Filtered out")
    async with async_playwright() as pw:
        ctx = await open_context(pw, headless=HEADLESS_RESOLVE)
        await resolve_urls(ctx, log, limit=a.resolve_limit)
        await run_filter(ctx, log)
        await ctx.close()
        await run_applier_passes(pw, live=a.live, log=log, limit=a.limit)
        await sync_email_status(pw, log)
    log("=== pipeline done ===")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    m = ap.add_mutually_exclusive_group()
    m.add_argument("--dry-run", action="store_true", help="fill but never submit")
    m.add_argument("--live", action="store_true", help="(default) submit clean forms")
    ap.add_argument("--skip-scout", action="store_true")
    ap.add_argument("--limit", type=int, default=MAX_APPLY_PER_RUN, help="forms to attempt this run (daily live cap still applies)")
    ap.add_argument("--resolve-limit", type=int, default=MAX_RESOLVE_PER_RUN, help="NEW jobs to resolve this run")
    try:
        asyncio.run(main(ap.parse_args()))
    except Exception as e:
        log(f"!!! pipeline crashed: {type(e).__name__}: {e}")
        sys.exit(1)
