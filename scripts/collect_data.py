#!/usr/bin/env python3
"""
collect_data.py — GitHub Actions에서 실행되는 데이터 수집 스크립트.

결정론적 소스만 fetch해서 inbox/YYYY-MM-DD-raw.json에 저장한다.
AI 판단이 필요한 부분(한국어 요약, top 선정, specials 판정)은 Routine이 담당.

출력 스키마:
  {
    "date": "YYYY-MM-DD",
    "collected_at": ISO UTC,
    "anthropic_news": [{"title", "url", "summary", "published", "section",
                        "first_seen"(section=page만)}],
    "claude_release_notes_md": "raw markdown",
    "claude_apps_release_notes": [{"id", "date", "title", "url", "summary"}],
    "github_releases": {
      "claude_code": [{"title", "url", "body", "published"}],
      "sdk_python": [...],
      "sdk_typescript": [...],
    },
    "hn_ai_stories": [{"title", "url", "score", "source"}],
    "arxiv_recent": [{"title", "url", "summary", "published"}]
  }

부수 효과: state/seen_sitemap.json 갱신 (루트 claude-* 페이지의 최초 발견일).

hn_ai_stories·arxiv_recent는 state/seen_urls.json에 이미 있는 URL(과거 리포트에
실린 기사)을 뺀 뒤 담는다. HN 상위 글은 며칠씩 첫 페이지에 남아 점수가 계속
오르므로, 그대로 넘기면 curate 단계가 이미 보도한 글을 다시 고르고
daily_report.py의 중복 필터가 전부 걸러 뉴스가 0건이 된다.
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
import sys
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from xml.etree import ElementTree

UA = "PotionBot-News/1.0 (+https://github.com/DevP0tion/AINews)"
TIMEOUT = 15

AI_KEYWORDS = [
    "ai ", "a.i.", "llm", "gpt", "claude", "anthropic", "openai",
    "gemini", "diffusion", "transformer", "neural", "machine learning",
    "deep learning", "rag", "agent", "mcp", "hugging face",
]


def log(msg: str) -> None:
    print(f"[collect] {msg}", file=sys.stderr)


# requests·feedparser는 쓰는 함수 안에서 임포트한다 — 파서만 검증하는
# self-check(test_collect_data.py)가 외부 의존성 없이 돌도록.
def http_get_json(url: str, **kwargs):
    import requests

    r = requests.get(url, headers={"User-Agent": UA}, timeout=TIMEOUT, **kwargs)
    r.raise_for_status()
    return r.json()


def http_get_text(url: str, **kwargs) -> str:
    import requests

    r = requests.get(url, headers={"User-Agent": UA}, timeout=TIMEOUT, **kwargs)
    r.raise_for_status()
    return r.text


def safe(label: str, fn, default):
    try:
        return fn()
    except Exception as e:
        log(f"WARN {label}: {e}")
        return default


# ---------------------------------------------------------------------------
# Source fetchers
# ---------------------------------------------------------------------------


ANTHROPIC_BASE = "https://www.anthropic.com/"
# sitemap에서 글로 취급하는 섹션과 섹션별 상한 (lastmod 내림차순).
# research는 글이 잦지만 리포트 대상은 오늘~어제분뿐이라 상위 몇 건이면 충분하다.
SITEMAP_SECTIONS = {"news": 10, "engineering": 5, "research": 5}
# 모델 발표 페이지(/claude-opus-5-5 등)는 루트 경로에 있고 sitemap에 lastmod가 없다.
# 날짜로는 새 글을 알 수 없으므로 처음 본 날짜를 state에 기록해 판정한다.
ROOT_PAGE_PREFIX = "claude-"
SEEN_PAGES_PATH = pathlib.Path("state/seen_sitemap.json")


def parse_sitemap(xml: str) -> list[tuple[str, str]]:
    """sitemap.xml → [(loc, lastmod)]. lastmod가 없으면 빈 문자열."""
    ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    root = ElementTree.fromstring(xml)
    out = []
    for url_el in root.findall("sm:url", ns):
        loc = (url_el.findtext("sm:loc", "", ns) or "").strip()
        lastmod = (url_el.findtext("sm:lastmod", "", ns) or "").strip()
        if loc:
            out.append((loc, lastmod))
    return out


def slug_title(slug: str) -> str:
    s = slug.replace("-", " ")
    return s[:1].upper() + s[1:]


def select_section_posts(entries, limits=SITEMAP_SECTIONS) -> list[dict]:
    """/news/, /engineering/, /research/ 바로 아래 글을 섹션별 lastmod 내림차순 상위 N건.

    인덱스 페이지(/news/ 등)는 항상 최신 lastmod라 1위를 먹으므로 제외하고,
    두 단계 이상 깊은 경로(/research/team/*)는 팀 소개 페이지라 제외한다.
    """
    by_section: dict[str, list] = {s: [] for s in limits}
    for loc, lastmod in entries:
        if not loc.startswith(ANTHROPIC_BASE):
            continue
        parts = loc[len(ANTHROPIC_BASE):].strip("/").split("/")
        if len(parts) != 2 or parts[0] not in by_section or not parts[1]:
            continue
        by_section[parts[0]].append({
            "title": slug_title(parts[1]),
            "url": loc,
            "summary": "",
            "published": lastmod,
            "section": parts[0],
        })

    out = []
    for section, items in by_section.items():
        items.sort(key=lambda it: it["published"], reverse=True)
        out.extend(items[:limits[section]])
    out.sort(key=lambda it: it["published"], reverse=True)
    return out


def detect_new_root_pages(entries, seen: dict, target_date: str,
                          baseline: bool = False) -> list[dict]:
    """루트 경로 claude-* 페이지 중 최초 발견일이 오늘~어제인 것.

    seen({url: 최초 발견일 | None})을 in-place로 갱신한다. 처음 보는 URL은
    target_date로 기록하고, baseline이면 None(추적 시작 전부터 있던 페이지)으로 기록한다.
    하루 뒤까지 다시 내보내므로 curate가 실패한 날 재실행해도 빠지지 않는다
    (같은 페이지가 이틀 연속 나와도 daily_report의 news:: 키 중복 판정이 거른다).
    """
    today = datetime.date.fromisoformat(target_date)
    window = {target_date, (today - datetime.timedelta(days=1)).isoformat()}

    current = []
    for loc, _ in entries:
        if not loc.startswith(ANTHROPIC_BASE):
            continue
        slug = loc[len(ANTHROPIC_BASE):].strip("/")
        if "/" in slug or not slug.startswith(ROOT_PAGE_PREFIX):
            continue
        seen.setdefault(loc, None if baseline else target_date)
        current.append((loc, slug))

    return [
        {
            "title": slug_title(slug),
            "url": loc,
            "summary": "",
            "published": "",
            "first_seen": seen[loc],
            "section": "page",
        }
        for loc, slug in current
        if seen[loc] in window
    ]


def load_seen_pages(path: pathlib.Path) -> dict | None:
    """state 파일이 없거나 깨졌으면 None — 호출부가 기준선을 새로 만든다."""
    if not path.exists():
        return None
    try:
        pages = json.loads(path.read_text(encoding="utf-8")).get("pages")
    except (json.JSONDecodeError, AttributeError) as e:
        log(f"WARN seen_sitemap: {path} 파싱 실패: {e} — 기준선 재생성")
        return None
    return pages if isinstance(pages, dict) else None


def fetch_anthropic_news(target_date: str, seen_path: pathlib.Path = SEEN_PAGES_PATH):
    """anthropic.com sitemap.xml에서 Claude 섹션 후보를 고른다.

    anthropic.com은 RSS를 제공하지 않는다(/news/rss.xml, /rss.xml 모두 404).
    sitemap.xml(HTTP 200)의 <loc>+<lastmod> 쌍이 유일하게 안정적인 소스다.
      - section=news|engineering|research: lastmod 내림차순 (select_section_posts)
      - section=page: 루트 claude-* 페이지 중 새로 생긴 것 (detect_new_root_pages)
    title은 slug에서 유도한 근사값이고 summary는 비어 있다 — 정확한 제목·발행일은
    curate 단계에서 Claude가 WebFetch로 원문을 확인한다.
    실패하면 WARN 로그 후 빈 배열이고 state도 건드리지 않는다 (job은 실패시키지 않음).
    """
    try:
        entries = parse_sitemap(http_get_text(ANTHROPIC_BASE + "sitemap.xml"))
    except Exception as e:
        log(f"WARN anthropic_news: sitemap fetch/파싱 실패: {e}")
        return []

    posts = select_section_posts(entries)
    if not any(p["section"] == "news" for p in posts):
        log("WARN anthropic_news: sitemap에 /news/ 항목 0건 — 소스 URL 점검 필요")

    seen = load_seen_pages(seen_path)
    if seen is None:
        seen = {}
        detect_new_root_pages(entries, seen, target_date, baseline=True)
        log(f"seen_sitemap: 기준선 생성 ({len(seen)}건) — 이번 실행은 새 페이지 판정 생략")
        pages = []
    else:
        pages = detect_new_root_pages(entries, seen, target_date)
        if pages:
            log(f"seen_sitemap: 새 루트 페이지 {[p['url'] for p in pages]}")

    seen_path.parent.mkdir(parents=True, exist_ok=True)
    seen_path.write_text(
        json.dumps({"pages": dict(sorted(seen.items()))}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return pages + posts


CHANGELOG_BASE = "https://claude.com"
CHANGELOG_URL = CHANGELOG_BASE + "/changelog"
CHANGELOG_RSS_URL = CHANGELOG_URL + "/rss.xml"
CHANGELOG_LIMIT = 30  # 리포트 대상은 오늘~어제분뿐이지만 모델 출시일엔 하루 10건을 넘는다
KST = datetime.timezone(datetime.timedelta(hours=9))
MONTHS = {
    m: i for i, m in enumerate(
        ["january", "february", "march", "april", "may", "june", "july",
         "august", "september", "october", "november", "december"], start=1)
}
MONTHS.update({m[:3]: i for m, i in list(MONTHS.items())})


def parse_us_date(text: str) -> str | None:
    """'October 7, 2026'·'Oct 7, 2026' → '2026-10-07'. 형식이 다르면 None."""
    m = re.fullmatch(r"([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})", text.strip())
    if not m or m.group(1).lower() not in MONTHS:
        return None
    try:
        return datetime.date(int(m.group(3)), MONTHS[m.group(1).lower()],
                             int(m.group(2))).isoformat()
    except ValueError:
        return None


def changelog_item(url: str, title: str, date: str, summary: str = "") -> dict:
    # id는 URL slug로 만든다. RSS와 HTML의 날짜가 하루 다를 수 있어 날짜는 넣지 않는다.
    slug = url.rstrip("/").rsplit("/", 1)[-1]
    return {"id": f"app::{slug}", "date": date, "title": title,
            "url": url, "summary": summary}


def parse_changelog_rss(xml: str) -> list[dict]:
    """changelog RSS → 항목 목록. 날짜는 pubDate를 KST로 바꾼 값, summary는 비어 있다."""
    out = []
    for el in ElementTree.fromstring(xml).iter("item"):
        title = " ".join((el.findtext("title") or "").split())
        url = (el.findtext("link") or "").strip()
        try:
            published = parsedate_to_datetime(el.findtext("pubDate") or "")
        except (TypeError, ValueError):
            published = None
        if not title or not url or published is None:
            log(f"WARN changelog_rss: 필드 누락 항목 skip: {title!r} {url!r}")
            continue
        out.append(changelog_item(url, title, published.astimezone(KST).date().isoformat()))
    return out


class _ChangelogParser(HTMLParser):
    """changelog 페이지의 <article>마다 날짜·제목·링크·요약을 뽑는다.

    class 이름은 빌드마다 바뀌는 해시라 쓰지 않는다. 구조만 본다:
    <article> … <span>Dec 21, 2026</span> <h2><a href="/changelog/slug">제목</a></h2> … <p>요약</p>
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cur: dict | None = None
        self.field: str | None = None
        self.posts: list[dict] = []

    def handle_starttag(self, tag, attrs):
        if tag == "article":
            self.cur = {"href": "", "date": "", "title": "", "summary": ""}
            self.field = None
        elif self.cur is None:
            return
        elif tag == "h2":
            self.field = "title"
        elif tag == "a" and self.field == "title":
            self.cur["href"] = dict(attrs).get("href") or ""
        elif tag == "p" and self.cur["title"] and not self.cur["summary"]:
            self.field = "summary"

    def handle_endtag(self, tag):
        if self.cur is None:
            return
        if tag == "article":
            self.posts.append(self.cur)
            self.cur = None
        elif (tag, self.field) in (("h2", "title"), ("p", "summary")):
            self.field = None

    def handle_data(self, data):
        if self.cur is None:
            return
        if self.field:
            self.cur[self.field] += data
        elif not self.cur["date"]:
            self.cur["date"] = parse_us_date(data) or ""


def parse_changelog_html(html: str) -> list[dict]:
    """changelog HTML → 항목 목록. 날짜는 페이지에 표시된 날짜(미국 기준)."""
    p = _ChangelogParser()
    p.feed(html)
    p.close()
    out = []
    for post in p.posts:
        title = " ".join(post["title"].split())
        if not title or not post["date"] or not post["href"].startswith("/changelog/"):
            log(f"WARN changelog_html: 필드 누락 항목 skip: {title!r}")
            continue
        out.append(changelog_item(CHANGELOG_BASE + post["href"], title, post["date"],
                                  " ".join(post["summary"].split())))
    return out


def merge_changelog(rss: list[dict], page: list[dict],
                    limit: int = CHANGELOG_LIMIT) -> list[dict]:
    """RSS 항목에 HTML 요약을 붙이고, RSS에 없는 HTML 항목을 더한다. 최신순 limit건."""
    merged = {it["id"]: dict(it) for it in rss}
    for it in page:
        if it["id"] in merged:
            merged[it["id"]]["summary"] = it["summary"]
        else:
            merged[it["id"]] = dict(it)
    return sorted(merged.values(), key=lambda it: it["date"], reverse=True)[:limit]


def fetch_claude_apps_release_notes() -> list[dict]:
    """Claude changelog. RSS와 HTML 중 한쪽이 실패해도 나머지로 채운다."""
    rss = safe("changelog_rss",
               lambda: parse_changelog_rss(http_get_text(CHANGELOG_RSS_URL)), [])
    page = safe("changelog_html",
                lambda: parse_changelog_html(http_get_text(CHANGELOG_URL)), [])
    # 0건이어도 실행은 성공하므로 Actions 요약에 보이도록 annotation으로 남긴다
    for name, items in (("RSS", rss), ("HTML", page)):
        if not items:
            print(f"::warning::Claude changelog {name} 0건 — 주소·구조 변경 여부 점검 필요")
    return merge_changelog(rss, page)


def fetch_claude_release_notes() -> str:
    """Claude Platform 릴리즈 노트 원본 markdown. 주 URL 실패 시 HTML 페이지 raw.

    docs.claude.com/en/release-notes/* 는 platform.claude.com/docs/* 로 301된다.
    리다이렉트에 기대지 않도록 이동한 주소를 직접 쓴다.
    """
    urls = [
        "https://platform.claude.com/docs/en/release-notes/overview.md",
        "https://platform.claude.com/docs/en/release-notes/overview",  # fallback: HTML
    ]
    for url in urls:
        try:
            text = http_get_text(url)
        except Exception as e:
            # requests 의 HTTPError 문자열에 status code 가 포함된다
            log(f"WARN release_notes {url}: {e}")
            continue
        if len(text) < 500:
            # 404 페이지가 200 으로 위장하는 경우 대비
            log(f"WARN release_notes {url}: 응답이 비정상적으로 짧음 ({len(text)}자)")
            continue
        return text
    log("ERROR: release notes 전체 실패 — 소스 URL 점검 필요")
    return ""


def fetch_github_releases(repo: str, limit: int = 5):
    """GitHub Releases API. token 있으면 헤더 추가."""
    import requests

    headers = {"User-Agent": UA, "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    r = requests.get(
        f"https://api.github.com/repos/{repo}/releases",
        headers=headers,
        params={"per_page": limit},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    out = []
    for rel in r.json():
        out.append({
            "title": rel.get("name") or rel.get("tag_name"),
            "tag": rel.get("tag_name"),
            "url": rel.get("html_url"),
            "body": rel.get("body", "")[:2000],
            "published": rel.get("published_at"),
            "prerelease": rel.get("prerelease", False),
        })
    return out


SEEN_URLS_PATH = pathlib.Path("state/seen_urls.json")


def load_seen_urls(path: pathlib.Path = SEEN_URLS_PATH) -> set[str]:
    """과거 리포트에 실린 뉴스 URL (daily_report.normalize_url로 정규화된 값).

    파일이 없거나 깨졌으면 빈 집합 — 필터만 꺼지고 수집은 계속된다.
    """
    if not path.exists():
        return set()
    try:
        return set(json.loads(path.read_text(encoding="utf-8")).get("urls", []))
    except (json.JSONDecodeError, AttributeError) as e:
        log(f"WARN seen_urls: {path} 파싱 실패: {e} — 기보도 필터 생략")
        return set()


def is_seen(url: str, seen: set[str]) -> bool:
    # daily_report.py가 state에 넣는 키와 같은 정규화를 써야 대조가 맞는다
    from daily_report import normalize_url

    return bool(url) and normalize_url(url) in seen


def fetch_hn_ai_stories(limit: int = 15, seen: set[str] | None = None):
    """Hacker News top stories 중 AI 관련 필터. seen에 있는 URL은 건너뛴다."""
    seen = seen or set()
    top_ids = http_get_json("https://hacker-news.firebaseio.com/v0/topstories.json")[:120]
    out = []
    skipped = 0
    for sid in top_ids:
        try:
            item = http_get_json(
                f"https://hacker-news.firebaseio.com/v0/item/{sid}.json"
            )
        except Exception:
            continue
        if not item or item.get("type") != "story":
            continue
        title = (item.get("title") or "").lower()
        if not any(kw in title for kw in AI_KEYWORDS):
            continue
        url = item.get("url") or f"https://news.ycombinator.com/item?id={sid}"
        if is_seen(url, seen):
            skipped += 1
            continue
        out.append({
            "title": item.get("title"),
            "url": url,
            "score": item.get("score", 0),
            "hn_url": f"https://news.ycombinator.com/item?id={sid}",
            "time": item.get("time"),
        })
        if len(out) >= limit:
            break
    if skipped:
        log(f"hn: 이미 보도한 URL {skipped}건 제외")
    return out


def fetch_arxiv_recent(categories=("cs.LG", "cs.CL"), limit: int = 10,
                       seen: set[str] | None = None):
    """arxiv 최근 논문 (cs.LG, cs.CL). seen에 있는 URL은 뺀다."""
    import feedparser

    seen = seen or set()
    out = []
    skipped = 0
    for cat in categories:
        url = (
            f"https://export.arxiv.org/api/query"
            f"?search_query=cat:{cat}&start=0&max_results={limit}"
            f"&sortBy=submittedDate&sortOrder=descending"
        )
        # feedparser.parse(url)은 timeout이 없어 원격이 응답을 끌면 job이 hang된다.
        # requests로 TIMEOUT 걸어 받은 뒤 본문만 파싱 — HTTP 실패는 safe()가 WARN 처리.
        feed = feedparser.parse(http_get_text(url))
        for e in feed.entries[:limit]:
            if is_seen(getattr(e, "link", ""), seen):
                skipped += 1
                continue
            out.append({
                "title": getattr(e, "title", "").strip().replace("\n", " "),
                "url": getattr(e, "link", ""),
                "summary": getattr(e, "summary", "")[:600].strip().replace("\n", " "),
                "published": getattr(e, "published", ""),
                "category": cat,
            })
    if skipped:
        log(f"arxiv: 이미 보도한 URL {skipped}건 제외")
    return out


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    target_date = os.environ.get("TARGET_DATE") or datetime.datetime.utcnow().strftime("%Y-%m-%d")
    log(f"대상 날짜: {target_date}")
    seen_urls = load_seen_urls()
    log(f"seen_urls: {len(seen_urls)}건 (HN·arxiv 기보도 필터)")

    data = {
        "date": target_date,
        "collected_at": datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "anthropic_news": safe(
            "anthropic_news", lambda: fetch_anthropic_news(target_date), [],
        ),
        "claude_release_notes_md": safe("release_notes", fetch_claude_release_notes, ""),
        "claude_apps_release_notes": safe(
            "apps_release_notes", fetch_claude_apps_release_notes, [],
        ),
        "github_releases": {
            "claude_code": safe(
                "gh/claude-code",
                lambda: fetch_github_releases("anthropics/claude-code"),
                [],
            ),
            "sdk_python": safe(
                "gh/sdk-python",
                lambda: fetch_github_releases("anthropics/anthropic-sdk-python"),
                [],
            ),
            "sdk_typescript": safe(
                "gh/sdk-typescript",
                lambda: fetch_github_releases("anthropics/anthropic-sdk-typescript"),
                [],
            ),
        },
        "hn_ai_stories": safe(
            "hn", lambda: fetch_hn_ai_stories(seen=seen_urls), [],
        ),
        "arxiv_recent": safe(
            "arxiv", lambda: fetch_arxiv_recent(seen=seen_urls), [],
        ),
    }

    out_path = pathlib.Path(f"inbox/{target_date}-raw.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    log(f"저장 완료: {out_path}")
    log(
        f"요약: anthropic_news={len(data['anthropic_news'])}, "
        f"release_notes_chars={len(data['claude_release_notes_md'])}, "
        f"apps_release_notes={len(data['claude_apps_release_notes'])}, "
        f"gh_releases={sum(len(v) for v in data['github_releases'].values())}, "
        f"hn={len(data['hn_ai_stories'])}, arxiv={len(data['arxiv_recent'])}"
    )


if __name__ == "__main__":
    main()
