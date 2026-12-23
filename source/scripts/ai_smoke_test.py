#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AI API end-to-end smoke/matrix test against a live local AppRuntime.

Usage:
    python scripts/ai_smoke_test.py [--refresh] [--output FILE] [--sites a,b]
"""
import argparse
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
import sys
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class ApiClient:
    def __init__(self, base_url, token):
        self.base_url = base_url.rstrip("/")
        self.token = token

    def request(self, method, path, query=None, body=None, timeout=90):
        if query:
            clean = {k: v for k, v in query.items() if v is not None}
            if clean:
                path += "?" + urllib.parse.urlencode(clean)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"X-App-Token": self.token, "Authorization": "Bearer " + self.token}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
                ctype = response.headers.get("Content-Type", "")
                if "json" in ctype:
                    return response.status, json.loads(raw)
                return response.status, raw
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"error": raw}
        except Exception as exc:
            return 0, {"error": "%s: %s" % (type(exc).__name__, exc)}


def q(value):
    return urllib.parse.quote(str(value), safe="")


def summarize_items(feed):
    items = []
    if isinstance(feed, dict):
        for section in feed.get("sections", []) or []:
            items.extend(section.get("items", []) or [])
    return items


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", action="store_true", help="force refresh home feeds")
    parser.add_argument("--output", default=".tmp_ai_smoke_result.json")
    parser.add_argument("--sites", default="", help="comma-separated site ids")
    parser.add_argument("--skip-search", action="store_true")
    parser.add_argument("--skip-images", action="store_true")
    parser.add_argument("--timeout", type=int, default=55)
    args = parser.parse_args()

    from server.main import AppRuntime
    runtime = AppRuntime(data_dir=".tmp_ai_smoke_data", port=0)
    runtime.start()
    client = ApiClient(runtime.local_url, runtime.token)
    report = {"started_at": time.strftime("%Y-%m-%d %H:%M:%S"), "tools": {}, "sites": {}}
    try:
        status, schema = client.request("GET", "/api/ai/schema")
        report["tools"]["schema"] = {"status": status, "tool_count": len(schema.get("tools", {})) if isinstance(schema, dict) else 0}
        status, overview = client.request("GET", "/api/ai/overview")
        sites = overview.get("sites", []) if isinstance(overview, dict) else []
        report["tools"]["overview"] = {"status": status, "site_count": len(sites)}
        wanted = set(x.strip() for x in args.sites.split(",") if x.strip())
        for site in sites:
            site_id = site["site_id"]
            if wanted and site_id not in wanted:
                continue
            row = {"name": site.get("name"), "automation": site.get("automation"),
                   "categories": [c.get("name") for c in site.get("categories", [])]}
            t0 = time.time()
            # home
            st, home = client.request("GET", "/api/sites/%s/home" % q(site_id),
                                      query={"refresh": "1" if args.refresh else "0", "page": 1}, timeout=args.timeout)
            items = summarize_items(home)
            row["home"] = {"status": st, "count": len(items), "cached": home.get("cached") if isinstance(home, dict) else None}
            if isinstance(home, dict) and home.get("error"):
                row["home"]["error"] = home.get("error")
            print(site_id, "home", st, len(items), flush=True)
            # categories
            st_c, cats = client.request("GET", "/api/ai/sites/%s/categories" % q(site_id), timeout=20)
            cat_list = cats.get("categories", []) if isinstance(cats, dict) else []
            row["categories_feed"] = []
            for cat in cat_list[:1]:
                t1 = time.time()
                st_cf, feed = client.request("GET", "/api/ai/sites/%s/categories/%s" % (q(site_id), q(cat["id"])),
                                             query={"page": 1}, timeout=args.timeout)
                c_items = summarize_items(feed)
                row["categories_feed"].append({"id": cat.get("id"), "name": cat.get("name"), "status": st_cf,
                                               "count": len(c_items), "seconds": round(time.time() - t1, 1),
                                               "error": feed.get("error") if isinstance(feed, dict) else None})
            # search
            if not args.skip_search:
                st_s, search = client.request("GET", "/api/sites/%s/search" % q(site_id),
                                              query={"q": "斗破", "page": 1}, timeout=min(args.timeout, 45))
                row["search"] = {"status": st_s, "count": len(search.get("items", [])) if isinstance(search, dict) else 0,
                                 "error": search.get("error") if isinstance(search, dict) else None}
                print(site_id, "search", st_s, row["search"]["count"], flush=True)
            # detail + chapter images from first home/search comic
            comic_ref = items[0].get("comic_ref") if items else ""
            if comic_ref:
                st_d, detail = client.request("GET", "/api/sites/%s/comics/%s" % (q(site_id), q(comic_ref)), timeout=args.timeout)
                chapters = detail.get("chapters", []) if isinstance(detail, dict) else []
                row["detail"] = {"status": st_d, "title": detail.get("title") if isinstance(detail, dict) else None,
                                 "chapters": len(chapters),
                                 "preview_supported": detail.get("preview_supported") if isinstance(detail, dict) else None,
                                 "error": detail.get("error") if isinstance(detail, dict) else None}
                print(site_id, "detail", st_d, row["detail"].get("title"), len(chapters), flush=True)
                if chapters and not args.skip_images and isinstance(detail, dict) and detail.get("preview_supported") is not False:
                    unlocked = next((c for c in chapters if not c.get("locked")), chapters[0])
                    st_i, images = client.request("GET", "/api/sites/%s/comics/%s/chapters/%s/images" % (
                        q(site_id), q(comic_ref), q(unlocked["chapter_ref"])), query={"offset": 0, "limit": 5}, timeout=args.timeout)
                    row["chapter_images"] = {"status": st_i, "total": images.get("total") if isinstance(images, dict) else 0,
                                             "preview_supported": images.get("preview_supported") if isinstance(images, dict) else None,
                                             "image_count": len(images.get("images", [])) if isinstance(images, dict) else 0,
                                             "error": images.get("error") if isinstance(images, dict) else None}
                    print(site_id, "images", st_i, row["chapter_images"].get("total"), flush=True)
            row["seconds"] = round(time.time() - t0, 1)
            report["sites"][site_id] = row
            Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        runtime.stop()
    Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("WROTE", args.output)


if __name__ == "__main__":
    main()
