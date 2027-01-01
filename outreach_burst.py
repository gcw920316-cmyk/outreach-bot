#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fill the daily quota inside one cloud run, paced safely.

Used as the GitHub Actions tick entry point. GitHub's native cron on a
public repo can be delayed by tens of minutes to an hour; a single plain
"--once" run would then send only one email per hour. This wrapper keeps
calling the daemon tick inside the same run until the daily limit is
reached, the office-hours window closes, or the time budget runs out.
Each send is still spaced by at least min_interval_sec (>= 180s here).
"""
import argparse
import random
import time

import outreach_daemon as od

MIN_PACE_SEC = 180


def load_all():
    cfg = od.load_json(od.CONFIG_PATH, od.DEFAULT_CONFIG)
    pack = od.load_json(od.PACK_PATH, od.DEFAULT_PACK)
    return cfg, pack


def main():
    ap = argparse.ArgumentParser(description="Burst outreach tick for GitHub Actions")
    ap.add_argument("--max-minutes", type=float, default=25.0,
                    help="total time budget for this run (default 25)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    start = time.time()
    deadline = start + args.max_minutes * 60.0
    stop_reason = "max_minutes"
    round_no = 0

    while True:
        round_no += 1
        cfg, pack = load_all()
        conn = od.db()
        try:
            before = od.sent_today(conn, cfg)
            od.tick(conn, cfg, pack, dry_run=args.dry_run)
            conn.commit()
            after = od.sent_today(conn, cfg)
            limit = od.effective_daily_limit(conn, cfg)
            remaining = limit - after
            can_send = (
                od.in_office_hours(cfg)
                and remaining > 0
                and od.smtp_blocked(conn) is None
                and od.pick_next_lead(conn) is not None
            )
        finally:
            conn.close()

        print(
            "BURST round %d | sent_before=%d sent_after=%d | remaining=%d | can_send=%s | t=%.0fs"
            % (round_no, before, after, remaining, can_send, time.time() - start),
            flush=True,
        )

        if args.dry_run:
            stop_reason = "dry_run"
            break
        if not can_send:
            stop_reason = "quota/window/queue exhausted"
            break

        pace = max(int(cfg.get("min_interval_sec", 90)), MIN_PACE_SEC) + random.uniform(0, 60)
        if time.time() + pace > deadline:
            stop_reason = "deadline"
            break
        print("BURST sleep %.0fs before next send" % pace, flush=True)
        time.sleep(pace)

    print(
        "BURST stop: %s | rounds=%d | elapsed=%.0fs"
        % (stop_reason, round_no, time.time() - start),
        flush=True,
    )


if __name__ == "__main__":
    main()
