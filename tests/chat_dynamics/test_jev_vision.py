import asyncio
import base64
import io
from types import SimpleNamespace as NS

import httpx
import pytest
from PIL import Image
from test_jev_backoff import answers, host, turn

from chat_dynamics.services.jev_vision import decision_images


def picture(color):
    stream = io.BytesIO()
    Image.new("RGB", (1024, 512), color).save(stream, "PNG")
    return {"bytes": stream.getvalue()}


def test_only_target_and_allowed_quote():
    inp = turn()
    inp.metadata["reply_image_attachments"] = ["quoted"]
    plan = NS(target_items=[NS(user_id="other", image_attachments=["other"]),
                            NS(user_id=inp.user_id, image_attachments=["current"])])
    node = NS(metadata={}, reply_to_id="")
    assert decision_images({}, plan, node, None, inp) == [("current", "current"), ("quote", "quoted")]
    for policy in ({"media_privacy_strict": True}, {"media_understand_reply_enabled": False}):
        assert not decision_images(policy, plan, node, None, inp)
    node.metadata["image_blocked"] = True
    assert not decision_images({}, plan, node, None, inp)


@pytest.mark.parametrize("mode", ["normal", "disabled", "remote", "invalid", "rejected", "broken"])
def test_visual_decision_and_text_fallback(mode):
    calls = []

    async def post(url, *, json):
        calls.append(json)
        if "images" in json:
            if mode == "rejected":
                return httpx.Response(400)
            if mode == "invalid":
                return httpx.Response(200, json={"answers": {}})
        return httpx.Response(200, json={"answers": answers(json["questions"])})

    domain = "example.invalid" if mode == "remote" else "host.docker.internal"
    provider = NS(id="mm", model="jev-multimodal-test", is_systemone_provider=True,
                  base_url=f"http://{domain}:9931/v1/systemone", client=NS(post=post))
    judge, _, _ = host(provider)
    judge.configure_from_mapping({"jev_vision_enabled": mode != "disabled", "decision_provider": "mm"}, "jev")
    inp = turn()
    inp.text = "[图片]"
    first = picture("red")
    inp.metadata["_jev_images"] = [("current", first), ("current", first), ("quote", picture("blue")),
                                    ("quote", picture("green"))]
    if mode == "broken":
        inp.metadata["_jev_images"] = [("current", {"bytes": b"broken"})]
    assert asyncio.run(judge(inp)).should_reply
    assert len(calls) == (2 if mode in {"invalid", "rejected"} else 1)
    if mode in {"normal", "rejected", "invalid"}:
        assert calls[0]["state"]["image_sources"] == ["current", "quote"]
        assert len(calls[0]["images"]) == 2
        raw = base64.b64decode(calls[0]["images"][0].split(",")[1])
        assert Image.open(io.BytesIO(raw)).size == (512, 256)
    if mode != "normal":
        assert "images" not in calls[-1] and "image_sources" not in calls[-1]["state"]
