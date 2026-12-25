"""Synthetic body canaries across all public decision-snapshot projections."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from test_audit_attribution_replay import ROOM, scheduler  # noqa: F401

from chat_dynamics.services.console_ops import save_full_core_config
from chat_dynamics.services.decision_replay import (
    export_decision_snapshots,
    get_decision_snapshot_detail,
    label_decision_snapshot_op,
    query_decision_snapshots,
    run_turn_replay,
)
from chat_dynamics.services.snapshot_privacy import export_full

MARK = "模拟内容·完整隐藏"


def test_m04_all_returns_errors_and_authorized_export(scheduler):  # noqa: F811
    save_full_core_config(scheduler, {"console_show_message_content": False})
    did = scheduler.store.record_decision_snapshot(
        umo=ROOM, user_id="u", sender_name=MARK, msg_id="m", trigger_text=MARK,
        reply_to_id="f", reply_to_sender_name=MARK, reply_to_text=MARK,
        history_window=[dict(id="old", sender_name=MARK, user_id="x", text=MARK, extension=MARK)],
        plugin_decision_blocks={MARK: {"deep": [MARK]}}, decision_json={"goal": MARK, "graph": {"hint": MARK}},
    )
    label = dict(decision_id=did, label="good_silence", label_note=MARK)
    host = SimpleNamespace(scheduler=scheduler, record_audit=lambda *args: None)
    confirmed = dict(umo=ROOM, confirmed_umo=ROOM, include_content=True)
    for item in (
        label_decision_snapshot_op(scheduler, label), query_decision_snapshots(scheduler),
        get_decision_snapshot_detail(scheduler, did), export_decision_snapshots(scheduler),
        export_decision_snapshots(scheduler, umo=ROOM, include_content=True),
        asyncio.run(run_turn_replay(scheduler, {"decision_id": did, "override_reply_to_text": MARK})),
    ):
        assert MARK not in json.dumps(item, ensure_ascii=False)
    for fn, arg in ((export_full, (host, confirmed)), (label_decision_snapshot_op, (scheduler, dict(decision_id=did, label=MARK)))):
        with pytest.raises(ValueError) as exc:
            fn(*arg)
        assert MARK not in str(exc.value)
    label_decision_snapshot_op(scheduler, dict(decision_id=did, label="good_reply"))
    assert scheduler.store.get_decision_snapshot(did)["label_note"] == MARK
    save_full_core_config(scheduler, {"console_show_message_content": True})
    assert get_decision_snapshot_detail(scheduler, did)["snapshot"]["trigger_text"] == MARK
    assert MARK not in str(export_decision_snapshots(scheduler, umo=ROOM))
    for bad in ({"confirmed_umo": "a"}, {"include_content": "true"}, {"umo": ""}):
        with pytest.raises(ValueError):
            export_full(host, confirmed | bad)
    assert export_full(host, confirmed)["items"][0]["reply_to_text"] == MARK
    assert scheduler.store.get_decision_snapshot(did)["trigger_text"] == MARK
