#!/usr/bin/env python3
"""collect_data 파서 self-check (네트워크 없음). 실행: python3 scripts/test_collect_data.py"""
import json
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import collect_data  # noqa: E402
from collect_data import (  # noqa: E402
    detect_new_root_pages, fetch_anthropic_news, fetch_claude_apps_release_notes,
    fetch_hn_ai_stories, is_seen, load_seen_urls, merge_changelog,
    parse_changelog_html, parse_changelog_rss, parse_sitemap, parse_us_date,
    select_section_posts,
)

B = "https://www.anthropic.com/"


def sitemap(rows):
    body = "".join(
        f"<url><loc>{loc}</loc>" + (f"<lastmod>{lm}</lastmod>" if lm else "") + "</url>"
        for loc, lm in rows
    )
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            f"{body}</urlset>")


ROWS = [
    (B, ""),
    (B + "news", "2026-10-14T00:00:00.000Z"),             # 인덱스 — 제외
    (B + "news/old-post", "2026-09-01T00:00:00.000Z"),
    (B + "news/new-post", "2026-10-13T10:00:00.000Z"),
    (B + "engineering/scion", "2026-10-13T16:00:00.000Z"),
    (B + "research/self-replicating-ai", "2026-10-13T00:44:16.000Z"),
    (B + "research/team/alignment", "2026-10-13T20:00:00.000Z"),  # 팀 페이지 — 제외
    (B + "legal/aup", "2026-10-13T21:00:00.000Z"),         # 대상 섹션 아님
    (B + "claude-opus-5-5", ""),                           # 루트 claude-* (lastmod 없음)
    (B + "claude-corps/fellow", ""),                       # 루트 아님 — 제외
    (B + "economic-futures", "2026-10-13T18:53:01.000Z"),  # claude-* 아님 — 제외
    (B + "claude/haiku", "2026-10-07T21:06:02.000Z"),      # /claude/ 제품 페이지 — 제외
]

# --- parse_sitemap ------------------------------------------------------------

entries = parse_sitemap(sitemap(ROWS))
assert entries == [(loc, lm) for loc, lm in ROWS], entries

# --- select_section_posts -----------------------------------------------------

posts = select_section_posts(entries)
assert [p["url"] for p in posts] == [
    B + "engineering/scion",
    B + "news/new-post",
    B + "research/self-replicating-ai",
    B + "news/old-post",
], posts
assert posts[0]["section"] == "engineering" and posts[0]["title"] == "Scion"
assert posts[2]["title"] == "Self replicating ai"

# 섹션별 상한은 섹션마다 따로 적용된다
many = [(B + f"research/r{i}", f"2026-10-{10 + i:02d}") for i in range(5)]
capped = select_section_posts(many + [(B + "news/n", "2026-01-01")],
                              limits={"news": 10, "research": 2})
assert [p["url"] for p in capped] == [B + "research/r4", B + "research/r3", B + "news/n"], capped

# --- detect_new_root_pages ----------------------------------------------------

# 기준선: 추적 시작 전부터 있던 페이지는 None으로 기록하고 내보내지 않는다
seen = {}
assert detect_new_root_pages(entries, seen, "2026-10-14", baseline=True) == []
assert seen == {B + "claude-opus-5-5": None}, seen

# 처음 보는 페이지는 그날 날짜로 기록되고 오늘·내일 실행에서 후보로 나온다
new_entries = entries + [(B + "claude-opus-6", "")]
pages = detect_new_root_pages(new_entries, seen, "2026-10-15")
assert [p["url"] for p in pages] == [B + "claude-opus-6"], pages
assert pages[0]["first_seen"] == "2026-10-15" and pages[0]["section"] == "page"
assert seen[B + "claude-opus-6"] == "2026-10-15"

again = detect_new_root_pages(new_entries, seen, "2026-10-16")
assert [p["url"] for p in again] == [B + "claude-opus-6"], again   # 하루 뒤까지는 다시 나온다
assert detect_new_root_pages(new_entries, seen, "2026-10-17") == []  # 그 뒤로는 안 나온다

# --- fetch_anthropic_news: state 파일 생성·갱신 ---------------------------------

with tempfile.TemporaryDirectory() as d:
    state = pathlib.Path(d) / "state" / "seen_sitemap.json"
    xml = sitemap(ROWS)
    collect_data.http_get_text = lambda url, **kw: xml

    first = fetch_anthropic_news("2026-10-14", seen_path=state)
    assert all(p["section"] != "page" for p in first), first          # 기준선 실행
    assert json.loads(state.read_text())["pages"] == {B + "claude-opus-5-5": None}

    xml = sitemap(ROWS + [(B + "claude-opus-6", "")])
    second = fetch_anthropic_news("2026-10-15", seen_path=state)
    assert second[0]["url"] == B + "claude-opus-6", second             # 새 페이지가 맨 앞
    assert json.loads(state.read_text())["pages"][B + "claude-opus-6"] == "2026-10-15"

    # sitemap을 못 받으면 빈 배열이고 state는 그대로
    before = state.read_text()

    def boom(url, **kw):
        raise RuntimeError("down")

    collect_data.http_get_text = boom
    assert fetch_anthropic_news("2026-10-16", seen_path=state) == []
    assert state.read_text() == before

# --- parse_us_date ------------------------------------------------------------

assert parse_us_date("October 7, 2026") == "2026-10-07"
assert parse_us_date(" September 28, 2026 ") == "2026-09-28"
assert parse_us_date("October 2026") is None
assert parse_us_date("Smarch 1, 2026") is None
assert parse_us_date("February 30, 2026") is None

# --- Claude changelog (RSS + HTML) --------------------------------------------

assert parse_us_date("Dec 21, 2026") == "2026-12-21"

C = "https://claude.com/changelog/"
RSS = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Claude changelog</title>
<item><title>Alpha &amp; more</title><link>{C}alpha</link>
<pubDate>Tue, 22 Dec 2026 17:09:39 GMT</pubDate></item>
<item><title>Beta</title><link>{C}beta</link>
<pubDate>Mon, 21 Dec 2026 10:00:00 GMT</pubDate></item>
<item><title>No date</title><link>{C}nodate</link></item>
</channel></rss>"""
PAGE = """<html><body><h2>Changelog</h2><p>outside</p>
<article class="hash1"><div><span>Dec 21, 2026</span>
<h2><a href="/changelog/alpha">Alpha &amp; more</a></h2>
<div><p>Alpha <a href="/x">summary</a>.</p><p>second</p></div><a href="/changelog?x=1">Tag</a></div></article>
<article class="hash2"><span>Dec 20, 2026</span>
<h2><a href="/changelog/gamma">Gamma</a></h2></article>
<article><h2><a href="/changelog/broken">No date</a></h2></article>
</body></html>"""

rss = parse_changelog_rss(RSS)
assert [(i["id"], i["date"]) for i in rss] == [
    ("app::alpha", "2026-12-23"),      # 17:09 GMT → KST 다음날
    ("app::beta", "2026-12-21"),
], rss
assert rss[0]["title"] == "Alpha & more" and rss[0]["url"] == C + "alpha"

page = parse_changelog_html(PAGE)
assert [(i["id"], i["date"], i["summary"]) for i in page] == [
    ("app::alpha", "2026-12-21", "Alpha summary."),
    ("app::gamma", "2026-12-20", ""),
], page

merged = merge_changelog(rss, page)
assert [(i["id"], i["date"], i["summary"]) for i in merged] == [
    ("app::alpha", "2026-12-23", "Alpha summary."),   # 날짜는 RSS, 요약은 HTML
    ("app::beta", "2026-12-21", ""),
    ("app::gamma", "2026-12-20", ""),                  # HTML에만 있는 항목
], merged
assert len(merge_changelog(rss, page, limit=1)) == 1


def changelog_source(rss_text, page_text):
    def get(url, **kw):
        text = rss_text if url.endswith("rss.xml") else page_text
        if text is None:
            raise RuntimeError("down")
        return text
    return get


# 한쪽이 실패해도 나머지로 채운다
collect_data.http_get_text = changelog_source(None, PAGE)
assert fetch_claude_apps_release_notes() == page
collect_data.http_get_text = changelog_source(RSS, None)
assert fetch_claude_apps_release_notes() == rss
collect_data.http_get_text = changelog_source(None, None)
assert fetch_claude_apps_release_notes() == []

# --- seen_urls 필터 (HN·arxiv 기보도 제외) --------------------------------------

# daily_report.normalize_url과 같은 정규화로 대조한다 (끝 슬래시·추적 파라미터 무시)
SEEN = {"https://phorion.io/blog/backdoor", "https://example.com/a?id=1"}
assert is_seen("https://phorion.io/blog/backdoor/", SEEN)
assert is_seen("https://Phorion.io/blog/backdoor?utm_source=hn", SEEN)
assert is_seen("https://example.com/a?id=1", SEEN)
assert not is_seen("https://example.com/a?id=2", SEEN)
assert not is_seen("", SEEN)

with tempfile.TemporaryDirectory() as d:
    path = pathlib.Path(d) / "seen_urls.json"
    assert load_seen_urls(path) == set()                      # 파일 없음 → 필터 꺼짐
    path.write_text(json.dumps({"urls": sorted(SEEN)}))
    assert load_seen_urls(path) == SEEN
    path.write_text("{broken")
    assert load_seen_urls(path) == set()                      # 깨진 파일 → 필터 꺼짐
    path.write_text("[]")
    assert load_seen_urls(path) == set()                      # 형식 오류 → 필터 꺼짐

HN_ITEMS = {
    1: {"type": "story", "title": "Backdoor in Claude Code", "url": "https://phorion.io/blog/backdoor/", "score": 991},
    2: {"type": "story", "title": "Cooking tips", "url": "https://example.com/cook", "score": 500},
    3: {"type": "story", "title": "New LLM trick", "url": "https://example.com/llm", "score": 300},
    4: {"type": "story", "title": "Ask HN: AI agent ideas", "score": 50},   # url 없음 → HN 링크
    5: {"type": "story", "title": "Another LLM post", "url": "https://example.com/llm2", "score": 10},
}


def fake_hn(url, **kw):
    if url.endswith("topstories.json"):
        return list(HN_ITEMS)
    return HN_ITEMS[int(url.rsplit("/", 1)[1].split(".")[0])]


collect_data.http_get_json = fake_hn
stories = fetch_hn_ai_stories(limit=2, seen=SEEN)
# 이미 보도한 글(1)은 빼고, 빠진 자리를 다음 후보로 채운다
assert [s["url"] for s in stories] == [
    "https://example.com/llm", "https://news.ycombinator.com/item?id=4",
], stories
assert [s["url"] for s in fetch_hn_ai_stories(limit=1)] == [
    "https://phorion.io/blog/backdoor/",
]                                                             # seen 미지정 → 기존 동작

print("ok")
