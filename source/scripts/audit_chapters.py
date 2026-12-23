# -*- coding: utf-8 -*-
"""Audit chapter lists of all 15 sites via live API calls."""
import argparse
import json
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

import sys
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server.main import AppRuntime
from server.refs import encode_ref, REF_RE

CASES = [
    ("baozi_crawler", "包子漫画", "https://cn.bzmanga.com/comic/yirenzhixia-dongmantang"),
    ("baozimh_crawler", "小包子", "https://baozimh.org/manga/wotianmingdafanpai-tianmingfanpaiyuanzhuhuizhudongman"),
    ("bilibili_crawler", "哔哩哔哩漫画", "https://manga.bilibili.com/detail/mc24742"),
    ("boluobao_crawler", "菠萝包", "https://manhua.sfacg.com/mh/BZELW/"),
    ("caigle_crawler", "拷贝漫画", "https://www.caigle.org/books/26.html"),
    ("favcomic_crawler", "喜漫漫画", "https://www.kutoon.com/comic/love-at-moonrise"),
    ("gmh_crawler", "G社漫画", "https://m.g-mh.org/manga/bailailindechuliapolianzhong"),
    ("haoduoman_crawler", "好多漫", "https://www.haoduoman.com/manhua/69099"),
    ("kuaikan_crawler", "快看漫画", "https://www.kuaikanmanhua.com/web/topic/21881"),
    ("manwa1_crawler", "漫蛙1", "https://www.manwacx.cc/comic/67575"),
    ("manwa2_crawler", "漫蛙2", "https://www.manwacx.cc/comic/67575"),
    ("manwa3_crawler", "漫蛙3", "https://www.manwacx.cc/comic/67575"),
    ("manwa4_crawler", "漫蛙4", "https://www.manwacx.cc/comic/67575"),
    ("tencent_crawler", "腾讯动漫", "https://ac.qq.com/Comic/ComicInfo/id/656723"),
    ("wmh_crawler", "漫画1234", "http://m.wmh1234.com/comic/16838.html"),
]

MARKERS = ("上次读到这里", "继续阅读", "会员专享", "尊享特权", "免费", "K币", "下载", "登录", "注册", "更新时间")
REF_OVERRIDES = {
    "manwa1_crawler": "67575",
    "manwa2_crawler": "67575",
    "manwa3_crawler": "67575",
    "manwa4_crawler": "67575",
}


def audit():
    report = {"generated_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"), "sites": []}
    with tempfile.TemporaryDirectory() as td:
        rt = AppRuntime(sites_dir="sites_data", data_dir=str(Path(td) / "data"), port=0, static_dir="web_dist")
        rt.start()
        try:
            def api(path, timeout=200):
                req = urllib.request.Request(rt.local_url.rstrip("/") + path, headers={"X-App-Token": rt.token})
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.loads(r.read().decode("utf-8"))

            for site_id, name, url in CASES:
                entry = {"site_id": site_id, "name": name, "url": url, "ok": False}
                try:
                    ref = REF_OVERRIDES.get(site_id) or encode_ref(url)
                    detail = api("/api/sites/%s/comics/%s" % (site_id, urllib.parse.quote(ref, safe="")))
                    chapters = detail.get("chapters") or []
                    refs = [c.get("chapter_ref") or "" for c in chapters]
                    urls = [c.get("url") or "" for c in chapters]
                    indexes = [c.get("index") for c in chapters]
                    titles = [c.get("title") or "" for c in chapters]
                    hosts = Counter(urllib.parse.urlparse(u).netloc for u in urls)
                    suspected = []
                    empty = 0
                    locked = 0
                    for c in chapters:
                        title = c.get("title") or ""
                        if not title.strip():
                            empty += 1
                        if c.get("locked"):
                            locked += 1
                        if any(marker in title for marker in MARKERS):
                            suspected.append({"index": c.get("index"), "title": title})
                    dup_titles = [t for t, n in Counter(titles).items() if n > 1]
                    entry.update({
                        "ok": True,
                        "title": detail.get("title"),
                        "preview_supported": detail.get("preview_supported"),
                        "chapters_count": len(chapters),
                        "unique_refs": len(set(refs)),
                        "unique_urls": len(set(urls)),
                        "duplicate_refs": len(refs) - len(set(refs)),
                        "duplicate_urls": len(urls) - len(set(urls)),
                        "indexes_sequential": indexes == list(range(1, len(chapters) + 1)),
                        "index_min": min(indexes) if indexes else None,
                        "index_max": max(indexes) if indexes else None,
                        "locked_count": locked,
                        "empty_title_count": empty,
                        "invalid_ref_count": sum(1 for r in refs if not REF_RE.fullmatch(r or "")),
                        "invalid_url_count": sum(1 for u in urls if not u.startswith(("http://", "https://"))),
                        "suspected_title_noise": suspected[:10],
                        "suspected_title_noise_count": len(suspected),
                        "duplicate_title_count": len(dup_titles),
                        "duplicate_titles_sample": dup_titles[:5],
                        "hosts": dict(hosts),
                        "first_titles": titles[:3],
                        "last_titles": titles[-3:],
                        "locked_sample": [c.get("title") for c in chapters if c.get("locked")][:5],
                    })
                except urllib.error.HTTPError as exc:
                    body = exc.read().decode("utf-8", errors="replace")
                    try:
                        payload = json.loads(body).get("error", {})
                    except ValueError:
                        payload = {"message": body[:300]}
                    entry.update({"error_status": exc.code, "error_code": payload.get("code"), "error": payload.get("message") or body[:300]})
                except Exception as exc:
                    entry.update({"error": "%s: %s" % (type(exc).__name__, exc)})
                report["sites"].append(entry)
        finally:
            rt.stop()
    return report


def to_markdown(report):
    lines = [
        "# 全站章节列表体检报告", "",
        "生成时间：`%s`" % report["generated_at"], "",
        "| 站点 | 状态 | 章节数 | 唯一URL | 顺序 | 锁定 | 标题异常 | 首章 / 末章 | 备注 |",
        "|---|---:|---:|---:|---|---:|---:|---|---|",
    ]
    for item in report["sites"]:
        name = "%s (`%s`)" % (item["name"], item["site_id"])
        if not item.get("ok"):
            lines.append("| %s | 失败 | - | - | - | - | - | - | %s %s |" % (
                name, item.get("error_status", ""), item.get("error", "")))
            continue
        first = item["first_titles"][0] if item["first_titles"] else ""
        last = item["last_titles"][-1] if item["last_titles"] else ""
        notes = []
        if item["duplicate_refs"] or item["duplicate_urls"]:
            notes.append("重复ref=%d url=%d" % (item["duplicate_refs"], item["duplicate_urls"]))
        if item["empty_title_count"]:
            notes.append("空标题=%d" % item["empty_title_count"])
        if item["invalid_ref_count"] or item["invalid_url_count"]:
            notes.append("非法ref=%d url=%d" % (item["invalid_ref_count"], item["invalid_url_count"]))
        if item["suspected_title_noise_count"]:
            notes.append("标题噪声=%d" % item["suspected_title_noise_count"])
        if item["duplicate_title_count"]:
            notes.append("重复标题=%d" % item["duplicate_title_count"])
        lines.append("| %s | 正常 | %d | %d | %s | %d | %d | %s / %s | %s |" % (
            name, item["chapters_count"], item["unique_urls"], "是" if item["indexes_sequential"] else "否",
            item["locked_count"], item["suspected_title_noise_count"],
            first.replace("|", "\\|"), last.replace("|", "\\|"), "；".join(notes) or "-"))
    lines.append("")
    lines.append("## 明细")
    for item in report["sites"]:
        lines.append("")
        lines.append("### %s (`%s`)" % (item["name"], item["site_id"]))
        if not item.get("ok"):
            lines.append("- 加载失败：`%s` %s" % (item.get("error_code", ""), item.get("error", "")))
            continue
        lines.append("- 漫画：%s（preview_supported=%s）" % (item.get("title"), item.get("preview_supported")))
        lines.append("- 章节：%d，唯一URL：%d，索引连续：%s，范围：%s..%s，锁定：%d" % (
            item["chapters_count"], item["unique_urls"], item["indexes_sequential"],
            item["index_min"], item["index_max"], item["locked_count"]))
        lines.append("- 前 3 章：%s" % " / ".join(item["first_titles"]))
        lines.append("- 后 3 章：%s" % " / ".join(item["last_titles"]))
        if item["locked_sample"]:
            lines.append("- 锁定示例：%s" % " / ".join(str(x) for x in item["locked_sample"]))
        if item["suspected_title_noise"]:
            lines.append("- 标题疑似含状态文字：%s" % "; ".join("%s:%s" % (x["index"], x["title"]) for x in item["suspected_title_noise"]))
        if item["duplicate_titles_sample"]:
            lines.append("- 重复标题示例：%s" % " / ".join(item["duplicate_titles_sample"]))
        lines.append("- 章节 URL 域名分布：%s" % json.dumps(item["hosts"], ensure_ascii=False))
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", default=str(ROOT / ".omo" / "evidence" / "chapter-audit.json"))
    parser.add_argument("--md", default=str(ROOT / "docs" / "chapter-audit.md"))
    args = parser.parse_args()
    data = audit()
    out_json, out_md = Path(args.json), Path(args.md)
    out_json.parent.mkdir(parents=True, exist_ok=True); out_md.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    out_md.write_text(to_markdown(data), encoding="utf-8")
    for item in data["sites"]:
        if item.get("ok"):
            print("%-20s ok chapters=%-5d unique=%-5d seq=%-5s locked=%-4d noise=%-2d duptitles=%-3d | %s ... %s" % (
                item["site_id"], item["chapters_count"], item["unique_urls"], item["indexes_sequential"],
                item["locked_count"], item["suspected_title_noise_count"], item["duplicate_title_count"],
                item["first_titles"][0] if item["first_titles"] else "", item["last_titles"][-1] if item["last_titles"] else ""))
        else:
            print("%-20s FAIL %s %s" % (item["site_id"], item.get("error_code", ""), str(item.get("error", ""))[:120]))
    print("wrote", out_json, out_md)
