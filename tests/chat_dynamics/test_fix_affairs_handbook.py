import asyncio
from types import SimpleNamespace as NS

import pytest
from test_handbook import app as app
from test_handbook import ask, summary

from chat_dynamics.services import handbook as hb

ORIGIN = "sim:GroupMessage:77_42"
OTHER = "sim:GroupMessage:88_42"


def preview(app, *, mode="pending", authorized=True, **target):
    routes = {}
    host = NS(
        scheduler=app,
        authorize_handbook_review=lambda umo: authorized and umo == ORIGIN,
        handle=NS(register_api=lambda method, path, handler, **kwargs: routes.update(review=handler)),
    )
    hb.bind_handbook(host)
    data = asyncio.run(routes["review"](dict(umo=ORIGIN, persona_id="p", mode=mode, **target)))
    return data["items"][0]


def test_review_code_binds_instance_sender_partition_role_and_choice(app):
    for umo, persona in ((ORIGIN, "p"), (OTHER, "p"), ("other:GroupMessage:77_42", "p"), (ORIGIN, "q")):
        app.persona = persona
        assert "#1 v1" in ask(app, f"投稿 FAQ|草稿|隐藏原文{persona}|隐藏出处|长期", umo=umo)
    app.persona = "p"
    with pytest.raises(ValueError, match="权限"):
        preview(app, authorized=False, id=1, version=1)
    assert "review_codes" not in preview(app)
    assert "review_codes" not in preview(app, mode="history", id=1, version=1)
    codes = preview(app, id=1, version=1)["review_codes"]
    command = f"审核 #1 v1 通过 范围{codes['通过']} 确认"
    assert "管理员" in ask(app, command, umo=ORIGIN)
    for umo, persona in ((OTHER, "p"), ("other:GroupMessage:77_42", "p"), (ORIGIN, "q")):
        app.persona = persona
        msg = ask(app, command, True, umo=umo)
        assert "范围" in msg and not any(x in msg for x in ("隐藏", "草稿", "出处"))
        assert summary(app, umo, persona)["pending"] == 1
    app.persona = "p"
    assert "#2 v1" in ask(app, "投稿 FAQ|草稿|另一条|出处|长期", umo=ORIGIN)
    for invalid in (command.replace("通过", "驳回"), command.replace("#1", "#2"), command.replace("范围", "")):
        assert "范围" in ask(app, invalid, True, umo=ORIGIN)
    assert "已确认" in ask(app, command, True, umo=ORIGIN, message_str="/群资料 " + command)
    assert "版本已变化" in ask(app, command, True, umo=ORIGIN)
    assert "已驳回" in ask(app, "审核 #2 v1 驳回 确认", True, umo=ORIGIN)


def test_stale_code_cannot_fall_back_to_legacy_review(app):
    ask(app, "投稿 FAQ|草稿|保密|出处|长期", umo=ORIGIN)

    def reject():
        code = preview(app, id=1, version=1)["review_codes"]["驳回"]
        return f"审核 #1 v1 驳回 范围{code} 确认"

    old = reject()
    app.now += 600
    assert "过期" in ask(app, old, True, umo=ORIGIN)
    assert "已驳回" in ask(app, reject(), True, umo=ORIGIN)


def test_same_number_and_stamp_still_require_the_previewed_snapshot(app):
    ask(app, "投稿 FAQ|草稿|原稿|出处|长期", umo=ORIGIN)
    code = preview(app, id=1, version=1)["review_codes"]["通过"]
    app.store.execute("UPDATE group_handbook SET body='另一份草稿' WHERE id=1")
    result = ask(app, f"审核 #1 v1 通过 范围{code} 确认", True, umo=ORIGIN)
    assert "范围" in result and "草稿" not in result and "原稿" not in result
    assert summary(app, ORIGIN)["pending"] == 1
