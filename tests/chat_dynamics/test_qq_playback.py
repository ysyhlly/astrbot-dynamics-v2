"""Linux QQ originals and server-selected HEVC to AVC playback variants."""

from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.services import napcat_video as nv
from chat_dynamics.services import qq_playback as pp

ORIGINAL = b"original example"
DIGEST = hashlib.md5(ORIGINAL).hexdigest()
UUID = "197aab42-c216-4411-a14b-d743f75e43f1.mp4"
PATH = "/root/.config/QQ/nt_qq_" + "a" * 32 + "/nt_data/Video/2026-12/Ori/" + DIGEST + ".mp4"
BASE = "https://multimedia.nt.qq.com.cn:443/download?appid=1415&"
AVC = BASE + "format=t264&orgfmt=t265&spec=200300&rkey=" + "X" * 24
ORIG = BASE + "format=origin&orgfmt=t264&spec=0&rkey=" + "Y" * 24
DATA = b"\x00\x00\x00\x18ftypisom" + b"0" * 20 + b"moovavc1mdat"
NAME = DIGEST + ".mp4"


def make_part(url=PATH, name=NAME):
    return dict(file=name, url=url, file_size=str(len(ORIGINAL)))


@pytest.fixture
def case(monkeypatch):
    sock = NS(headers={"X-Self-ID": "41"})
    e = NS(bot=NS(_wsr_api_clients={"41": sock}), get_self_id=lambda: "41", get_platform_name=lambda: "aiocqhttp")
    part = make_part()
    clip = NS(
        part=part, focus="video", multiple=False, denied=False, source="101", author="13", scope=("app", "512", "12")
    )
    meta = dict(
        real_seq="256",
        message_id=101,
        group_id=512,
        user_id=13,
        self_id=41,
        message_type="group",
        sender={"user_id": 13},
    )
    tag = dict(bot="41", group="512", sender="13", message="101", sequence="256")
    monkeypatch.setattr(nv, "request_scope", lambda *a: tag)
    c = NS(
        event=e,
        socket=sock,
        clip=clip,
        fresh=make_part(AVC),
        meta=meta,
        next_part=make_part(AVC + "2"),
        next_meta=meta.copy(),
        requests=[],
        calls=0,
        outputs=[DATA, DATA],
        stream=None,
    )

    async def stream(*a, **kw):
        if c.stream:
            return c.stream
        raise nv.VideoFetchError("napcat_download_failed")

    monkeypatch.setattr(nv, "read_stream", stream)

    async def download(url, *, playback):
        c.requests.append((url, playback))
        answer = c.outputs.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    async def refresh():
        c.calls += 1
        if c.calls > 1:
            return None
        return c.next_part, c.next_meta

    def run():
        return asyncio.run(pp.read(c.event, c.clip, (c.fresh, c.meta), refresh=refresh, download=download))

    c.run = run
    return c


def test_checked_rendition(case):
    assert case.run() == DATA
    assert case.requests == [(AVC, "h264"), (AVC + "2", "h264")] and case.calls == 1


def test_native_stream_first(case):
    case.fresh = make_part()
    case.stream = ORIGINAL
    assert case.run() == ORIGINAL and not case.requests


def test_missing_path_uses_revalidated_cdn(case):
    case.fresh = make_part()
    case.outputs = [ORIGINAL]
    case.next_part = make_part(ORIG)
    assert case.run() == ORIGINAL
    assert case.requests == [(ORIG, "original")]


@pytest.mark.parametrize("order", ["direct", "refreshed", "later"])
def test_uuid_requires_cache_digest_and_size(case, order):
    case.clip.part = make_part(ORIG if order != "refreshed" else PATH, UUID)
    case.fresh = make_part(ORIG if order != "direct" else PATH, UUID)
    case.next_part = make_part(PATH, UUID)
    case.outputs = [ORIGINAL]
    assert case.run() == ORIGINAL
    assert case.requests == [(ORIG, "original")]
    assert case.calls == int(order == "later")


@pytest.mark.parametrize(
    "url",
    [
        AVC.replace("https://", "http://"),
        AVC.replace("443", "8443"),
        AVC.replace("443", "443:443"),
        AVC.replace(".cn:443", ".cn.invalid:443"),
        AVC.replace("https://", "https://u@"),
        AVC + "#bad",
        AVC + "&format=origin",
        AVC + "&rkey=abc",
        AVC.replace("200300", "200309"),
        AVC.replace("orgfmt=t265", "orgfmt=t264"),
        AVC.replace("1415", "1406"),
        AVC.replace("/download", "/other"),
        AVC.replace(":443", "\\a"),
        "http://localhost:6185/api/file/fake",
        "file:///etc/hosts",
        "",
        None,
        {},
        123,
    ],
)
def test_unrecognized_ticket_cannot_authorize_playback(url):
    assert not pp._playback(url)


@pytest.mark.parametrize(
    "field", ["self_id", "group_id", "message_id", "real_seq", "user_id", "message_type", "sender"]
)
def test_refresh_identity_change_stops_download(case, field):
    case.next_meta[field] = {"user_id": 54} if field == "sender" else "999"
    with pytest.raises(nv.VideoFetchError):
        case.run()
    assert case.requests == [(AVC, "h264")]


@pytest.mark.parametrize(
    "which",
    [
        "wrong_name",
        "wrong_size",
        "missing_size",
        "wrong_hash",
        "traversal",
        "different",
        "bad_header",
        "stale",
        "denied",
        "multiple",
        "socket",
        "changed_data",
        "invalid_data",
        "missing_digest",
        "uuid_bad_digest",
        "cancel",
    ],
)
def test_fail_closed(case, which):
    if which == "wrong_name":
        case.fresh["file"] = "b" * 32 + ".mp4"
    if which == "wrong_size":
        case.next_part["file_size"] = "3"
    if which == "missing_size":
        case.fresh.pop("file_size")
    if which == "wrong_hash":
        case.next_part["file_md5"] = "0" * 32
    if which == "traversal":
        case.clip.part["url"] = PATH.replace("/Ori/", "/Ori/../../")
    if which == "different":
        case.clip.part["url"] = PATH.replace(DIGEST, "0" * 32)
    if which == "bad_header":
        case.socket.headers = {"X-Self-ID": "55"}
    if which == "stale":
        case.next_part["url"] = AVC
    if which == "denied":
        case.clip.denied = True
    if which == "multiple":
        case.clip.multiple = True
    if which == "socket":
        case.event.bot._wsr_api_clients.clear()
    if which == "changed_data":
        case.outputs[1] += b"!"
    if which == "invalid_data":
        case.outputs[0] = b"<html>denied</html>"
    if which == "missing_digest":
        case.clip.part = case.fresh = case.next_part = make_part(ORIG, UUID)
    if which == "uuid_bad_digest":
        case.clip.part = make_part(PATH, UUID)
        case.fresh = make_part(ORIG, UUID)
        case.outputs = [b"x" * len(ORIGINAL)]
    if which == "cancel":
        case.outputs = [asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError if which == "cancel" else nv.VideoFetchError):
        case.run()
    if which == "cancel":
        assert len(case.requests) == 1 and case.calls == 0


@pytest.mark.parametrize("field", ["size", "x-spec", "content-range", "content-type", "mode", "zero"])
def test_validate_http_metadata(field):
    h = {"size": "42", "x-spec": "200300", "content-range": "bytes 0-41/42", "content-type": "video/mp4"}
    pp.check_response(h, "42", "h264")
    if field in h:
        h[field] = "unexpected"
    with pytest.raises(nv.VideoFetchError):
        pp.check_response(h, "0" if field == "zero" else "42", "original" if field == "mode" else "h264")


def test_same_original_path_proves_checked_reread(case):
    case.next_part = make_part()
    assert case.run() == DATA
    assert case.requests == [(AVC, "h264"), (AVC, "h264")] and case.calls == 1


@pytest.mark.parametrize("problem", ["other_origin", "other_socket", "changed_size", "corrupted", "other_sender"])
def test_re_read_still_rejects_changes(case, problem):
    case.next_part = make_part()
    if problem == "other_origin":
        case.next_part["url"] = PATH.replace(DIGEST, "c" * 32)
    if problem == "other_socket":
        case.socket.headers["X-Self-ID"] = "49"
    if problem == "changed_size":
        case.next_part["file_size"] = "99"
    if problem == "corrupted":
        case.outputs[1] = DATA + b"?"
    if problem == "other_sender":
        case.next_meta["user_id"] = 9989
    with pytest.raises(nv.VideoFetchError):
        case.run()


def test_default_https_port_original_gets_verified(case):
    case.clip.part = make_part(ORIG)
    case.fresh = make_part(ORIG)
    case.outputs = [ORIGINAL]
    assert case.run() == ORIGINAL
    assert case.requests == [(ORIG, "original")]


def test_keep_windows_original_path():
    assert not pp.candidate(make_part("C:\\QQ\\" + NAME), make_part(ORIG))
