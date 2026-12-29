"""
Morning News Bot
- Tavily で特定サイトからニュース収集
- Groq でまとめ生成
- posted_urls.json で重複チェック
- ガンプラ情報は再販カレンダーページを直接取得
- Discord Webhook に投稿
- ガンプラ再販予定を Discord イベントに登録（重複チェックあり）
"""

import os
import json
import subprocess
import datetime
import requests
import yaml
from groq import Groq

# ── 設定読み込み ──────────────────────────────────────
with open("config.yml", "r", encoding="utf-8") as f:
    config = yaml.safe_load(f)

GROQ_API_KEY         = os.environ["GROQ_API_KEY"]
TAVILY_API_KEY       = os.environ["TAVILY_API_KEY"]
DISCORD_NEWS_URL     = os.environ["DISCORD_WEBHOOK_NEWS"]
DISCORD_GUNPLA_URL   = os.environ["DISCORD_WEBHOOK_GUNPLA"]
DISCORD_BOT_TOKEN    = os.environ["DISCORD_BOT_TOKEN"]
DISCORD_GUILD_ID     = os.environ["DISCORD_GUILD_ID"]

# JST で今日の日付を取得
JST = datetime.timezone(datetime.timedelta(hours=9))
today     = datetime.datetime.now(JST).date()
today_str = today.strftime("%Y年%m月%d日")

# ── Groq クライアント ─────────────────────────────────
client = Groq(api_key=GROQ_API_KEY)

# ── posted_urls.json 管理 ─────────────────────────────
POSTED_URLS_FILE = "posted_urls.json"
URL_EXPIRE_DAYS  = 7

def load_posted_urls() -> dict:
    if os.path.exists(POSTED_URLS_FILE):
        with open(POSTED_URLS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"urls": []}

def save_posted_urls(data: dict) -> None:
    with open(POSTED_URLS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    try:
        subprocess.run(["git", "config", "user.email", "bot@morning-news-bot"], check=True)
        subprocess.run(["git", "config", "user.name", "Morning News Bot"], check=True)
        subprocess.run(["git", "add", POSTED_URLS_FILE], check=True)
        subprocess.run(["git", "commit", "-m", f"Update posted_urls [{today_str}]"], check=True)
        subprocess.run(["git", "push"], check=True)
        print("✅ posted_urls.json をコミット")
    except subprocess.CalledProcessError as e:
        print(f"  ⚠️ コミット失敗: {e}")

def cleanup_old_urls(data: dict) -> dict:
    cutoff = today - datetime.timedelta(days=URL_EXPIRE_DAYS)
    data["urls"] = [
        u for u in data["urls"]
        if datetime.date.fromisoformat(u["posted_at"]) > cutoff
    ]
    return data

def is_posted(url: str, data: dict) -> bool:
    return any(u["url"] == url for u in data["urls"])

def add_posted_url(url: str, data: dict) -> dict:
    data["urls"].append({"url": url, "posted_at": today.isoformat()})
    return data


def search_from_sites(query: str, sites: list, max_results: int = 5, days: int = 7) -> list:
    all_results = []
    for site in sites:
        try:
            resp = requests.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": TAVILY_API_KEY,
                    "query": query,
                    "search_depth": "advanced",
                    "topic": "news",
                    "max_results": max_results,
                    "include_domains": [site],
                    "days": days,
                },
                timeout=15,
            )
            resp.raise_for_status()
            for r in resp.json().get("results", []):
                title   = r.get('title', '')
                content = r.get('content', '')
                url     = r.get('url', '')
                if not title or not content:
                    continue
                if url.rstrip('/') in [f"https://{site}", f"http://{site}"]:
                    continue
                skip_keywords = ["リニューアル", "サイトマップ", "プライバシーポリシー", "について |", "ランキング30", "の記事一覧", "ニュースリリース", "archive"]
                if any(kw in title for kw in skip_keywords):
                    continue
                skip_url_keywords = ["/archive/", "/newsrelease/", "/ranking/"]
                if any(kw in url for kw in skip_url_keywords):
                    continue
                all_results.append({"title": title, "url": url, "content": content})
        except Exception as e:
            print(f"  検索エラー ({site}): {type(e).__name__}: {e}")
    return all_results


def ask_groq(prompt: str) -> str:
    response = client.chat.completions.create(
        model=config.get("groq_model", "openai/gpt-oss-20b"),
        messages=[{"role": "user", "content": prompt}],
        temperature=0.4,
    )
    return response.choices[0].message.content.strip()


def post_discord(webhook_url: str, content: str) -> None:
    chunks = [content[i:i+1900] for i in range(0, len(content), 1900)]
    for chunk in chunks:
        resp = requests.post(webhook_url, json={"content": chunk}, timeout=10)
        resp.raise_for_status()


# ── ニュースまとめ生成 ────────────────────────────────
def build_news_message(posted_data: dict) -> tuple:
    categories = config["news_categories"]
    sections = []

    for cat in categories:
        print(f"  検索中: {cat['name']}")
        results = search_from_sites(
            cat["query"] + f" {today.year}年{today.month}月",
            cat["sites"],
            max_results=5,
            days=7,
        )
        new_results = [r for r in results if not is_posted(r["url"], posted_data)]
        if not new_results:
            print(f"  {cat['name']}: 新規記事なし、既存記事から選択")
            new_results = results

        raw = "\n".join(
            f"・{r['title']}（{r['url']}）\n  {r['content'][:200]}"
            for r in new_results[:6]
        ) or "検索結果なし"

        prompt = (
            f"以下の検索結果をもとに、「{cat['name']}」の最新ニュースを日本語で3件にまとめてください。\n\n"
            f"【検索結果】\n{raw}\n\n"
            f"## 出力フォーマット（このフォーマットのみ出力）\n"
            f"{cat['emoji']} {cat['name']}\n"
            f"① 日本語タイトル\n　概要を日本語で1〜2文。\n　🔗 記事のURL\n\n"
            f"② 日本語タイトル\n　概要を日本語で1〜2文。\n　🔗 記事のURL\n\n"
            f"③ 日本語タイトル\n　概要を日本語で1〜2文。\n　🔗 記事のURL\n\n"
            f"## 注意事項\n"
            f"- タイトルと概要は必ず自然な日本語で書くこと\n"
            f"- 検索結果にある具体的な情報のみ使う\n"
            f"- URLは検索結果に含まれているものをそのまま使うこと\n"
            f"- サイトの紹介・説明文は絶対に使わないこと\n"
            f"- 3件見つからない場合は見つかった件数だけ書く\n"
            f"- 余計な前置き・後書き不要"
        )
        sections.append(ask_groq(prompt))
        for r in new_results[:3]:
            posted_data = add_posted_url(r["url"], posted_data)

    return "\n\n".join(sections), posted_data


# ── ガンプラ情報生成 ──────────────────────────────────
def find_calendar_urls() -> list:
    """再販カレンダーページのURLを取得（既知パターンの直接URL＋Tavily検索）"""
    cat = config["gunpla_categories"][0]
    month_en = ["", "january", "february", "march", "april", "may", "june",
                "july", "august", "september", "october", "november", "december"][today.month]
    urls = []
    # 既知のURLパターンを直接組み立て（検索のブレに依存しない）
    for tpl in config.get("gunpla_url_templates", []):
        urls.append(tpl.format(year=today.year, month_en=month_en))
    # Tavily検索で補完
    query = f"ガンプラ 再販 カレンダー {today.year}年{today.month}月"
    for site in cat["sites"]:
        try:
            resp = requests.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": TAVILY_API_KEY,
                    "query": query,
                    "search_depth": "basic",
                    "max_results": 3,
                    "include_domains": [site],
                },
                timeout=15,
            )
            resp.raise_for_status()
            for r in resp.json().get("results", []):
                url = r.get("url", "")
                title = r.get("title", "")
                # 今年のカレンダー・再販情報ページっぽいものだけ
                if url and (str(today.year) in url or str(today.year) in title):
                    if url not in urls:
                        urls.append(url)
        except Exception as e:
            print(f"  カレンダーURL検索エラー ({site}): {type(e).__name__}: {e}")
    return urls[:6]


def clean_text(text: str) -> str:
    """Markdownのリンク・画像・URLエンコードのゴミを除去してテキストを軽量化"""
    import re
    # 画像記法を削除
    text = re.sub(r'!\[[^\]]*\]\([^)]*\)', '', text)
    # リンク記法はテキスト部分だけ残す
    text = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', text)
    # 生URLを削除
    text = re.sub(r'https?://\S+', '', text)
    # URLエンコード文字列（%XX の連続）を削除
    text = re.sub(r'(?:%[0-9A-Fa-f]{2}){3,}', '', text)
    # 連続する空白・改行を圧縮
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def extract_toc(text: str) -> str:
    """目次（日付ごとの商品リスト）部分だけを抽出。なければ空文字"""
    lines = text.split("\n")
    toc_lines = []
    in_toc = False
    for line in lines:
        stripped = line.strip()
        if not in_toc:
            if stripped == "目次" or stripped.startswith("目次"):
                in_toc = True
            continue
        # 目次終了判定: 本文見出し（## ）が来たら終わり
        if stripped.startswith("## "):
            break
        toc_lines.append(line)
    return "\n".join(toc_lines).strip()


def _tavily_extract(urls: list, depth: str) -> dict:
    """Tavily extract APIを1回呼び、{URL: 本文} を返す。失敗URLは理由をログに出す"""
    pages = {}
    try:
        resp = requests.post(
            "https://api.tavily.com/extract",
            json={
                "api_key": TAVILY_API_KEY,
                "urls": urls,
                "extract_depth": depth,
            },
            timeout=60,
        )
        resp.raise_for_status()
        data = resp.json()
        for r in data.get("results", []):
            cleaned = clean_text(r.get("raw_content") or "")
            if cleaned:
                pages[r.get("url", "")] = cleaned
        for f in data.get("failed_results", []):
            print(f"  ⚠️ 取得失敗({depth}): {f.get('url', '')} / {f.get('error', '')}")
    except Exception as e:
        print(f"  ページ取得エラー({depth}): {type(e).__name__}: {e}")
    return pages


def extract_pages(urls: list) -> str:
    """ページ本文を取得（クリーニング済み全文）。取れなかったURLはadvancedで再取得"""
    if not urls:
        return ""
    pages = _tavily_extract(urls, "basic")
    got = {u.rstrip("/") for u in pages}
    missing = [u for u in urls if u.rstrip("/") not in got]
    if missing:
        print(f"  再取得: {missing}")
        pages.update(_tavily_extract(missing, "advanced"))
    for url, text in pages.items():
        print(f"  取得: {url} (クリーニング後 {len(text)}文字)")
    combined = "\n\n".join(f"【{url}】\n{text}" for url, text in pages.items())
    print(f"  合計テキスト: {len(combined)}文字")
    return combined


def get_gunpla_raw() -> str:
    """ガンプラ情報の検索結果テキストを取得（カレンダー直取得→検索フォールバック）"""
    urls = find_calendar_urls()
    print(f"  カレンダーページ: {urls}")
    raw = extract_pages(urls)
    if raw:
        return raw
    # フォールバック: 従来の検索方式
    cat = config["gunpla_categories"][0]
    results = search_from_sites(
        cat["query"] + f" {today.year}年{today.month}月",
        cat["sites"],
        max_results=3,
        days=30,
    )
    return "\n".join(
        f"・{r['title']}（{r['url']}）\n  {r['content'][:200]}"
        for r in results
    ) or "検索結果なし"


import re as _re

def parse_table_rows(text: str) -> list:
    """予備サイトの表（| 画像 | 商品名 | 価格 | 12/03(木) |）を日付見出し形式の行に変換"""
    row_date = _re.compile(r'^(\d{1,2})/(\d{1,2})\s*[（(](.)[)）]')
    lines = []
    for line in text.split("\n"):
        if not line.strip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        idx = next((i for i, c in enumerate(cells) if row_date.match(c)), None)
        if idx is None or idx < 2:
            continue
        m = row_date.match(cells[idx])
        raw_name = cells[idx - 2]
        kind = "新作" if "新発売" in raw_name else "再販"
        name = _re.sub(r'\[PR\].*$|PR\s*DMM.*$|<br\s*/?>|【新発売】', '', raw_name).strip()
        if name:
            lines.append(f"## {int(m.group(1))}月{int(m.group(2))}日（{m.group(3)}）{kind}")
            lines.append(f"### {name}")
    return lines


def parse_gunpla_schedule(text: str) -> list:
    """本命サイトの見出しをパースし、0件なら予備サイトの表から拾う"""
    result = _parse_headings(text)
    if result or _re.search(r'^\s*##\s*\d+月\d+日（', text, _re.M):
        return result  # 本命ページは取れている（残り予定が0件なだけの場合も含む）
    print("  ⚠️ 本命カレンダーから取れず、予備サイトの表を使用")
    return _parse_headings("\n".join(parse_table_rows(text)))


def _parse_headings(text: str) -> list:
    """本文/目次から (月, 日, 曜日, 種別, [商品]) を抽出"""
    grades = config.get("gunpla_grades", ["HG", "RG", "MG", "RE/100", "MGSD", "FULL MECHANICS", "EG", "ENTRY GRADE", "PG"])
    # 日付見出し: 「1. 7月6日（月）〜再販予測リスト」(目次) or 「## 7月6日（月）〜」(本文)
    date_re = _re.compile(r'^\s*(?:\d+\.|#{2,4})\s*(\d+)月(\d+)日（(.)）.*?(新作|再販)')
    h2_re   = _re.compile(r'^\s*##\s')          # 日付以外のh2見出し（セクション終了）
    h3_re   = _re.compile(r'^\s*###\s*(.+)$')   # 本文の商品見出し
    num_re  = _re.compile(r'^\s*\d+\.\s*(.+)$') # 目次の商品行
    sections = []
    current = None
    for line in text.split("\n"):
        # ページ境界（【https://...】）でセクションをリセット
        if line.strip().startswith("【http"):
            current = None
            continue
        m = date_re.match(line)
        if m:
            current = {
                "month": int(m.group(1)),
                "day": int(m.group(2)),
                "weekday": m.group(3),
                "kind": m.group(4),
                "items": [],
            }
            sections.append(current)
            continue
        # 商品見出し（###）を先にチェック
        m = h3_re.match(line)
        if m is None:
            # 日付にマッチしないh2見出し → セクション終了（ランキング等の混入防止）
            if h2_re.match(line):
                current = None
                continue
            if current is None:
                continue
            m = num_re.match(line)
            if m is None:
                continue
        if current is None:
            continue
        candidate = m.group(1).strip()
        # 日付っぽい行がフォーマット違いで来たらセクションを閉じる（誤混入防止）
        if _re.match(r'^\d+月\d+日', candidate):
            current = None
            continue
        display = _re.sub(r'※.*$', '', candidate).strip().strip('*').strip()
        display = _re.sub(r'【([^】]*)】', lambda m2: f" [{m2.group(1)}]", display).strip()
        key = _re.sub(r'\[[^\]]*\]', '', _re.sub(r'【[^】]*】', '', candidate)).strip()
        key = _re.sub(r'※.*$', '', key).strip().strip('*').strip()
        # グレードで絞り込み（前方一致）
        if any(display.startswith(g) for g in grades):
            if key not in current.setdefault("_keys", set()):
                current["_keys"].add(key)
                current["items"].append(display)
    # 同じ (月, 日, 種別) をマージして重複除去（注釈違いも同一商品として扱う）
    def _item_key(n):
        return _re.sub(r'\[[^\]]*\]', '', n).strip()
    merged = {}
    order = []
    for s in sections:
        key = (s["month"], s["day"], s["kind"])
        if key not in merged:
            merged[key] = s
            merged[key]["_keys"] = {_item_key(n) for n in s["items"]}
            order.append(key)
        else:
            for n in s["items"]:
                ik = _item_key(n)
                if ik not in merged[key]["_keys"]:
                    merged[key]["_keys"].add(ik)
                    merged[key]["items"].append(n)
    # 今日以降・商品ありのみ
    result = []
    for key in order:
        s = merged[key]
        try:
            d = datetime.date(today.year, s["month"], s["day"])
        except ValueError:
            continue
        if d >= today and s["items"]:
            s["date"] = d
            result.append(s)
    result.sort(key=lambda s: (s["date"], s["kind"]))
    for s in result:
        print(f"  パース: {s['month']}月{s['day']}日 {s['kind']} {len(s['items'])}件")
    return result


def format_gunpla_schedule(sections: list) -> str:
    """パース結果を投稿用テキストに整形"""
    new_parts, resale_parts = [], []
    for s in sections:
        block = f"📅 {s['month']}月{s['day']}日（{s['weekday']}）\n" + "\n".join(f"・{n}" for n in s["items"])
        if s["kind"] == "新作":
            new_parts.append(block)
        else:
            resale_parts.append(block)
    out = []
    out.append("🆕 新作発売予定\n" + ("\n\n".join(new_parts) if new_parts else "現時点で情報なし"))
    out.append("🔄 再販予定\n" + ("\n\n".join(resale_parts) if resale_parts else "現時点で情報なし"))
    return "\n\n".join(out)


def build_gunpla_message(raw: str) -> str:
    raw = raw[:7000]  # Groq TPM制限対策（1分8000トークン）
    prompt = (
        f"以下のページ内容をもとに、ガンプラの新作・再販予定を日本語でまとめてください。\n"
        f"今日は{today_str}です。今日以降の予定だけを対象にしてください。\n\n"
        f"【ページ内容】\n{raw}\n\n"
        f"## 出力フォーマット（このフォーマットのみ出力・日付ごとにグループ化）\n"
        f"🆕 新作発売予定\n"
        f"📅 7月X日（曜日）\n"
        f"・商品名\n"
        f"・商品名\n\n"
        f"🔄 再販予定\n"
        f"📅 7月X日（曜日）\n"
        f"・商品名\n"
        f"・商品名\n\n"
        f"📅 7月Y日（曜日）\n"
        f"・商品名\n\n"
        f"## 注意事項\n"
        f"- ページ内容にある日付と商品名をすべて使い、省略しないこと\n"
        f"- 日付は昇順に並べること\n"
        f"- 今日より前の日付は除外\n"
        f"- ガンプラ・30MM・30MS等のロボット系プラモを優先し、ポケモン・ケロロ等は省いてよい\n"
        f"- 情報がない場合は「現時点で情報なし」\n"
        f"- 余計な前置き・後書き不要"
    )
    return ask_groq(prompt)


def build_gunpla_events_json(raw: str) -> str:
    raw = raw[:7000]  # Groq TPM制限対策（1分8000トークン）
    prompt = (
        f"以下のページ内容から、ガンプラの再販・新作発売予定をJSON形式で返してください。\n"
        f"今日は{today_str}です。\n\n"
        f"【ページ内容】\n{raw}\n\n"
        f"## 出力フォーマット（JSONのみ・余計な文字不要）\n"
        f'[\n  {{\n    "name": "商品名",\n    "date": "YYYY-MM-DD",\n    "description": "概要1〜2文"\n  }}\n]\n\n'
        f"- 発売日・再販日が明確なものだけ含める\n"
        f"- 今日より前の日付は除外\n"
        f"- 日付不明は除外\n"
        f"- 最大10件\n"
        f"- JSONのみ返すこと"
    )
    return ask_groq(prompt)


# ── Discord 既存イベント取得 ──────────────────────────
def get_existing_events() -> set:
    try:
        resp = requests.get(
            f"https://discord.com/api/v10/guilds/{DISCORD_GUILD_ID}/scheduled-events",
            headers={"Authorization": f"Bot {DISCORD_BOT_TOKEN}"},
            timeout=10,
        )
        resp.raise_for_status()
        return {e.get("name", "") for e in resp.json()}
    except Exception as e:
        print(f"  ⚠️ 既存イベント取得失敗: {e}")
        return set()


# ── Discord イベント作成 ──────────────────────────────
def create_discord_event(name: str, date_str: str, description: str, existing: set) -> bool:
    event_name = f"🔧 {name}"
    if event_name in existing:
        print(f"  スキップ（重複）: {name}")
        return False
    try:
        if not _re.match(r'^\d{4}-\d{2}-\d{2}$', date_str):
            print(f"  スキップ（日付不正: {date_str}）: {name}")
            return False
        event_date = datetime.date.fromisoformat(date_str)
        if event_date < today:
            print(f"  スキップ（過去日付）: {name}")
            return False

        start_dt = datetime.datetime(
            event_date.year, event_date.month, event_date.day,
            1, 0, 0, tzinfo=datetime.timezone.utc
        )
        end_dt = start_dt + datetime.timedelta(hours=1)

        resp = requests.post(
            f"https://discord.com/api/v10/guilds/{DISCORD_GUILD_ID}/scheduled-events",
            headers={"Authorization": f"Bot {DISCORD_BOT_TOKEN}", "Content-Type": "application/json"},
            json={
                "name": event_name,
                "description": description,
                "scheduled_start_time": start_dt.isoformat(),
                "scheduled_end_time": end_dt.isoformat(),
                "privacy_level": 2,
                "entity_type": 3,
                "entity_metadata": {"location": "バンダイホビーサイト"},
            },
            timeout=10,
        )
        if resp.status_code == 200:
            print(f"  ✅ イベント作成: {name}")
            return True
        else:
            print(f"  ⚠️ スキップ: {name} ({resp.status_code})")
            return False
    except Exception as e:
        print(f"  ❌ イベント作成失敗: {name} / {e}")
        return False


def register_gunpla_events(raw: str) -> int:
    existing = get_existing_events()
    print(f"  既存イベント数: {len(existing)}")
    events_json = build_gunpla_events_json(raw)
    clean = events_json.replace("```json", "").replace("```", "").strip()
    try:
        items = json.loads(clean)
    except json.JSONDecodeError as e:
        print(f"  ❌ JSONパース失敗: {e}")
        return 0
    count = 0
    for item in items:
        name = item.get("name", "")
        date_str = item.get("date", "")
        description = item.get("description", "")
        if name and date_str:
            if create_discord_event(name, date_str, description, existing):
                count += 1
    return count


def register_gunpla_events_from_schedule(sections: list) -> int:
    """パース結果から日付ごとに1イベント登録"""
    existing = get_existing_events()
    print(f"  既存イベント数: {len(existing)}")
    count = 0
    for s in sections:
        name = f"{s['month']}月{s['day']}日 ガンプラ{s['kind']}予測"
        description = "\n".join(f"・{n}" for n in s["items"])[:950]
        if create_discord_event(name, s["date"].isoformat(), description, existing):
            count += 1
    return count


# ── メイン ────────────────────────────────────────────
def run_news():
    print("📰 ニュースまとめ生成中...")
    posted_data = load_posted_urls()
    posted_data = cleanup_old_urls(posted_data)
    news_body, posted_data = build_news_message(posted_data)
    news_message = f"# 📰 朝のニュースまとめ｜{today_str}\n\n{news_body}"
    post_discord(DISCORD_NEWS_URL, news_message)
    print("✅ ニュース投稿完了")
    save_posted_urls(posted_data)


def run_gunpla():
    print("🔧 ガンプラ情報生成中...")
    raw = get_gunpla_raw()
    sections = parse_gunpla_schedule(raw)
    print(f"  パース結果: {len(sections)}日分")

    # 上期(1〜15日) / 下期(16日〜月末) で範囲を絞る
    if today.day <= 15:
        half = "上期"
        end = datetime.date(today.year, today.month, 15)
    else:
        half = "下期"
        next_month = datetime.date(today.year + (today.month // 12), (today.month % 12) + 1, 1)
        end = next_month - datetime.timedelta(days=1)
    sections = [s for s in sections if s["date"] <= end]
    print(f"  {half}範囲（〜{end.month}月{end.day}日）: {len(sections)}日分")

    title = f"# 📅 月次再販情報（{today.month}月{half}）｜{today_str}"

    if sections:
        # パース成功: LLMを使わず正確なリストを投稿
        gunpla_body = format_gunpla_schedule(sections)
        post_discord(DISCORD_GUNPLA_URL, f"{title}\n\n{gunpla_body}")
        print("✅ ガンプラ投稿完了")
        print("📅 ガンプラ再販イベント登録中...")
        count = register_gunpla_events_from_schedule(sections)
    else:
        # フォールバック: 従来のGroq要約
        try:
            gunpla_body = build_gunpla_message(raw)
        except Exception as e:
            print(f"  ❌ Groq要約失敗: {type(e).__name__}: {e}")
            post_discord(DISCORD_GUNPLA_URL, f"{title}\n\n⚠️ 再販カレンダーを取得できませんでした。サイトを直接確認してください。")
            return
        post_discord(DISCORD_GUNPLA_URL, f"{title}\n\n{gunpla_body}")
        print("✅ ガンプラ投稿完了")
        print("📅 ガンプラ再販イベント登録中...")
        try:
            count = register_gunpla_events(raw)
        except Exception as e:
            print(f"  ❌ イベント登録失敗: {type(e).__name__}: {e}")
            count = 0
    print(f"✅ イベント登録完了（{count}件）")


def run_gunpla_today():
    """当日再販・新作があればガンプラチャンネルに投稿（なければ何もしない）"""
    print("🔧 当日ガンプラチェック中...")
    try:
        raw = get_gunpla_raw()
        sections = [s for s in parse_gunpla_schedule(raw) if s["date"] == today]
        if not sections:
            print("  本日分なし、投稿スキップ")
            return
        body = format_gunpla_schedule(sections)
        post_discord(DISCORD_GUNPLA_URL, f"# 🔔 当日再販情報｜{today_str}\n\n{body}")
        print("✅ 当日ガンプラ投稿完了")
    except Exception as e:
        print(f"  ⚠️ 当日ガンプラチェック失敗: {type(e).__name__}: {e}")


if __name__ == "__main__":
    mode = os.environ.get("RUN_MODE", "news")
    if mode == "gunpla":
        run_gunpla()
    elif mode == "all":
        run_news()
        run_gunpla()
    else:
        run_news()
        run_gunpla_today()
