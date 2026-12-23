#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Open a URL in Chromium and print/save page structure (AI browser inspection helper).

Examples:
    python scripts/browser_inspect.py https://manga.bilibili.com/ --html out.html --screenshot out.png
    python scripts/browser_inspect.py https://example.com/ --headed --wait-ms 2500
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.browser_inspector import inspect_page


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("url")
    parser.add_argument("--headed", action="store_true", help="show the browser window")
    parser.add_argument("--timeout", type=int, default=20000)
    parser.add_argument("--wait-ms", type=int, default=1500)
    parser.add_argument("--wait-for", default="")
    parser.add_argument("--scroll", type=int, default=0)
    parser.add_argument("--html", default="", help="save rendered HTML to this path")
    parser.add_argument("--screenshot", default="", help="save screenshot to this path")
    parser.add_argument("--keep-open-ms", type=int, default=0, help="headed mode: keep browser open for N ms")
    parser.add_argument("--all-links", action="store_true")
    args = parser.parse_args()
    result = inspect_page(args.url, headless=not args.headed, timeout=args.timeout, wait_ms=args.wait_ms,
                          wait_for=args.wait_for or None, scroll=args.scroll,
                          screenshot_path=args.screenshot or None, html_path=args.html or None,
                          keep_open_ms=args.keep_open_ms, include_all_links=args.all_links)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
