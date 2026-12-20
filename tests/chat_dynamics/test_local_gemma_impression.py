"""The local Gemma impression writer uses a bounded schema without altering other profiles."""
import asyncio
import copy
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.services import local_tasks as lt


def attempt(model, task, cut=False, fail=False):
    calls = []
    params = {"model": model, "api_base": "http://127.0.0.1:8085/v1", "id": lt.QWEN, "enable": True,
              "custom_extra_body": {"seed": 11, "response_format": {"type": "text"}}}
    before = copy.deepcopy(params)

    class Provider:
        provider_config = params

        async def text_chat(self, **kwargs):
            calls.append((self.provider_config["custom_extra_body"], kwargs))
            if fail:
                raise TimeoutError("unavailable")
            status = "length" if cut else "stop"
            return NS(raw_completion={"choices": [{"finish_reason": status}]}, completion_text="{}")

    ctx = NS(get_provider_by_id=lambda _: Provider())
    job = lt.structured(ctx, {"prompt": "材料", "system_prompt": "原有约束"}, task, {})
    if cut:
        with pytest.raises(ValueError, match="truncated"):
            asyncio.run(job)
    elif fail:
        with pytest.raises(TimeoutError):
            asyncio.run(job)
    else:
        asyncio.run(job)
    assert len(calls) == 1 and params == before
    body, kwargs = calls[0]
    assert kwargs["request_max_retries"] == 1 and kwargs["prompt"] == "材料" and kwargs["system_prompt"].startswith("原有约束")
    assert body["seed"] == 11 and body["max_tokens"] == lt.JSON_TASKS[task]
    return body["response_format"], kwargs["system_prompt"]


def test_impression_schema_bounds():
    fmt, sys = attempt(lt.GEMMA_MODEL, "member_impression")
    assert "只依据材料" in sys and "没有就用空数组" in sys
    assert fmt["type"] == "json_schema" and fmt["json_schema"]["strict"] is True
    schema = fmt["json_schema"]["schema"]
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"summary", "highlights", "aliases"}
    props = schema["properties"]
    h = props["highlights"]
    assert h["minItems"] == h["maxItems"] == 3 and h["items"]["additionalProperties"] is False
    assert set(h["items"]["required"]) == {"tag", "detail"}
    assert h["items"]["properties"]["tag"]["maxLength"] == 8
    assert h["items"]["properties"]["detail"]["maxLength"] == 48
    assert props["summary"]["maxLength"] == 80
    assert props["aliases"]["minItems"] == 0 and props["aliases"]["maxItems"] == 3
    assert props["aliases"]["items"]["maxLength"] == 18
    props["summary"]["maxLength"] = 10000
    other, _ = attempt(lt.GEMMA_MODEL, "member_impression")
    assert other["json_schema"]["schema"]["properties"]["summary"]["maxLength"] == 80


@pytest.mark.parametrize("model,task", [
    (lt.MODEL, "member_impression"), *[(lt.GEMMA_MODEL, key) for key in lt.JSON_TASKS if key != "member_impression"],
])
def test_no_impression_constraints_elsewhere(model, task):
    fmt, sys = attempt(model, task)
    assert fmt == {"type": "json_object"} and "没有就用空数组" not in sys


def test_still_rejects_truncation():
    attempt(lt.GEMMA_MODEL, "member_impression", cut=True)


def test_no_retry_on_timeout():
    attempt(lt.GEMMA_MODEL, "member_impression", fail=True)