"""Duckov Wiki title conventions and BWIKI's item, gallery and enemy layouts."""

from __future__ import annotations

import re
from collections.abc import Iterable

from bs4 import BeautifulSoup, Tag

# Only translate whole entry names. A key mentioning a map is not the map itself.
_EN_TITLES = {
    "零号区": "Ground Zero",
    "仓库区": "Warehouse Area",
    "农场镇": "Farm Town",
    "风暴区": "Storm Area",
    "J-Lab实验室": "J-Lab Research Facility",
    "J-Lab一级凭证": "Lv.1 J-Lab Certificate",
    "J-Lab二级凭证": "Lv.2 J-Lab Certificate",
    "J-Lab三级凭证": "Lv.3 J-Lab Certificate",
    "地窖钥匙": "Cellar Key",
    "地窖岔路钥匙": "Cellar Crossroad Key",
    "地窖围栏钥匙": "Cellar Fence Key",
    "机械钥匙": "Mechanical Key",
    "神秘钥匙X": "Mysterious Key X",
    "神秘钥匙O": "Mysterious Key O",
    "神秘Z钥匙": "Mysterious Key Z",
    "J-Lab放映室钥匙": "J-Lab Screening Room Key",
    "劳登": "Lordon",
    "劳登的狗": "Lordon's Dog",
    "炸弹狂人": "Mad Bomber",
    "矮鸭": "Pato Chapo",
    "任务/信号塔": "Signal Tower",
    "信号塔": "Signal Tower",
    "武器": "Weapons",
    "弹药": "Ammunition",
    "装备": "Equipment",
    "背包": "Backpacks",
    "护甲": "Armor",
    "任务": "Quests",
    "地堡": "Bunker",
    "风暴": "Storm",
    "工作台": "Workbench",
    "地图": "Map",
    "成就": "Achievements",
    "地摊人": "Street Vendor",
    "钥匙": "Key",
    "小明": "Xiaoming",
    "蓝图：AK-47": "Blueprint: AK-47",
    "洁厕灵": "Toilet Cleaner",
    "望远镜": "Telescope",
    "轮胎": "Tire",
    "物品": "Items",
    "物品图鉴": "Items",
}
_LEADING = re.compile(r"^(?:(?:请问|问一下|请教一下|帮我查一下|帮我查|查一下|查查|我想问|想问一下|怎么去|如何去|怎么进|如何进入|怎么获得|怎么拿到|哪里能找到|哪里有)[，,\s]*)+")
_TRAILING = re.compile(
    r"(?:在?哪(?:里|儿)?(?:可以|能)?(?:买到|找到|获得|拿到|获取|刷新|掉落|刷|买|拿|用|开|找|打|领|捡)?"
    r"|(?:怎么|如何)(?:才能|可以|能)?(?:获得|获取|使用|解锁|完成|进入|过去|撤离|进去|购买|拿到|找到|打过|做|打|进|开|去|用|拿|找|过|刷|走|玩|买|得)"
    r"|有啥用|有什么用|值多少钱|多少钱|掉什么|掉落什么|多少血|血量多少|是什么|是啥|攻略)"
    r"(?:呀|啊|呢|嘛|吗|的)?$"
)


def duckov_terms(query: str, aliases: Iterable[str]) -> list[str]:
    """Extract the title first without splitting item codes, parentheticals or subpages."""
    term = _LEADING.sub("", " ".join(query.split()).strip(" ？?。!！~～"))
    # Only remove a leading game name, never part of a title like 任务/欢迎来到Duckov哟.
    for alias in sorted(aliases, key=len, reverse=True):
        match = re.match(rf"^(?:在)?(?:《{re.escape(alias)}》|{re.escape(alias)})(?:里|中)?(?:的)?[\s，,：:]*", term, re.I)
        if match and match.end() < len(term):
            term = term[match.end():]
            break
    term = _TRAILING.sub("", _LEADING.sub("", term)).strip(" \t，,。？?！!")
    term = term.strip("《》「」“”")
    term = re.sub(r"^0号区", "零号区", term)
    term = re.sub(r"^J[ -]?Lab\s*(?=$|[123\u4e00-\u9fff])", "J-Lab", term, flags=re.I)
    term = re.sub(r"^AK[ -]?47$", "AK-47", term, flags=re.I)
    term = re.sub(r"^神秘钥匙[ox]$", lambda m: m[0].upper(), term, flags=re.I)
    if term in {"J-Lab", "实验室"}:
        term = "J-Lab实验室"
    if term.startswith("J-Lab"):
        term = re.sub(r"[123](?=级凭证)", lambda m: "一二三"[int(m[0]) - 1], term)
    location = re.fullmatch(
        r"(零号区|仓库区|农场镇|风暴区|J-Lab实验室)(?:的|有哪些|有什么|有几个|有多少)?(?:撤离点|撤离路线|地图|钥匙|任务|宝箱|藏匿点|boss|首领|钓鱼点)",
        term, re.I,
    )
    if location:
        term = location[1]
    merchant = re.fullmatch(r"(零号区|农场镇)的?神秘商人", term)
    if merchant:
        term = f"神秘商人（{merchant[1]}）"
    if len(term) < 2:
        return [query]
    task = re.fullmatch(r"(?:任务[：: /]?(.+)|(.+?)任务)", term)
    if task:
        name = (task[1] or task[2]).strip()
        return list(dict.fromkeys((f"任务/{name}", name, term)))
    # Do not send the entire chat sentence to both providers after an entity misses.
    return [term]


def english_title(term: str) -> str:
    return _EN_TITLES.get(term, term)


def english_section(section: str) -> str:
    return {
        "获取": "Locations", "获取方式": "Locations", "用途": "Usages", "描述": "Description",
        "位置": "Location", "掉落": "Possible Loot", "任务要求": "Tasks", "任务奖励": "Rewards",
        "所需物品": "Required Items", "攻略": "Strategy", "钥匙": "Usable keys",
    }.get(section, section)


def article_snippet(markdown: str) -> str:
    """Keep useful facts at the front of the short command preview, without table markup."""
    intro, facts, sections = [], [], {}
    heading = ""
    for line in markdown.splitlines():
        line = line.strip()
        if line.startswith("#"):
            heading = line.lstrip("# ")
            continue
        if not line or line.startswith(("**", "[[file:", "获取方式：")):
            continue
        if line.startswith("|"):
            cells = [v.strip() for v in line.strip("|").split("|")]
            if len(cells) == 2 and all(cells) and cells[0] not in {"属性", "---"} and "[[file:" not in line.lower():
                facts.append(f"{cells[0].rstrip('：')}：{cells[1]}")
            continue
        value = line.lstrip("- ").strip()
        if not heading:
            intro.append(value)
        else:
            sections.setdefault(heading, []).append(value)
    preferred = [v for key in ("任务要求", "任务目标", "获取", "用途", "区域", "地图", "描述") for v in sections.get(key, [])]
    other = [v for values in sections.values() for v in values]
    return "；".join(dict.fromkeys([*preferred, *facts, *intro, *other]))[:180]


def _attribute_table(soup: BeautifulSoup, rows: list[Tag]) -> Tag:
    table = soup.new_tag("table", attrs={"class": "infobox"})
    for row in rows:
        cells = row.find_all(recursive=False)
        if len(cells) != 2 or not cells[1].get_text(strip=True):
            continue
        tr = soup.new_tag("tr")
        for cell in cells:
            # The tooltip is a sale price, separate from the displayed purchase price.
            for tooltip in cell.select(".smw-highlighter"):
                tooltip.replace_with(f"（{tooltip.get_text(' ', strip=True)}）")
            td = soup.new_tag("td")
            td.string = cell.get_text(" ", strip=True)
            tr.append(td)
        table.append(tr)
    return table


def prepare_duckov_html(soup: BeautifulSoup) -> None:
    """Convert BWIKI widgets to standard blocks before the generic cleaner drops galleries."""
    for gallery in soup.select(".gallery"):
        names = [a.get_text(" ", strip=True) for a in gallery.select(".gallerytext")]
        if any(names):
            block = soup.new_tag("p")
            block.string = "、".join(filter(None, names))
            gallery.replace_with(block)
    for panel in soup.select(".panel-body.text-center"):
        name = panel.select_one("strong a[title]")
        if name and not panel.find(["table", "p", "ul", "ol"]):
            block = soup.new_tag("p")
            block.string = name.get_text(" ", strip=True)
            panel.replace_with(block)
    for box in soup.select(".druid-infobox, .dd-archive, .basicAttributes, .otherAttributes, .skillAttributes"):
        rows = box.select(".druid-row, .dd-kv, .td")
        if not rows:
            continue
        table = _attribute_table(soup, rows)
        if not table.find("tr"):
            continue
        for node in box.select(".druid-title, .druid-main-image-caption, .th"):
            text = node.get_text(" ", strip=True)
            if text:
                block = soup.new_tag("p" if "druid-main-image-caption" in node.get("class", []) else "h3")
                block.string = text
                box.insert_before(block)
        box.replace_with(table)
    for sources in soup.select(".dd-sources"):
        names = [row.get_text(" ", strip=True) for row in sources.select(".dd-source")]
        if any(names):
            block = soup.new_tag("p")
            block.string = "获取方式：" + "、".join(filter(None, names))
            sources.replace_with(block)
