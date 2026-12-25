import asyncio
from datetime import datetime

import pytest
from test_group_affairs import cmd, event, panel
from test_group_affairs import s as s

from chat_dynamics.services import group_affairs as ga
from chat_dynamics.services.group_affairs_rules import TZ


def test_poll_preserves_times_in_title_and_options(s):
    options = ["明天中午十一点半吃火锅", "晚餐吃烧烤"]
    text = "聚餐方案 | " + " | ".join(options)
    assert "已创建" in cmd(s, "创建 投票 " + text)
    assert options[0] in cmd(s, "查看 #1")
    first = panel(s)["items"][0]
    assert first["title"] == "聚餐方案" and first["options"] == options and first["due"] == 0
    natural = "帮我创建一个投票 明天 12:00 聚餐｜限8人｜今天 23:00｜下周二"
    assert "已创建" in asyncio.run(ga.handle_affairs(s, event(), natural))
    second = panel(s)["items"][0]
    assert second["title"] == "明天 12:00 聚餐"
    assert second["options"] == ["限8人", "今天 23:00", "下周二"] and second["due"] == 0


@pytest.mark.parametrize("body", [
    "聚餐 截止 明天中午十一点半 | 今天 18:00 | 明天 19:00",
    "聚餐 截止时间：明天 11:30｜今天 18:00｜明天 19:00",
    "聚餐 | 今天 18:00 | 明天 19:00 | 截止到明天 11:30",
])
def test_explicit_poll_deadline(s, body):
    assert "2026-12-21 11:30" in cmd(s, "创建 投票 " + body)
    poll = panel(s)["items"][0]
    assert poll["title"] == "聚餐" and poll["options"] == ["今天 18:00", "明天 19:00"]
    assert poll["due"] == datetime(2026, 12, 21, 11, 30, tzinfo=TZ).timestamp()


@pytest.mark.parametrize(("words", "expected"), [
    ("明天中午十一点半", "2026-12-21 11:30"),
    ("明天中午十二点半", "2026-12-21 12:30"),
    ("明天中午一点半", "2026-12-21 13:30"),
    ("今晚十二点", "2026-12-21 00:00"),
    ("今晚 23:30", "2026-12-20 23:30"),
    ("明天凌晨十二点半", "2026-12-21 00:30"),
    ("明天 00:00", "2026-12-21 00:00"),
    ("2026-12-31晚上十二点半", "2027-01-01 00:30"),
    ("今天午夜十二点", "2026-12-21 00:00"),
])
def test_day_period_and_reschedule(s, words, expected):
    result = cmd(s, "创建 活动 聚餐 " + words)
    assert expected in result and "周" in result and "北京时间" in result
    assert "已同意" in cmd(s, "提醒我 1")
    assert "已改期" in cmd(s, "改期 1 明天 17:30")
    result = cmd(s, "改期 1 " + words)
    assert expected in result and "需重新同意" in result


@pytest.mark.parametrize("words", [
    "明天 24:00", "今天 11:30", "明天 12:60", "2027-02-29 12:00", "明天 08:30:45",
    "明天中午八点", "明天中午十五点", "明天晚上十三点", "明天 11:00 后天 12:00",
])
def test_invalid_or_ambiguous_time_does_not_change_data(s, words):
    result = cmd(s, "创建 活动 午餐 " + words)
    assert "已创建" not in result
    if words == "明天中午八点":
        assert all(x in result for x in ("确认", "北京时间", "周一", "08:00", "20:00"))
    assert "已创建" not in cmd(s, f"创建 投票 聚餐 截止 {words} | 甲 | 乙")
    assert panel(s)["total"] == 0
    assert "已创建" in cmd(s, "创建 活动 午餐 明天 12:30")
    before = panel(s)
    assert "已改期" not in cmd(s, "改期 #1 " + words)
    assert panel(s) == before
