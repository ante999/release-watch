# release-watch

各コンソーシアム・上流プロジェクト（言語、フレームワーク、インフラ、DB、クラウド等）の
発表・リリース情報を RSS / Atom で集約し、JSON として公開するプロジェクト。

表示ページは四国ITコンサルタントのサイト側（`/release-watch/`）にあり、
ここで生成した `feed.json` を取得して表示する。AIサービス情報は
`feeds-ai.json` から分離した `ai-feed.json` を生成し、サイト側
`/ai-watch/` で表示する。脆弱性情報中心の
セキュリティ情報統合ポータルとは別窓で、「上流の発表・リリース予定と履歴」を
一元監視するためのもの。

表示は「タイトル + 短い抜粋（200文字程度）+ 元記事リンク」のみ。
本文全文は保持・再表示しない（著作権配慮）。

## 構成

| ファイル | 役割 |
|---|---|
| `feeds.json` | 発表ウォッチ情報源の定義（カテゴリ、フィードURL、上限など） |
| `feeds-ai.json` | AIサービス情報ウォッチ情報源の定義 |
| `collector.py` | フィード取得・正規化・JSON生成 |
| `requirements.txt` | Python依存（feedparser） |
| `.github/workflows/collect.yml` | 3時間ごとの定期収集と公開 |
| `public/index.html` | 公開先のトップに置く説明ページ |
| `public/feed.json` / `public/ai-feed.json` | 表示用生成物（情報源ごとの上限内の最新分。Git管理外） |
| `public/feed-archive.json` / `public/ai-feed-archive.json` | 無期限アーカイブ生成物（過去分をマージ蓄積。Git管理外） |
| `tests/test_collector_archive.py` | アーカイブのマージ・前回分保持の単体テスト |
| `tools/probe_feeds.py` | フィードURL候補の取得・パース検証用ツール |

## 情報源の追加・削除

`feeds.json` または `feeds-ai.json` の `feeds` 配列を編集する。各要素のフィールドは次のとおり。

| フィールド | 必須 | 説明 |
|---|---|---|
| `id` | ○ | 一意な識別子（英小文字とハイフン） |
| `name` | ○ | 表示名 |
| `category` | ○ | `categories` に定義したカテゴリID |
| `feed_url` | ○ | RSS / Atom フィードのURL |
| `site_url` | ○ | 公式サイトのURL（表示ページからリンク） |
| `cap` | ○ | 最大取得件数（発信量の多い情報源は小さくする） |
| `enabled` | ○ | `false` で収集対象から外す |
| `exclude_pattern` | - | タイトルに対する除外正規表現（例: Next.js の `canary`）。全件除外になる場合は自動で無効化される |
| `force_security` | - | `true` で全記事をセキュリティ関連として扱う（AWSセキュリティ速報など） |
| `note` | - | 代替フィードを採用した理由などのメモ |

新しい情報源は、追加前に必ず取得・パースできることを検証すること。
候補URLの検証には `tools/probe_feeds.py` が使える（候補を書き換えて実行）。

削除は要素を消すか、`enabled: false` にする。

## ローカル実行

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python collector.py
# -> public/feed.json / public/ai-feed.json と各アーカイブJSONが生成される
```

オプション: `--feeds <path>`（定義ファイル）、`--feeds-ai <path>`（AI定義ファイル。存在する場合のみ同じ出力フォルダへ `ai-feed.json` も生成）、`--output <path>`（出力先）、`--previous-base-url <url>`（公開中の前回JSONのベースURL。空文字で前回分なし、ローカル検証用）。

取得に失敗した情報源があっても全体は止まらず、`sources[].status` に
`error` と理由が記録され、その情報源の表示分は前回分で補われる
（`sources[].carried_over: true`、`fetched_item_count` は今回取得件数）。
終了コードが非0になるのは定義ファイルが読めない場合と、前回アーカイブが
取得できない・壊れている場合（アーカイブを切り捨てて上書きしないため
収集を中止し、公開中の旧データを残す）のみ。

## 無期限アーカイブ

表示用JSONは情報源ごとの上限（`cap`）で切った最新分だけを含むため、
上限から押し出された記事はそのままでは表示・検索から消える。
これを防ぐため、収集のたびに公開中の前回アーカイブと前回表示用JSON、
今回収集分を `link` で重複除去してマージし、
`feed-archive.json` / `ai-feed-archive.json` として公開する。
保持期間の上限は設けない（無期限）。初回は前回表示用JSONを種として開始する。

アーカイブJSONは表示用と同じ構造に `archive` メタ情報
（`retention: "unlimited"`、総件数、前回件数、新規追加件数、最古・最新記事日付）
を加えたもので、各記事には `first_seen_at`（アーカイブで初めて観測した時刻。
アーカイブ開始前からあった記事は不明として `null`）と
`last_seen_at`（最後に収集で確認した時刻）が付く。
表示ページは当面表示用JSONだけを読む。過去分検索はアーカイブJSONを
検索時に読み込む形で後段追加する。

## JSONスキーマ

```jsonc
{
  "generated_at": "2026-12-18T02:23:03Z",   // 生成時刻 (ISO8601 UTC)
  "categories": [
    { "id": "language", "label": "言語・ランタイム" }
  ],
  "sources": [
    {
      "id": "php",
      "name": "PHP",
      "category": "language",
      "feed_url": "https://www.php.net/feed.atom",
      "site_url": "https://www.php.net/",
      "status": "ok",                        // ok | error（フィード死活）
      "last_fetched": "2026-12-18T02:22:10Z",
      "item_count": 15,
      "error": null                          // 失敗時の理由
    }
  ],
  "items": [
    {
      "title": "記事タイトル",
      "link": "https://example.com/article", // 元記事URL
      "published": "2026-12-17T14:00:00Z",   // ISO8601 UTC。不明な場合は null
      "excerpt": "HTML除去済みの抜粋（200文字程度）",
      "source_id": "php",
      "source_name": "PHP",
      "category": "language",
      "security": true                       // セキュリティ関連判定
    }
  ]
}
```

- `items` は `link` で重複除去済み、日付降順（日付なしは最後）。
- `sources[].item_count` は表示件数、`fetched_item_count` は今回取得件数。
  取得失敗を前回分で補った場合は `carried_over: true`。
- `security` は title + excerpt へのキーワード判定
  （security / CVE-xxxx / vulnerability / 脆弱性 / セキュリティ / patch / パッチ）。
  `force_security: true` の情報源は全件 `true`。

## 公開方式

前提は **公開リポジトリ + GitHub Pages**。

- `.github/workflows/collect.yml` が3時間ごと（毎時17分基準で `17 */3 * * *`）と
  手動実行で collector を回し、`public/` を Pages へデプロイする。
- 事前にリポジトリの Settings > Pages で Source を **GitHub Actions** にしておくこと。
- 公開URLは `https://ante999.github.io/release-watch/feed.json` と `https://ante999.github.io/release-watch/ai-feed.json`、
  アーカイブは同フォルダの `feed-archive.json` と `ai-feed-archive.json`。
  表示ページ側の取得URL定数はこの値を指す。

リポジトリを非公開にする場合は GitHub Pages が使えない。その場合は
workflow の公開ステップ（upload-pages-artifact / deploy-pages）を
Cloudflare R2 へのアップロード等に差し替える。collector 自体は
公開方式に依存しない。表示ページ側は取得URL定数の差し替えと、
サイトの CSP（`connect-src`）への取得先ドメイン追加が必要になる。

## 注意

- フィード取得時は User-Agent を明示し、情報源間に間隔を空けている。
  取得頻度を上げる場合は各情報源への負荷に配慮すること。
- フィードは移転・停止することがある。表示ページの情報源一覧で
  `status: error` の情報源を確認し、`feeds.json` を追随させること。
