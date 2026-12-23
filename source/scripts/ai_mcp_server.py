#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Minimal MCP (stdio JSON-RPC 2.0) server exposing 通用漫画下载器 to AI clients.

Run from the project root:
    python scripts/ai_mcp_server.py

The server starts an in-process AppRuntime on a random localhost port and exposes
tools for sites, home feeds, categories, search, comics, chapter images,
downloads, job logs, health checks and Playwright browser inspection.
"""
import contextlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PROTOCOL_VERSION = "2024-11-05"
APP_INFO = {"name": "comic-downloader-ai", "version": "1.3.0"}

TOOLS = [
    ("list_sites", "List all manga sites with automation mode, health, capabilities and recorded categories.", {}),
    ("get_overview", "Return sites/categories overview and job summary.", {}),
    ("get_home", "Get a site's 24h-cached home recommendations (refresh=true forces reload).",
     {"site_id": {"type": "string"}, "refresh": {"type": "boolean"}, "page": {"type": "integer"}}),
    ("get_categories", "Get categories recorded in a site's crawler py file.", {"site_id": {"type": "string"}}),
    ("get_category", "Fetch comics for a site category (e.g. 热血 / 玄幻).",
     {"site_id": {"type": "string"}, "category_id": {"type": "string"}, "page": {"type": "integer"}}),
    ("search", "Search comics on a site.", {"site_id": {"type": "string"}, "query": {"type": "string"}, "page": {"type": "integer"}}),
    ("get_comic", "Get comic metadata and complete chapter list.", {"site_id": {"type": "string"}, "comic_ref": {"type": "string"}}),
    ("get_chapter_images", "Get previewable chapter image URLs.",
     {"site_id": {"type": "string"}, "comic_ref": {"type": "string"}, "chapter_ref": {"type": "string"},
      "offset": {"type": "integer"}, "limit": {"type": "integer"}}),
    ("create_download", "Create a download job.",
     {"site_id": {"type": "string"}, "comic_ref": {"type": "string"}, "chapter_refs": {"type": "array", "items": {"type": "string"}},
      "options": {"type": "object"}}),
    ("list_jobs", "List download jobs/history.", {}),
    ("get_job", "Get one download job.", {"job_id": {"type": "string"}}),
    ("cancel_job", "Cancel a job immediately.", {"job_id": {"type": "string"}}),
    ("retry_failed_job", "Retry failed images of a failed job.", {"job_id": {"type": "string"}}),
    ("delete_job", "Delete a finished job history record and its log.", {"job_id": {"type": "string"}}),
    ("read_job_log", "Read a job's external log file content.", {"job_id": {"type": "string"}}),
    ("open_job_log", "Open a job's external log file with the system default program.", {"job_id": {"type": "string"}}),
    ("health_check", "Start health check for all sites or one site.", {"site_id": {"type": "string"}}),
    ("health_status", "Get persisted health check progress/results.", {}),
    ("inspect_page", "Open a page in Chromium via Playwright and return its structure (links/headings/classes); can save HTML/screenshot or open visible browser.",
     {"url": {"type": "string"}, "headless": {"type": "boolean"}, "wait_ms": {"type": "integer"},
      "wait_for": {"type": "string"}, "scroll": {"type": "integer"}, "html_path": {"type": "string"},
      "screenshot_path": {"type": "string"}, "keep_open_ms": {"type": "integer"}}),
]


class Bridge:
    def __init__(self):
        self.runtime = None
        self.base_url = os.environ.get("COMIC_AI_BASE_URL", "").rstrip("/")
        self.token = os.environ.get("COMIC_AI_TOKEN", "")
        if not self.base_url:
            with contextlib.redirect_stdout(sys.stderr):
                from server.main import AppRuntime
                self.runtime = AppRuntime(
                    sites_dir=os.environ.get("COMIC_AI_SITES_DIR") or None,
                    data_dir=os.environ.get("COMIC_AI_DATA_DIR") or None,
                    port=0,
                )
                self.runtime.start()
                self.base_url = self.runtime.local_url.rstrip("/")
                self.token = self.runtime.token

    def close(self):
        if self.runtime is not None:
            with contextlib.redirect_stdout(sys.stderr):
                self.runtime.stop()
            self.runtime = None

    def request(self, method, path, query=None, body=None):
        if query:
            clean = {key: value for key, value in query.items() if value is not None}
            if clean:
                path += "?" + urllib.parse.urlencode(clean)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"X-App-Token": self.token, "Authorization": "Bearer " + self.token}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers=headers)
        with contextlib.redirect_stdout(sys.stderr):
            try:
                with urllib.request.urlopen(req, timeout=180) as response:
                    raw = response.read()
                    ctype = response.headers.get("Content-Type", "")
                    if "json" in ctype:
                        return json.loads(raw.decode("utf-8"))
                    return raw.decode("utf-8", errors="replace")
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace")
                try:
                    return json.loads(raw)
                except ValueError:
                    return {"error": {"code": "HTTP_%s" % exc.code, "message": raw or str(exc)}}

    @staticmethod
    def q(value):
        return urllib.parse.quote(str(value), safe="")

    def call(self, name, args):
        args = args or {}
        if name == "list_sites":
            return self.request("GET", "/api/sites")
        if name == "get_overview":
            return self.request("GET", "/api/ai/overview")
        if name == "get_home":
            return self.request("GET", "/api/sites/%s/home" % self.q(args["site_id"]),
                                {"refresh": "1" if args.get("refresh") else "0", "page": args.get("page", 1)})
        if name == "get_categories":
            return self.request("GET", "/api/ai/sites/%s/categories" % self.q(args["site_id"]))
        if name == "get_category":
            return self.request("GET", "/api/ai/sites/%s/categories/%s" % (self.q(args["site_id"]), self.q(args["category_id"])),
                                {"page": args.get("page", 1)})
        if name == "search":
            return self.request("GET", "/api/sites/%s/search" % self.q(args["site_id"]),
                                {"q": args["query"], "page": args.get("page", 1)})
        if name == "get_comic":
            return self.request("GET", "/api/sites/%s/comics/%s" % (self.q(args["site_id"]), self.q(args["comic_ref"])))
        if name == "get_chapter_images":
            return self.request("GET", "/api/sites/%s/comics/%s/chapters/%s/images" % (
                self.q(args["site_id"]), self.q(args["comic_ref"]), self.q(args["chapter_ref"])),
                {"offset": args.get("offset", 0), "limit": args.get("limit", 20)})
        if name == "create_download":
            payload = {"site_id": args["site_id"], "comic_ref": args["comic_ref"],
                       "chapter_refs": args["chapter_refs"], "options": args.get("options") or {}}
            return self.request("POST", "/api/jobs", body=payload)
        if name == "list_jobs":
            return self.request("GET", "/api/jobs")
        if name == "get_job":
            return self.request("GET", "/api/jobs/%s" % self.q(args["job_id"]))
        if name == "cancel_job":
            return self.request("POST", "/api/jobs/%s/cancel" % self.q(args["job_id"]))
        if name == "retry_failed_job":
            return self.request("POST", "/api/jobs/%s/retry-failed" % self.q(args["job_id"]))
        if name == "delete_job":
            return self.request("DELETE", "/api/jobs/%s" % self.q(args["job_id"]))
        if name == "read_job_log":
            return self.request("GET", "/api/ai/jobs/%s/log" % self.q(args["job_id"]))
        if name == "open_job_log":
            return self.request("POST", "/api/jobs/%s/open-log" % self.q(args["job_id"]))
        if name == "health_check":
            body = {"site_id": args["site_id"]} if args.get("site_id") else {}
            return self.request("POST", "/api/health/check", body=body)
        if name == "health_status":
            return self.request("GET", "/api/health/check/status")
        if name == "inspect_page":
            payload = dict(args)
            return self.request("POST", "/api/ai/browser/inspect", body=payload)
        raise KeyError("unknown tool: %s" % name)


def send(message):
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def response(req_id, result=None, error=None):
    message = {"jsonrpc": "2.0", "id": req_id}
    if error is not None:
        message["error"] = error
    else:
        message["result"] = result
    send(message)


def main():
    bridge = Bridge()
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            method = message.get("method")
            req_id = message.get("id")
            params = message.get("params") or {}
            if method == "initialize":
                response(req_id, {"protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                                  "capabilities": {"tools": {}}, "serverInfo": APP_INFO})
            elif method == "notifications/initialized":
                continue
            elif method == "ping":
                response(req_id, {})
            elif method == "tools/list":
                response(req_id, {"tools": [
                    {"name": name, "description": desc,
                     "inputSchema": {"type": "object", "properties": props, "required": [k for k in props if k in ("site_id", "comic_ref", "chapter_ref", "chapter_refs", "job_id", "query", "category_id", "url")]}}
                    for name, desc, props in TOOLS
                ]})
            elif method == "tools/call":
                name = params.get("name")
                arguments = params.get("arguments") or {}
                try:
                    result = bridge.call(name, arguments)
                    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, indent=2)
                    response(req_id, {"content": [{"type": "text", "text": text}],
                                      "isError": isinstance(result, dict) and "error" in result})
                except Exception as exc:
                    response(req_id, {"content": [{"type": "text", "text": "%s: %s" % (type(exc).__name__, exc)}], "isError": True})
            elif method == "shutdown":
                response(req_id, {})
                break
            elif req_id is not None:
                response(req_id, error={"code": -32601, "message": "Method not found: %s" % method})
    finally:
        bridge.close()


if __name__ == "__main__":
    main()
