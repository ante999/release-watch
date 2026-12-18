#!/usr/bin/env python3
"""Probe candidate feed URLs: fetch + parse check. For initial verification only."""
import sys
import urllib.request
import urllib.error
import feedparser

UA = "release-watch-probe/0.1 (+https://it2.tokushima.jp/release-watch/)"
TIMEOUT = 20

# id -> list of candidate URLs (first that parses with items wins)
CANDIDATES = {
    # 言語
    "php": ["https://www.php.net/feed.atom", "https://www.php.net/releases/feed.atom"],
    "ruby": ["https://www.ruby-lang.org/en/feeds/news.rss"],
    "rust": ["https://blog.rust-lang.org/feed.xml"],
    "go": ["https://go.dev/blog/feed.atom", "https://blog.golang.org/feed.atom"],
    "perl": ["https://www.perl.org/rss/perl.rss", "https://blogs.perl.org/atom.xml"],
    "nodejs": ["https://nodejs.org/en/feed/blog.xml"],
    # フレームワーク・CMS・EC
    "wordpress": ["https://wordpress.org/news/feed/"],
    "nextjs": ["https://github.com/vercel/next.js/releases.atom"],
    "astro": ["https://astro.build/rss.xml", "https://github.com/withastro/astro/releases.atom"],
    "cakephp": ["https://github.com/cakephp/cakephp/releases.atom"],
    "ec-cube": ["https://www.ec-cube.net/feed/", "https://github.com/EC-CUBE/ec-cube/releases.atom"],
    # インフラ・OS・ツール
    "centos": ["https://blog.centos.org/feed/"],
    "docker": ["https://www.docker.com/blog/feed/"],
    "jenkins": ["https://www.jenkins.io/rss.xml", "https://www.jenkins.io/blog/rss.xml"],
    "winscp": ["https://winscp.net/eng/rss.php", "https://github.com/winscp/winscp/releases.atom"],
    "nginx": ["https://www.nginx.com/blog/feed/", "https://github.com/nginx/nginx/releases.atom"],
    "apache-httpd": ["https://github.com/apache/httpd/releases.atom"],
    # DB
    "mysql": ["https://blogs.oracle.com/mysql/rss"],
    "mariadb": ["https://mariadb.org/feed/"],
    # クラウド・プラットフォーム
    "aws-security": ["https://aws.amazon.com/security/security-bulletins/rss/feed/"],
    "aws-whats-new": ["https://aws.amazon.com/about-aws/whats-new/recent/feed/"],
    "cloudflare": ["https://blog.cloudflare.com/rss/"],
    "cloudflare-changelog": ["https://developers.cloudflare.com/changelog/rss.xml"],
    "google-developers": ["https://developers.googleblog.com/feeds/posts/default"],
    "google-security": ["https://security.googleblog.com/feeds/posts/default"],
    "meta-engineering": ["https://engineering.fb.com/feed/"],
    "meta-developers": ["https://developers.facebook.com/blog/feed/"],
}


def probe(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            status = resp.status
            ctype = resp.headers.get("Content-Type", "")
            final_url = resp.geturl()
            body = resp.read()
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    parsed = feedparser.parse(body)
    n = len(parsed.entries)
    bozo = parsed.bozo
    latest = ""
    if n:
        e0 = parsed.entries[0]
        latest = (getattr(e0, "title", "") or "")[:60]
        date = getattr(e0, "published", "") or getattr(e0, "updated", "")
        latest = f"{date} | {latest}"
    return {
        "ok": n > 0,
        "status": status,
        "ctype": ctype,
        "final_url": final_url,
        "items": n,
        "bozo": bool(bozo),
        "latest": latest,
        "error": "" if n > 0 else "parsed 0 items",
    }


def main():
    only = sys.argv[1:] or None
    for sid, urls in CANDIDATES.items():
        if only and sid not in only:
            continue
        print(f"== {sid}")
        for url in urls:
            r = probe(url)
            if r["ok"]:
                redir = f" -> {r['final_url']}" if r["final_url"] != url else ""
                print(f"   OK  {url}{redir}  items={r['items']} bozo={r['bozo']} ctype={r['ctype']}")
                print(f"       latest: {r['latest']}")
                break
            else:
                print(f"   NG  {url}  {r['error']}")
        else:
            print(f"   ** ALL FAILED for {sid}")


if __name__ == "__main__":
    main()
