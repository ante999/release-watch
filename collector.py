#!/usr/bin/env python3
"""release-watch collector.

feeds.json に定義された RSS / Atom フィードを取得し、正規化した JSON を出力する。
表示は「タイトル + 短い抜粋 + 元記事リンク」前提のため、本文全文は保持しない。

使い方:
    python collector.py [--feeds feeds.json] [--output public/feed.json]

通常実行では feeds.json から feed.json を生成し、同じフォルダに
feeds-ai.json があれば ai-feed.json も生成する。feeds-ai.json が無い場合は
従来通り feed.json のみを生成する。

表示用JSON（feed.json / ai-feed.json）は情報源ごとの上限で切った最新分だけを
含む。これとは別に、無期限アーカイブ（feed-archive.json /
ai-feed-archive.json）を生成する。アーカイブは公開中の前回アーカイブと
前回表示用JSON、今回収集分を link で重複除去してマージするため、上限から
押し出された記事も消えない。初回は前回表示用JSONを種として開始する。

取得に失敗した情報源があっても全体は止めず、sources[].status に記録して続行する。
その情報源の表示分は前回分（アーカイブ内の最新分）で補う。
前回アーカイブが取得できない・壊れている場合は、アーカイブを切り捨てて
上書きしないよう収集を中止して非0で終了する（公開中の旧データが残る）。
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

import gzip

import feedparser

USER_AGENT = "release-watch/0.1 (+https://it2.tokushima.jp/release-watch/)"
# 公開中の前回JSON（アーカイブのマージ元）の置き場所。
DEFAULT_PREVIOUS_BASE_URL = "https://ante999.github.io/release-watch/"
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
                body = resp.read()
                # DeepMind等、Accept-Encodingを送っていないのにgzip圧縮で
                # 返すサーバーがある（2026-12-25実測）。そのままでは
                # XMLとして読めないため、gzipなら展開する。
                if body[:2] == b"\x1f\x8b":
                    body = gzip.decompress(body)
                return body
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


# --- 公式RSSが無いブログの一覧ページから記事を抽出する自前フィード生成 ---
# 情報源定義に source_type: "html_list" と parser 名を書くと、
# feed_url の一覧ページを取得して下記パーサーで記事化する。
# ページ構造が変わると抽出0件になり、情報源エラーとして表示される
# （前回分はアーカイブから表示補完されるため、静かに消えることはない）。

_ELICIT_CARD_RE = re.compile(
    r'<time datetime="(\d{4}-\d{2}-\d{2})T[^"]*">.*?</time>'
    r'(?:(?!</time>).)*?'
    r'<a[^>]+href="\./blog/([a-z0-9][a-z0-9\-]*)"[^>]*>(.*?)</a>',
    re.S,
)
_HEADING_RE = re.compile(r"<h[23][^>]*>(.*?)</h[23]>", re.S)


def _clean_html_text(raw: str) -> str:
    return html.unescape(_WS_RE.sub(" ", _TAG_RE.sub(" ", raw))).strip()


def parse_elicit_blog(feed_def: dict, body: bytes) -> list[dict]:
    """Elicit公式ブログ（Framer製）の一覧から記事を抽出する。

    カードは <time datetime="ISO"> の後に記事リンク（./blog/<slug>）が
    続く構造。タイトルはリンク内の見出し、抜粋はその後ろのテキスト。
    特集枠と一覧で重複するため slug で重複除去する。
    """
    text = body.decode("utf-8", "replace")
    items: dict[str, dict] = {}
    for date, slug, inner in _ELICIT_CARD_RE.findall(text):
        if slug in items:
            continue
        heading = _HEADING_RE.search(inner)
        title = _clean_html_text(heading.group(1)) if heading else ""
        rest = _clean_html_text(inner)
        excerpt = rest[len(title):].strip() if title and rest.startswith(title) else rest
        if not title:
            continue
        items[slug] = {
            "title": title,
            "link": f"https://elicit.com/blog/{slug}",
            "published": f"{date}T00:00:00Z",
            "excerpt": make_excerpt(excerpt),
            "source_id": feed_def["id"],
            "source_name": feed_def["name"],
            "category": feed_def["category"],
            "security": bool(feed_def.get("force_security"))
            or bool(SECURITY_PATTERN.search(f"{title} {excerpt}")),
        }
    return list(items.values())


_CONSENSUS_CARD_RE = re.compile(
    r'<a[^>]+href="\./([a-z0-9][a-z0-9\-]*)/"[^>]*>(.*?)</a>', re.S
)
_DATE_TEXT_RE = re.compile(
    r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* (\d{1,2}), (20\d\d)"
)
_MONTHS = {m: i + 1 for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
)}


def parse_consensus_blog(feed_def: dict, body: bytes) -> list[dict]:
    """Consensus公式ブログ（Framer製）の一覧から記事を抽出する。

    カードは ./<slug>/ へのリンクで、リンク内にカテゴリ・日付
    （Dec 9, 2026 形式）・見出しタイトル・抜粋が入る。
    一覧に載るのは最新8件程度で、特集枠と重複するため slug で除去する。
    """
    text = body.decode("utf-8", "replace")
    items: dict[str, dict] = {}
    for slug, inner in _CONSENSUS_CARD_RE.findall(text):
        if slug in items:
            continue
        heading = _HEADING_RE.search(inner)
        title = _clean_html_text(heading.group(1)) if heading else ""
        card_text = _clean_html_text(inner)
        date_match = _DATE_TEXT_RE.search(card_text)
        if not title or not date_match:
            continue
        month, day, year = date_match.groups()
        published = f"{year}-{_MONTHS[month]:02d}-{int(day):02d}T00:00:00Z"
        excerpt = card_text
        if title in excerpt:
            excerpt = excerpt.split(title, 1)[1].strip()
        excerpt = _DATE_TEXT_RE.sub("", excerpt).strip(" ·")
        items[slug] = {
            "title": title,
            "link": f"https://consensus.app/home/blog/{slug}/",
            "published": published,
            "excerpt": make_excerpt(excerpt),
            "source_id": feed_def["id"],
            "source_name": feed_def["name"],
            "category": feed_def["category"],
            "security": bool(feed_def.get("force_security"))
            or bool(SECURITY_PATTERN.search(f"{title} {excerpt}")),
        }
    return list(items.values())


_RSC_SEGMENT_RE = re.compile(r'self\.__next_f\.push\(\[1,(".*?")\]\)', re.S)


def parse_openevidence_news(feed_def: dict, body: bytes) -> list[dict]:
    """OpenEvidence公式ニュース（Next.js製）の一覧から記事を抽出する。

    一覧の記事データはRSCペイロード内の "articles" 配列
    （slug/title/description/dt_posted/visible）に94件分入っている。
    文字列リテラルをJSONとして復号してから配列を取り出す。
    """
    text = body.decode("utf-8", "replace")
    segments = []
    for match in _RSC_SEGMENT_RE.finditer(text):
        try:
            segments.append(json.loads(match.group(1)))
        except (ValueError, TypeError):
            continue
    joined = "".join(segments)
    marker = joined.find('"articles":[')
    if marker < 0:
        return []
    start = joined.find("[", marker)
    depth = 0
    in_string = False
    escaped = False
    articles = None
    for pos in range(start, len(joined)):
        char = joined[pos]
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                try:
                    articles = json.loads(joined[start:pos + 1])
                except ValueError:
                    return []
                break
    if not isinstance(articles, list):
        return []
    items = []
    for article in articles:
        if not isinstance(article, dict) or not article.get("visible", True):
            continue
        slug = (article.get("slug") or "").strip()
        title = _clean_html_text(article.get("title") or "")
        if not slug or not title:
            continue
        excerpt = make_excerpt(article.get("description") or "")
        items.append({
            "title": title,
            "link": f"https://www.openevidence.com/announcements/{slug}",
            "published": article.get("dt_posted") or None,
            "excerpt": excerpt,
            "source_id": feed_def["id"],
            "source_name": feed_def["name"],
            "category": feed_def["category"],
            "security": bool(feed_def.get("force_security"))
            or bool(SECURITY_PATTERN.search(f"{title} {excerpt}")),
        })
    return items


HTML_LIST_PARSERS = {
    "elicit_blog": parse_elicit_blog,
    "consensus_blog": parse_consensus_blog,
    "openevidence_news": parse_openevidence_news,
}


def sort_key(item: dict):
    # 日付降順。日付なし(None)は最後。
    return (item.get("published") is not None, item.get("published") or "")


class PreviousDataError(Exception):
    """前回公開JSONが取得できない・壊れている（アーカイブ切り捨て防止のため中止）。"""


def archive_filename(out_path: Path) -> str:
    """feed.json -> feed-archive.json、ai-feed.json -> ai-feed-archive.json。"""
    return f"{out_path.stem}-archive.json"


def _validate_previous(data, filename: str) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise PreviousDataError(f"{filename}: items を持つJSONオブジェクトではありません")
    for item in data["items"]:
        if not isinstance(item, dict) or not isinstance(item.get("link"), str) or not item["link"]:
            raise PreviousDataError(f"{filename}: link のない記事が含まれています")
    return data


def fetch_previous_json(base_url: str, filename: str) -> dict | None:
    """公開中の前回JSONを取得する。404（初回・未公開）だけ None を返す。

    それ以外の失敗（5xx、ネットワーク、JSON破損）は PreviousDataError。
    ここで黙って空から再開するとアーカイブが切り捨てられてしまうため、
    呼び出し側で収集を中止し、公開中の旧データをそのまま残す。
    base_url が空文字の場合は前回分なしとして扱う（ローカル検証用）。
    """
    if not base_url:
        return None
    url = urllib.parse.urljoin(base_url.rstrip("/") + "/", filename)
    try:
        body = fetch_feed(url)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise PreviousDataError(f"{filename}: HTTP {exc.code}") from exc
    except Exception as exc:
        # file:// のローカル検証では未存在が URLError になる。
        if url.startswith("file:") and isinstance(exc, urllib.error.URLError):
            return None
        raise PreviousDataError(f"{filename}: {type(exc).__name__}: {exc}") from exc
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception as exc:
        raise PreviousDataError(f"{filename}: JSONとして読めません ({exc})") from exc
    return _validate_previous(data, filename)


def merge_archive_items(
    previous_items: list[dict],
    current_items: list[dict],
    now_iso: str,
    previous_generated_at: str | None = None,
) -> tuple[list[dict], int]:
    """前回アーカイブ（＋前回表示分）と今回収集分を link でマージする。

    保持期間の上限は設けない（無期限）。既存記事は今回収集した内容で
    更新し、first_seen_at は保持、last_seen_at だけ進める。
    アーカイブ開始前からあった記事の first_seen_at は不明として None のまま。
    戻り値は (マージ済み記事リスト, 新規追加件数)。
    """
    merged: dict[str, dict] = {}
    for item in previous_items:
        entry = dict(item)
        entry.setdefault("first_seen_at", None)
        if not entry.get("last_seen_at"):
            entry["last_seen_at"] = previous_generated_at
        merged[entry["link"]] = entry

    added = 0
    for item in current_items:
        link = item["link"]
        if link in merged:
            entry = merged[link]
            first_seen_at = entry.get("first_seen_at")
            entry.update(item)
            entry["first_seen_at"] = first_seen_at
            entry["last_seen_at"] = now_iso
        else:
            entry = dict(item)
            entry["first_seen_at"] = now_iso
            entry["last_seen_at"] = now_iso
            merged[link] = entry
            added += 1

    items = sorted(merged.values(), key=sort_key, reverse=True)
    return items, added


def carry_over_failed_sources(
    sources: list[dict],
    current_items: list[dict],
    previous_items: list[dict],
    feed_defs: list[dict],
) -> list[dict]:
    """取得失敗した情報源の表示分を、前回分（アーカイブ内の最新分）で補う。

    sources の item_count は表示件数に合わせ、fetched_item_count と
    carried_over で「今回取れた件数」と区別できるようにする。
    """
    caps = {f["id"]: int(f.get("cap", 15)) for f in feed_defs}
    previous_by_source: dict[str, list[dict]] = {}
    for item in previous_items:
        previous_by_source.setdefault(item.get("source_id", ""), []).append(item)
    for items in previous_by_source.values():
        items.sort(key=sort_key, reverse=True)

    seen_links = {item["link"] for item in current_items}
    carried: list[dict] = []
    for source in sources:
        source["fetched_item_count"] = source["item_count"]
        source["carried_over"] = False
        if source["status"] != "error":
            continue
        cap = caps.get(source["id"], 15)
        taken = []
        for item in previous_by_source.get(source["id"], []):
            if len(taken) >= cap:
                break
            if item["link"] in seen_links:
                continue
            # アーカイブ専用フィールドは表示用JSONへ持ち込まない。
            taken.append(
                {k: v for k, v in item.items() if k not in ("first_seen_at", "last_seen_at")}
            )
            seen_links.add(item["link"])
        if taken:
            carried.extend(taken)
            source["item_count"] = len(taken)
            source["carried_over"] = True
            if source.get("error"):
                source["error"] = f"{source['error']}（前回取得分を表示中）"
    return carried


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

    if feed_def.get("source_type") == "html_list":
        parser = HTML_LIST_PARSERS.get(feed_def.get("parser", ""))
        if parser is None:
            status.update(status="error", error="自前フィード生成のパーサーが未定義です")
            return status, []
        items = parser(feed_def, body)
        if not items:
            status.update(
                status="error",
                error="一覧ページから記事を抽出できませんでした（ページ構造変更の可能性）",
            )
            return status, []
    else:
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


def collect_config(
    feeds_path: Path,
    out_path: Path,
    previous_base_url: str = DEFAULT_PREVIOUS_BASE_URL,
) -> int:
    """1つのfeeds定義を収集し、表示用JSONと無期限アーカイブJSONを書き出す。

    致命的エラー時のみ非0。前回アーカイブが取得できない・壊れている場合は
    アーカイブを切り捨てて上書きしないよう、収集前に中止する。
    """
    try:
        config = json.loads(feeds_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"feeds定義が読めません ({feeds_path}): {exc}", file=sys.stderr)
        return 1

    categories = config.get("categories", [])
    feed_defs = [f for f in config.get("feeds", []) if f.get("enabled", True)]
    archive_name = archive_filename(out_path)

    # 前回分を先に確保する。アーカイブ未公開（404）の初回は前回表示分を種にする。
    # 前回表示分も併せてマージ元に入れることで、アーカイブ側に欠けがあっても
    # 直近表示分までは毎回自己修復する。
    try:
        previous_archive = fetch_previous_json(previous_base_url, archive_name)
        try:
            previous_current = fetch_previous_json(previous_base_url, out_path.name)
        except PreviousDataError:
            if previous_archive is None:
                raise
            print(f"警告: 前回表示分 {out_path.name} が取得できません。"
                  "アーカイブのみで続行します", file=sys.stderr)
            previous_current = None
    except PreviousDataError as exc:
        print(f"前回データを取得できないため中止します（アーカイブ保護）: {exc}",
              file=sys.stderr)
        return 1

    previous_items: list[dict] = []
    previous_generated_at = None
    if previous_archive is not None:
        previous_items.extend(previous_archive["items"])
        previous_generated_at = previous_archive.get("generated_at")
    if previous_current is not None:
        previous_items.extend(previous_current["items"])
        if previous_generated_at is None:
            previous_generated_at = previous_current.get("generated_at")
    previous_count = len({item["link"] for item in previous_items})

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

    fresh_items = list(deduped)

    # 取得失敗した情報源は前回分で補い、表示から丸ごと消えないようにする。
    carried = carry_over_failed_sources(sources, deduped, previous_items, feed_defs)
    if carried:
        print(f"取得失敗情報源の前回分を {len(carried)} 件表示に補いました")
        deduped.extend(carried)

    deduped.sort(key=sort_key, reverse=True)
    generated_at = utcnow_iso()

    # 無期限アーカイブ: 前回分（アーカイブ＋表示分）と今回収集分をマージ。
    # 補った前回分は今回収集したわけではないため fresh_items だけを渡し、
    # last_seen_at が取得失敗時にも進んでしまわないようにする。
    archive_items, added_count = merge_archive_items(
        previous_items, fresh_items, generated_at, previous_generated_at
    )
    if len(archive_items) < previous_count:
        # マージの性質上あり得ないが、万一の切り捨てを公開前に止める。
        print(f"アーカイブ件数が前回より減るため中止します: "
              f"{previous_count} -> {len(archive_items)}", file=sys.stderr)
        return 1
    published_dates = [i["published"] for i in archive_items if i.get("published")]

    output = {
        "generated_at": generated_at,
        "categories": categories,
        "sources": sources,
        "items": deduped,
    }
    archive_output = {
        "generated_at": generated_at,
        "categories": categories,
        "sources": sources,
        "archive": {
            "retention": "unlimited",
            "item_count": len(archive_items),
            "previous_item_count": previous_count,
            "added_item_count": added_count,
            "oldest_published": min(published_dates) if published_dates else None,
            "newest_published": max(published_dates) if published_dates else None,
        },
        "items": archive_items,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    archive_path = out_path.parent / archive_name
    archive_path.write_text(
        json.dumps(archive_output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    ok_count = sum(1 for s in sources if s["status"] == "ok")
    security_count = sum(1 for i in deduped if i.get("security"))
    print(f"\nDone: {ok_count}/{len(sources)} sources ok, "
          f"{len(deduped)} items ({security_count} security) -> {out_path}")
    print(f"Archive: {previous_count} -> {len(archive_items)} items "
          f"(+{added_count} new, retention unlimited) -> {archive_path}")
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
    parser.add_argument(
        "--previous-base-url",
        default=DEFAULT_PREVIOUS_BASE_URL,
        help="公開中の前回JSON（アーカイブのマージ元）のベースURL。"
        "空文字で前回分なし（ローカル検証用）",
    )
    args = parser.parse_args()

    out_path = Path(args.output)
    result = collect_config(Path(args.feeds), out_path, args.previous_base_url)
    if result != 0:
        return result

    feeds_ai_path = Path(args.feeds_ai)
    if feeds_ai_path.exists():
        print(f"\nCollecting AI feeds from {feeds_ai_path}")
        return collect_config(
            feeds_ai_path, out_path.parent / "ai-feed.json", args.previous_base_url
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
