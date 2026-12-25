"""K10, K11 and K13 for logical cells, mixed HTML and clipping signals."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from game_wiki.services import GameWikiService, html_to_markdown
from game_wiki.store import WikiCacheStore


def test_logical_grid_tracks_horizontal_and_vertical_spans():
    html = """
    <table class="wikitable">
      <tr><th colspan="3">伤害统计</th></tr>
      <tr><th>角色</th><th>等级</th><th>伤害</th></tr>
      <tr><td rowspan="2">弓手</td><td>1</td><td>20</td></tr>
      <tr><td>2</td><td>35</td></tr>
      <tr><td colspan="2" rowspan="2">固定伤害</td><td>40</td></tr>
      <tr><td>50</td></tr>
      <tr><td>战士</td><td>3</td><td>60</td></tr>
    </table>"""
    text, clipped = html_to_markdown(html)
    assert not clipped and text.count("伤害统计") == 1
    assert "| 角色 | 等级 | 伤害 |" in text
    assert "| 弓手 | 1 | 20 |" in text and "| 弓手 | 2 | 35 |" in text
    for line in text.splitlines()[-3:-1]:
        assert "固定伤害" in line and line.count("|") == 4
    assert text.splitlines()[-2].endswith("| 50 |") and text.endswith("| 战士 | 3 | 60 |")


def test_row_group_zero_rowspan_and_middle_column_spans_do_not_shift_following_cells():
    text, clipped = html_to_markdown("""
        <table><thead><tr><th>等级</th><th>角色</th><th>伤害</th></tr></thead>
        <tbody><tr><td>1</td><td rowspan="0">弓手</td><td>20</td></tr>
        <tr><td>2</td><td>35</td></tr></tbody>
        <tbody><tr><td>3</td><td rowspan="oops">骑士</td><td>40</td></tr></tbody></table>
    """)
    assert not clipped and "| 2 | 弓手 | 35 |" in text and "| 3 | 骑士 | 40 |" in text


def test_mixed_direct_and_inline_text_appears_once_in_document_order():
    html = """
    <div class="mw-parser-output">
      开头<h2>掉落</h2><div>金属 × 5 <span>概率 <b>80%</b></span></div><p>附注</p>
      <section>前文 <strong>规则</strong><ul><li>成员</li></ul>中间
        <table><tr><td>材料</td><td>矿石</td></tr></table>
        尾部 <a href="/wiki/box">箱子</a><span class="mw-editsection">忽略</span>
        <!--内部注释--><script>脚本</script><aside class="navbox">导航</aside>
      </section>
    </div>"""
    text, clipped = html_to_markdown(html)
    assert not clipped and "金属 × 5 概率 80%" in text
    order = ["开头", "掉落", "金属 × 5", "概率 80%", "附注", "前文", "规则", "- 成员", "中间", "材料", "矿石", "尾部", "箱子"]
    assert all(text.count(token) == 1 for token in order)
    positions = [text.index(token) for token in order]
    assert positions == sorted(positions)
    assert all(token not in text for token in ("忽略", "内部注释", "脚本", "导航"))


def table(rows=1, cols=3):
    head = "".join(f"<th>列{i}</th>" for i in range(cols))
    body = "".join("<tr>" + "".join(f"<td>{n}-{i}</td>" for i in range(cols)) + "</tr>" for n in range(rows))
    return f'<table class="wikitable"><tr>{head}</tr>{body}</table>'


def infobox(count):
    row = '<div class="pi-data"><h3 class="pi-data-label">属性</h3><div class="pi-data-value">数值</div></div>'
    return '<aside class="portable-infobox">' + row * count + "</aside>"


@pytest.mark.parametrize(("builder", "limit"), [
    (table, 39), (lambda count: table(cols=count), 12), (infobox, 30),
    (lambda count: "<pre>" + "x" * count + "</pre>", 1000),
])
def test_internal_limits_are_signalled_even_when_character_budget_is_large(builder, limit):
    for count, expected in [(limit, False), (limit + 1, True)]:
        html = "<p>开场</p><div>" + builder(count) + "</div><p>尾声</p>"
        text, clipped = html_to_markdown(html, max_chars=20000)
        assert "开场" in text and "尾声" in text and len(text) < 20000
        assert clipped is expected


def test_internal_truncation_prevents_unsafe_cross_budget_reuse():
    cache = WikiCacheStore(":memory:")
    svc = GameWikiService(cache, dict)
    svc.mediawiki._request_json = AsyncMock(return_value={"parse": {"title": "掉落", "text": table(42)}})
    try:
        first = asyncio.run(svc.get_page("三角洲", "掉落", max_chars=20000))
        assert first["ok"] and first["truncated"] and "38-0" in first["content_markdown"]
        second = asyncio.run(svc.get_page("三角洲", "掉落", max_chars=1500))
        assert second["truncated"] and not second["cached"]
        assert svc.mediawiki._request_json.await_count == 2
    finally:
        asyncio.run(svc.aclose())
        cache.close()


@pytest.mark.parametrize("budget", [1, 20, 500, 1500])
def test_truncation_suffix_fits_in_budget_and_exact_fit_is_complete(budget):
    exact = "字" * budget
    assert html_to_markdown(f"<p>{exact}</p>", max_chars=budget) == (exact, False)
    text, clipped = html_to_markdown(f"<p>{exact}多</p>", max_chars=budget)
    assert clipped and len(text) <= budget
