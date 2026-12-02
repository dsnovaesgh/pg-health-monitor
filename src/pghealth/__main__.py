"""python -m pghealth [--dsn postgresql://...] [--md report.md] [--json report.json]
                    [--fail-on warning|critical] [--webhook https://...]

DSN from --dsn, PGHEALTH_DSN or DATABASE_URL. Use a read-only role in production.
Exit code 2 when a finding at or above --fail-on exists (for cron / CI).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

from .model import Severity
from .runner import run


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default=os.getenv("PGHEALTH_DSN") or os.getenv("DATABASE_URL"))
    ap.add_argument("--md")
    ap.add_argument("--json")
    ap.add_argument("--fail-on", choices=["warning", "critical"])
    ap.add_argument("--webhook", default=os.getenv("PGHEALTH_WEBHOOK"),
                    help="POST {'text': summary} here when something is at or above --fail-on")
    args = ap.parse_args()
    if not args.dsn:
        ap.error("no DSN: pass --dsn or set PGHEALTH_DSN")

    report = run(args.dsn)
    md = report.to_markdown()
    print(md)
    if args.md:
        Path(args.md).write_text(md)
    if args.json:
        Path(args.json).write_text(json.dumps(report.to_dict(), indent=1, default=str))

    if args.fail_on and report.worst is not None and report.worst >= Severity[args.fail_on.upper()]:
        if args.webhook:
            top = [f"[{f.severity.name}] {f.check} {f.target}: {f.summary}"
                   for f in sorted(report.findings, key=lambda f: -f.severity)[:5]]
            body = json.dumps({"text": "Postgres health:\n" + "\n".join(top)}).encode()
            req = urllib.request.Request(args.webhook, body, {"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
