#!/usr/bin/env python3
"""release-watch collector.

feeds.json に定義された RSS / Atom フィードを取得し、正規化した JSON を出力する。
表示は「タイトル + 短い抜粋 + 元記事リンク」前提のため、本文全文は保持しない。

使い方:
    python collector.py [--feeds feeds.json] [--output public/feed.json]

通常実行では feeds.json から feed.json を生成し、同じフォルダに
feeds-ai.json があれば ai-feed.json も生成する。feeds-ai.json が無い場合は
従来通り feed.json のみを生成する。

取得に失敗した情報源があっても全体は止めず、sources[].status に記録して続行する。
終了コードは、設定ファイルが読めない等の致命的エラーの場合のみ非0。
"""

import argparse
import calendar
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import feedparser

USER_AGENT = "release-watch/0.1 (+https://it2.tokushima.jp/release-watch/)"
FETCH_TIMEOUT_SEC = 20
FETCH_INTERVAL_SEC = 0.5  # 情報源間の礼儀正しい間隔
RETRY_WAIT_SEC = 2.0
EXCERPT_MAX_CHARS = 200

# セキュリティ関連と判定するキーワード（title + excerpt に対して大文字小文字を区別しない）
SECURITY_PATTERN = re.compile(
    r"(security|cve-\d{4}-\d+|vulnerabilit\w*|脆弱性|セキュリティ|patch|パッチ)",
    re.IGNORECASE,
)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_feed(url: str) -> bytes:
    """フィードを取得する。ネットワーク系エラーは1回だけリトライする。"""
    last_error = None
    for attempt in range(2):
        if attempt:
            time.sleep(RETRY_WAIT_SEC)
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_SEC) as resp:
                return resp.read()
        except urllib.error.HTTPError:
            raise  # 4xx/5xx はリトライしても直らないことが多いので即時失敗
        except Exception as exc:  # タイムアウト、接続切断など
            last_error = exc
    raise last_error


def make_excerpt(raw: str) -> str:
    """HTMLを除去し、空白を整えて200文字程度に切り詰める。"""
    if not raw:
        return ""
    text = _TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    text = _WS_RE.sub(" ", text).strip()
    if len(text) > EXCERPT_MAX_CHARS:
        text = text[:EXCERPT_MAX_CHARS].rstrip() + "…"
    return text


def entry_published_iso(entry) -> str | None:
    """published / updated を ISO8601 UTC 文字列にする。取れなければ None。"""
    for attr in ("published_parsed", "updated_parsed"):
        parsed = getattr(entry, attr, None)
        if parsed:
            ts = calendar.timegm(parsed)
            return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None


def normalize_entries(feed_def: dict, parsed) -> list[dict]:
    items = []
    for entry in parsed.entries:
        title = _WS_RE.sub(" ", html.unescape(getattr(entry, "title", "") or "")).strip()
        link = (getattr(entry, "link", "") or "").strip()
        if link and not link.startswith(("http://", "https://")):
            # Sakana AIのように相対リンクのAtomフィードがあるため絶対URL化する。
            link = urllib.parse.urljoin(feed_def["feed_url"], link)
        if not title or not link.startswith(("http://", "https://")):
            continue
        raw_summary = getattr(entry, "summary", "") or ""
        if not raw_summary and getattr(entry, "content", None):
            raw_summary = entry.content[0].get("value", "")
        excerpt = make_excerpt(raw_summary)
        items.append(
            {
                "title": title,
                "link": link,
                "published": entry_published_iso(entry),
                "excerpt": excerpt,
                "source_id": feed_def["id"],
                "source_name": feed_def["name"],
                "category": feed_def["category"],
                # force_security: AWSセキュリティ速報のように、情報源自体が
                # セキュリティ専門の場合はキーワード判定によらず true にする。
                "security": bool(feed_def.get("force_security"))
                or bool(SECURITY_PATTERN.search(f"{title} {excerpt}")),
            }
        )
    return items


def sort_key(item: dict):
    # 日付降順。日付なし(None)は最後。
    return (item["published"] is not None, item["published"] or "")


def collect_one(feed_def: dict) -> tuple[dict, list[dict]]:
    """1情報源を収集し、(source_status, items) を返す。失敗しても例外を投げない。"""
    status = {
        "id": feed_def["id"],
        "name": feed_def["name"],
        "category": feed_def["category"],
        "feed_url": feed_def["feed_url"],
        "site_url": feed_def.get("site_url", ""),
        "status": "ok",
        "last_fetched": utcnow_iso(),
        "item_count": 0,
        "error": None,
    }
    try:
        body = fetch_feed(feed_def["feed_url"])
    except urllib.error.HTTPError as exc:
        status.update(status="error", error=f"HTTP {exc.code}")
        return status, []
    except Exception as exc:
        status.update(status="error", error=f"{type(exc).__name__}: {exc}")
        return status, []

    parsed = feedparser.parse(body)
    items = normalize_entries(feed_def, parsed)
    if not items:
        detail = "フィードから記事を取得できませんでした"
        if parsed.bozo and getattr(parsed, "bozo_exception", None):
            detail += f" ({type(parsed.bozo_exception).__name__}: {parsed.bozo_exception})"
        status.update(status="error", error=detail)
        return status, []

    # 情報源ごとの除外パターン（例: Next.js の canary）。
    # 全件除外になってしまう場合は、情報源が空に見えないよう除外を無効化する。
    exclude = feed_def.get("exclude_pattern")
    if exclude:
        pattern = re.compile(exclude, re.IGNORECASE)
        filtered = [i for i in items if not pattern.search(i["title"])]
        if filtered:
            items = filtered

    # リンク先ドメインの検証。記事リンクは公式サイト（site_url）のドメイン
    # （または allowed_link_domains に明記したドメイン。GitHub Releases等）
    # でなければならない。フィード自体のドメインは許可に含めない。
    # 無関係なアカウントのフィードを誤って採用した場合（2026-12-18 の
    # note.com/pfn 取り違え）や、外部サイトへの広告リンクをここで落とす。
    site_host = urllib.parse.urlparse(feed_def.get("site_url", "")).netloc
    allowed_domains = {site_host.removeprefix("www.")}
    allowed_domains.update(feed_def.get("allowed_link_domains", []))
    allowed_domains.discard("")

    def link_domain_ok(link: str) -> bool:
        host = urllib.parse.urlparse(link).netloc
        # www 有無の違い（php.net と www.php.net）も同一ドメインとして扱う。
        return any(
            host == d or host.endswith("." + d) or d.endswith("." + host)
            for d in allowed_domains
        )

    kept = [i for i in items if link_domain_ok(i["link"])]
    dropped = len(items) - len(kept)
    if dropped:
        status["dropped_link_domain"] = dropped
    if not kept:
        status.update(
            status="error",
            error="記事リンクのドメインが公式サイトと一致しません"
            "（情報源の取り違えの可能性）",
        )
        return status, []
    items = kept

    items.sort(key=sort_key, reverse=True)
    cap = int(feed_def.get("cap", 15))
    items = items[:cap]
    status["item_count"] = len(items)
    return status, items


def collect_config(feeds_path: Path, out_path: Path) -> int:
    """1つのfeeds定義を収集してJSONを書き出す。致命的エラー時のみ非0。"""
    try:
        config = json.loads(feeds_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"feeds定義が読めません ({feeds_path}): {exc}", file=sys.stderr)
        return 1

    categories = config.get("categories", [])
    feed_defs = [f for f in config.get("feeds", []) if f.get("enabled", True)]

    sources = []
    all_items = []
    for index, feed_def in enumerate(feed_defs):
        if index:
            time.sleep(FETCH_INTERVAL_SEC)
        status, items = collect_one(feed_def)
        sources.append(status)
        all_items.extend(items)
        mark = "OK " if status["status"] == "ok" else "ERR"
        print(f"[{mark}] {status['id']}: {status['item_count']} items"
              + (f" ({status['error']})" if status["error"] else ""))

    # link で重複除去（先に現れた方を残す）
    seen = set()
    deduped = []
    for item in all_items:
        if item["link"] in seen:
            continue
        seen.add(item["link"])
        deduped.append(item)

    deduped.sort(key=sort_key, reverse=True)

    output = {
        "generated_at": utcnow_iso(),
        "categories": categories,
        "sources": sources,
        "items": deduped,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    ok_count = sum(1 for s in sources if s["status"] == "ok")
    security_count = sum(1 for i in deduped if i["security"])
    print(f"\nDone: {ok_count}/{len(sources)} sources ok, "
          f"{len(deduped)} items ({security_count} security) -> {out_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="release-watch collector")
    parser.add_argument("--feeds", default=str(Path(__file__).parent / "feeds.json"))
    parser.add_argument(
        "--feeds-ai",
        default=str(Path(__file__).parent / "feeds-ai.json"),
        help="AIサービス情報源定義。存在する場合のみ ai-feed.json も生成する",
    )
    parser.add_argument("--output", default=str(Path(__file__).parent / "public" / "feed.json"))
    args = parser.parse_args()

    out_path = Path(args.output)
    result = collect_config(Path(args.feeds), out_path)
    if result != 0:
        return result

    feeds_ai_path = Path(args.feeds_ai)
    if feeds_ai_path.exists():
        print(f"\nCollecting AI feeds from {feeds_ai_path}")
        return collect_config(feeds_ai_path, out_path.parent / "ai-feed.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
