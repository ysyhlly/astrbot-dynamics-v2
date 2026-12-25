"""No external calls. Simulate NapCat's multi-response download action."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import sys
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.services import group_video as gv
from chat_dynamics.services import napcat_video as nv

BODY = b"test original" * 27000
FILENAME = hashlib.md5(BODY, usedforsecurity=False).hexdigest() + ".mp4"
REF = nv.FileRef(FILENAME, len(BODY))
BOT = "2238386132"
ROOM = "412"
PATH = "C:\\QQ\\Video\\2026-12\\Ori\\" + FILENAME
PART = dict(file=FILENAME, file_size=str(len(BODY)), url=PATH)
CHUNK = 262144


def packets(body=BODY):
    yield dict(data_type="file_info", file_name=FILENAME, file_size=len(body), chunk_size=CHUNK, anan_source="requested")
    for i, start in enumerate(range(0, len(body), CHUNK)):
        part = body[start:start + CHUNK]
        yield dict(data_type="file_chunk", index=i, size=len(part), data=base64.b64encode(part).decode())
    yield dict(data_type="file_complete", total_bytes=len(body), total_chunks=(len(body) + CHUNK - 1) // CHUNK)


@pytest.fixture
def live(monkeypatch):
    class Registry:
        _futures = {}

        @classmethod
        def add(cls, packet):
            listener = cls._futures.get(packet["echo"]["seq"])
            if listener is not None:
                listener.set_result(packet)

    monkeypatch.setitem(sys.modules, "aiocqhttp.api_impl", NS(ResultStore=Registry))
    result = NS(reg=Registry, requests=[], actions=[], flow=list(packets()), status="ok", code=0, options={},
                original=dict(self_id=int(BOT), group_id=int(ROOM), sender=dict(user_id=32), user_id=32, real_seq="543",
                              message_type="group", message_id=101, message=[dict(type="video", data=PART.copy())]))

    async def send(raw):
        data = json.loads(raw)
        echo = data["echo"]
        assert echo["seq"] < 0 and echo["video"]
        assert data["action"] == "download_file_stream" and "C:" not in raw
        result.requests.append(data)
        Registry.add(dict(echo={**echo, "video": "stale"}, status="failed", retcode=1))
        for part in result.flow:
            Registry.add(dict(echo=echo, status=result.status, retcode=result.code, data=part))
        if result.options.get("switch"):
            event.bot._wsr_api_clients[BOT] = object()
        if result.options.get("reuse"):
            Registry._futures[echo["seq"]] = result.options["reuse"]

    async def action(**request):
        result.actions.append(request)
        if request["action"] == "get_msg":
            return result.original
        assert request == dict(action="get_file", self_id=BOT, file=FILENAME)
        if result.options.get("error"):
            raise OSError("provider did not supply a path")
        return result.options.get("inline")

    socket = NS(headers={"X-Self-ID": BOT}, send=send)
    event = NS(bot=NS(call_action=action, _wsr_api_clients={BOT: socket}), get_self_id=lambda: BOT,
               get_platform_name=lambda: "aiocqhttp")
    result.event = event
    result.ws = socket
    result.clip = gv._Clip(id(event), ("夏目安安:GroupMessage:" + ROOM, ROOM, "31"),
                           "102", "101", "32", PART.copy(), False, False, False)
    return result


@pytest.mark.parametrize("quoted", [True, False])
def test_windows_original_only_via_verified_stream(live, quoted, caplog):
    if not quoted:
        from dataclasses import replace

        live.clip = replace(live.clip, message_id="101", scope=(live.clip.scope[0], ROOM, "32"))
    with caplog.at_level("INFO", logger="chat_dynamics.napcat_video"):
        assert asyncio.run(gv._read(live.event, live.clip)) == BODY
    assert live.actions == [dict(action="get_msg", self_id=BOT, message_id=101)]
    assert len(live.requests) == 1
    assert live.requests[0]["params"] == dict(file=FILENAME, chunk_size=CHUNK, anan_video={
        "v": 1, "bot": BOT, "group": ROOM, "message": "101", "sender": "32", "sequence": "543", "size": len(BODY)})
    assert "source=requested" in caplog.text
    assert FILENAME not in caplog.text and BOT not in caplog.text
    assert not live.reg._futures


@pytest.mark.parametrize("what", ["self_id", "sender", "user_id", "message_id", "group_id", "message_type", "private",
                                   "multiple", "mismatch", "refused", "muted", "no_sender", "wrong_author"])
def test_wrong_identity_or_denial_never_transfers(live, what):
    if what == "private":
        live.original["message_type"] = "private"
    elif what == "multiple":
        live.original["message"] *= 2
    elif what == "mismatch":
        live.original["message"][0]["data"]["file"] = "8" * 32 + ".mp4"
    elif what in ("refused", "muted"):
        live.original["message"].append(dict(type="text", data={"text": "禁止分析这个视频" if what == "refused" else "别听声音"}))
    elif what == "no_sender":
        live.original.pop("sender")
    elif what == "wrong_author":
        live.original["sender"]["user_id"] = 31
    else:
        live.original[what] = "unrelated"
    with pytest.raises(nv.VideoFetchError):
        asyncio.run(gv._read(live.event, live.clip))
    assert not live.requests and not live.reg._futures and len(live.actions) == 1


@pytest.mark.parametrize("bad", ["path", "case", "traversal", "zero", "negative", "invalid", "float", "large",
                                 "bool", "absent", "bad_type", "other_size"])
def test_strict_reference_validation(bad):
    data = PART.copy()
    if bad == "absent":
        data.pop("file_size")
    else:
        data.update(dict(path={"file": PATH}, case={"file": FILENAME.upper()}, traversal={"url": "C:\\..\\" + FILENAME},
                         zero={"file_size": "0"}, negative={"file_size": -2}, bad_type={"file": {}},
                         invalid={"file_size": "1e3"}, float={"file_size": 1.2}, large={"file_size": 33554433},
                         bool={"file_size": True}, other_size={"file_size": len(BODY) + 5})[bad])
    with pytest.raises((nv.VideoFetchError, gv.decoder.LimitExceeded)):
        nv.checked_ref({"file": FILENAME} if bad == "large" else PART, data)


@pytest.mark.parametrize("bad", ["header", "wrong_name", "wrong_source", "size", "chunk_size", "index", "duplicate",
                                 "truncated", "overflow", "base64", "complete", "incomplete", "digest", "reported",
                                 "nil", "unsupported", "error", "switched", "wrong_socket"])
def test_rejected_transfer_never_falls_back_or_leaks_callbacks(live, bad):
    table = live.flow
    if bad == "header":
        table.pop(0)
    elif bad == "wrong_name":
        table[0]["file_name"] = "other.mp4"
    elif bad == "wrong_source":
        table[0]["anan_source"] = "https://not-qq.local"
    elif bad == "size":
        table[0]["file_size"] -= 1
    elif bad == "chunk_size":
        table[0]["chunk_size"] = 1
    elif bad == "index":
        table[1]["index"] = 1
    elif bad == "duplicate":
        table.insert(2, table[1])
    elif bad == "truncated":
        table[1]["data"] = table[1]["data"][:-4]
    elif bad == "overflow":
        table[1]["size"] += 1
    elif bad == "base64":
        table[1]["data"] = "!" + table[1]["data"][1:]
    elif bad == "complete":
        table[-1]["total_chunks"] = 0
    elif bad == "incomplete":
        table.pop(-2)
    elif bad == "digest":
        live.flow = list(packets(b"x" * len(BODY)))
    elif bad == "reported":
        table[-1]["total_bytes"] += 1
    elif bad == "nil":
        table[1] = None
    elif bad in ("unsupported", "error"):
        live.status = "failed"
        live.code = 1404 if bad == "unsupported" else 1200
    elif bad == "switched":
        live.options["switch"] = True
    elif bad == "wrong_socket":
        live.ws.headers["X-Self-ID"] = "123"
    with pytest.raises(nv.VideoFetchError):
        asyncio.run(gv._read(live.event, live.clip))
    assert not live.reg._futures and len(live.actions) == 1


def test_cancellation_releases_only_own_pending_call(live):
    async def run():
        live.flow.clear()
        stranger = asyncio.get_running_loop().create_future()
        live.reg._futures[3] = stranger
        task = asyncio.create_task(nv.read_stream(live.event, REF))
        await asyncio.sleep(0)
        assert len(live.reg._futures) == 2
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert live.reg._futures == {3: stranger} and not stranger.done()
        stranger.cancel()

    asyncio.run(run())


def test_existing_sequence_collision_is_not_overwritten(live, monkeypatch):
    monkeypatch.setattr(nv.secrets, "randbelow", lambda n: 6)
    key = object()
    live.reg._futures[-7] = key
    with pytest.raises(nv.VideoFetchError, match="stream_busy"):
        asyncio.run(nv.read_stream(live.event, REF))
    assert live.reg._futures == {-7: key} and not live.requests


def test_replaced_callback_is_retained(live):
    live.options["reuse"] = object()
    assert asyncio.run(nv.read_stream(live.event, REF)) == BODY
    assert list(live.reg._futures.values()) == [live.options["reuse"]]


@pytest.mark.parametrize("error", [True, False])
def test_legacy_transport_without_real_seq(live, error):
    live.original.pop("real_seq")
    live.options["error"] = error
    live.options["inline"] = dict(base64=base64.b64encode(BODY).decode())
    assert asyncio.run(gv._read(live.event, live.clip)) == BODY
    assert [m["action"] for m in live.actions] == ["get_msg", "get_file"]
    assert len(live.requests) == int(error)
    assert all("anan_video" not in m["params"] for m in live.requests)
    assert not live.reg._futures


@pytest.mark.parametrize("bad", ["!", "e30=", base64.b64encode(b"x" * len(BODY)).decode()], ids=["invalid", "short", "different"])
def test_inline_requires_identical_content(bad):
    with pytest.raises(nv.VideoFetchError):
        nv.inline(REF, {"base64": bad})


def test_declared_oversize_skips_lookup(live):
    live.clip.part["file_size"] = gv.decoder.MAX_BYTES + 1
    with pytest.raises(gv.decoder.LimitExceeded):
        asyncio.run(gv._read(live.event, live.clip))
    assert not live.actions and not live.requests
