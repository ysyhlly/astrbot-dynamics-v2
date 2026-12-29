"""Multi-plugin model switching using real stores, no credentials or live network calls."""
from __future__ import annotations

import asyncio
import copy
import json
import re
from types import SimpleNamespace as NS

import pytest

from chat_dynamics.main import ChatDynamicsPlugin
from chat_dynamics.sdk import get_hub, model_profiles, reset_hub
from chat_dynamics.services import model_plan as mp
from chat_dynamics.services.console_ops import load_full_core_config, save_full_core_config
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_world.runtime import DynamicsWorldRuntime
from visual_media.runtime import VisualMediaRuntime

BASE = "/api/dynamics/core/model-center"
LOCAL = model_profiles.DEFAULT_ID
WORLD = mp.WORLD + ".review_provider"
MEM = mp.MEMORY + ".feedback_eval_provider_id"


def provider(pid, url="https://example.invalid/v1", model="reader", **opts):
    cfg = dict(id=pid, api_base=url, model=model, enable=True, api_key="NEVER-RETURN-THIS")
    cfg.update(opts)
    return NS(provider_config=cfg, client=NS(base_url=url))


def context():
    chat = {
        "a": provider("a", modalities=["text", "tool_use"]),
        "b": provider("b", modalities=["text"]),
        "c": provider("c", "https://review.invalid/v1"),  # Independent review must use a distinct service.
        LOCAL: provider(LOCAL, "http://127.0.0.1:8085/v1", model_profiles.GEMMA_MODEL,
                        modalities=["text", "image", "tool_use"], provider_source_id="localhost"),
        "loop": provider("loop", "http://localhost:8123/v1", provider_source_id="mine"),
        "bad": provider("bad", enable=False),
    }
    decision = provider("decision")
    decision.ask = lambda *a: None
    rank = provider("rank")
    rank.rerank = lambda *a: []
    embed = provider("embed")
    embed.get_embeddings = lambda *a: []
    all_models = {**chat, "decision": decision, "rank": rank, "embed": embed}

    async def blocked(*a, **kw):
        raise AssertionError("Unexpected provider request")

    return NS(get_all_providers=lambda: list(chat.values()), get_all_decision_providers=lambda: [decision],
              get_all_rerank_providers=lambda: [rank], get_all_embedding_providers=lambda: [embed],
              get_provider_by_id=all_models.get, models=all_models, llm_generate=blocked,
              platform_manager=NS(platform_insts=[]))


def boot(tmp_path, ctx):
    return ChatDynamicsPlugin(ctx, dict(reply_provider="a", takeover_groups=["qa:GroupMessage:7"],
                                       decision_provider="decision", rerank_provider="rank"),
                              data_dir=tmp_path / "core", idle_tick_interval=999)


def companions(tmp_path, ctx):
    memory = DynamicsMemoryPlugin(ctx, {k: "a" for k, role in mp._CATALOG[mp.MEMORY].items() if role[1] in mp.TEXT},
                                  data_dir=tmp_path / "mem")
    world = DynamicsWorldRuntime(db_path=tmp_path / "world.db", config=dict(
        narrative_provider_id="a", analysis_provider="a", review_provider="c", allow_same_provider_for_review=False))
    visual = VisualMediaRuntime(tmp_path / "visual", {"vision_provider_id": "a", "character_check_provider": "a"})
    visual.start()
    return memory, world, visual


@pytest.fixture
def stack(tmp_path):
    reset_hub()
    ctx = context()
    core = boot(tmp_path, ctx)
    save_full_core_config(core.scheduler, dict(private_reply_provider_id="a", decision_llm_provider="a", vision_provider="a"))
    mem, world, visual = companions(tmp_path, ctx)
    env = NS(core=core, center=core.web_host.model_center, ctx=ctx, m=mem, w=world, v=visual, path=tmp_path)
    try:
        yield env
    finally:
        env.v.stop()
        env.w.dispose()
        env.m.dispose()
        asyncio.run(env.core.terminate())
        reset_hub()


def dispatch(s, path=BASE, data=None, expected=200):
    status, result = asyncio.run(s.core.web_host.dispatch_http("POST" if data is not None else "GET", path, body=data))
    assert status == expected, (status, result)
    return result


def choose(s, template=None, **changes):
    info = dispatch(s)
    form = next(t["form"] for t in info["templates"] if t["id"] == template) if template else info["form"]
    return {"revision": info["revision"], "form": {**form, **changes}, "template": template}


def approve(s, req, **extra):
    report = dispatch(s, BASE + "/preview", req)
    assert not report["blocked"], report
    return dispatch(s, BASE + "/apply", dict(req, ticket=report["ticket"], confirm=True, **extra))


def test_local_text_enforced_at_call_time_and_restores_main(stack):
    s = stack
    approve(s, choose(s, main="b"))
    req = choose(s, "local")
    assert s.center.preview(req)["blocked"]  # Existing independent review remains pinned to c.
    req["form"]["links"][WORLD] = "follow"
    s.w.config_service.update({"allow_same_provider_for_review": True})
    req["revision"] = dispatch(s)["revision"]
    req.pop("template")
    info = approve(s, req)
    assert info["form"]["local_text"]
    assert s.core.scheduler.resolve_reply_provider_id(is_private=True) == LOCAL
    assert s.m.runtime.feedback_eval._select_provider_id() == LOCAL
    assert s.w.horizons.review_provider == LOCAL
    assert s.v.config["vision_provider_id"] == LOCAL
    assert next(t["form"]["main"] for t in info["templates"] if t["id"] == "economy") == "b"
    calls = []

    async def track(**kw):
        calls.append(kw["chat_provider_id"])
        raise RuntimeError("no network")
    s.ctx.llm_generate = track
    s.ctx.get_config = lambda **kw: {"provider_settings": {"fallback_chat_models": ["a"]}}
    with pytest.raises(ValueError):
        asyncio.run(s.m.handle.llm.chat("test", provider_id="loop"))
    with pytest.raises(ValueError):
        asyncio.run(s.core.handle.llm.chat("test", provider_id="a", umo="qa:FriendMessage:1"))
    assert not calls
    with pytest.raises(RuntimeError):
        asyncio.run(s.core.handle.llm.chat("test", provider_id=LOCAL, umo="qa:FriendMessage:1"))
    assert calls == [LOCAL]
    s.ctx.models[LOCAL].client.base_url = "https://remote.invalid/v1"
    with pytest.raises(ValueError):
        asyncio.run(s.core.handle.llm.chat("test", provider_id=LOCAL))
    assert calls == [LOCAL]


@pytest.mark.parametrize("preset", ["quality", "economy"])
def test_panel_exits_unedited_local_template_to_same_main_as_command(stack, preset):
    s = stack
    approve(s, choose(s, main="b"))
    s.w.config_service.update({"allow_same_provider_for_review": True})
    local = choose(s, "local")
    local["form"]["links"][WORLD] = "follow"
    local.pop("template")
    info = approve(s, local)
    req = choose(s, preset)
    assert req["form"]["main"] == "b"
    command = dispatch(s, BASE + "/preview", req)
    req["template_base"] = info["form"]
    assert dispatch(s, BASE + "/preview", req)["ticket"] == command["ticket"]
    assert approve(s, req)["form"]["main"] == "b"


def test_preview_detects_runtime_change_and_reload(stack):
    s = stack
    req = choose(s, main="b")
    preview = s.center.preview(req)
    s.w.config_service.update({"narrative_provider_id": "c"})
    with pytest.raises(ValueError, match="重新预览"):
        s.center.commit({**req,"ticket":preview["ticket"],"confirm":True})
    assert not s.center.overview()["active"]
    assert s.w.clock.narrative_provider_id == "c"
    req = choose(s, main="b")
    s.v.stop()
    s.v = VisualMediaRuntime(s.path/"visual", {"vision_provider_id":"a","character_check_provider":"a"})
    s.v.start()
    with pytest.raises(ValueError):
        s.center.preview(req)


def test_model_center_without_companions_and_hot_load(tmp_path):
    reset_hub()
    ctx = context()
    core = boot(tmp_path, ctx)
    try:
        center = core.web_host.model_center
        info = center.overview()
        assert len(info["tasks"]) == 8
        req = dict(revision=info["revision"], form={**info["form"],"main":"b"})
        report = center.preview(req)
        assert not report["blocked"] and "vision" not in {c["role"] for c in report["changes"]}
        center.commit({**req,"ticket":report["ticket"],"confirm":True})
        mem = DynamicsMemoryPlugin(ctx, {"feedback_eval_provider_id":"c"}, data_dir=tmp_path/"mem")
        try:
            assert mem.runtime.feedback_eval._select_provider_id() == "c"
            assert len(center.overview()["tasks"]) == 15
        finally:
            mem.dispose()
    finally:
        asyncio.run(core.terminate())
        reset_hub()


def test_profile_in_use_protected_and_supported_candidate(stack):
    s = stack
    entry = next(p for p in dispatch(s)["pools"]["chat"] if p["id"]=="loop")
    local = dispatch(s, "/api/dynamics/core/local-models")
    data = {"profiles":[{**entry["candidate"],"capabilities":["text","structured"]}],
            "revision":local["revision"], "confirm":True}
    saved = dispatch(s,"/api/dynamics/core/local-models",data)
    assert next(p for p in dispatch(s)["pools"]["chat"] if p["id"]=="loop")["registered"]
    approve(s, choose(s, main="loop"))
    dispatch(s, "/api/dynamics/core/local-models", dict(revision=saved["revision"], profiles=[],confirm=True),400)
    assert model_profiles.supports("loop","structured")


def test_changed_provider_selection_rejected_if_pool_only_looks_local(stack):
    s = stack
    s.ctx.models["loop"].provider_config["type"]="openai_responses"
    info = dispatch(s)
    loop = next(p for p in info["pools"]["chat"] if p["id"]=="loop")
    assert not loop["registered"] and not loop["candidate"]
    s.ctx.models[LOCAL].provider_config["proxy"]="http://proxy.invalid"
    data = dispatch(s)
    assert not any(m["id"]==LOCAL for m in data["pools"]["chat"])
    assert all(t["missing"] for t in data["templates"] if t["id"]!="quality")
    with pytest.raises(ValueError):
        s.center.preview(choose(s,"economy"))


def test_model_change_keeps_local_module_configs_and_prevents_unsafe_reset(stack):
    s = stack
    info = approve(s, choose(s, "economy"))
    before = s.w.store.get_config_overrides()
    with pytest.raises(ValueError):
        s.w.config_service.reset()
    assert s.w.store.get_config_overrides()==before
    with pytest.raises(ValueError):
        s.v.update_config({"reset":True})
    dispatch(s, "/api/dynamics/memory/config", {"reset":True},400)
    dispatch(s, "/api/dynamics/core/config/reset", {"reset":True},400)
    assert s.v.config["vision_provider_id"]==LOCAL
    raw = json.loads((s.path/"visual"/"visual_config.json").read_text(encoding="utf-8-sig")) if (s.path/"visual"/"visual_config.json").exists() else {}
    assert raw.get("vision_provider_id") != LOCAL
    assert info["active"]


def test_preview_rejects_attempt_to_disable_protected_core(stack):
    s = stack
    save_full_core_config(s.core.scheduler, {"core_local_text":True})
    req = choose(s,main="b")
    assert any("本机限制" in err for err in s.center.preview(req)["blocked"])
    assert s.core.scheduler.runtime_tuning["core_local_text"]


def test_runtime_activation_failure_rolls_back_already_updated_companions(stack, monkeypatch):
    s = stack
    layer = get_hub().model_routes.members[mp.VISUAL]
    original = layer._activate

    def reject(patch):
        if patch.get("vision_provider_id")==LOCAL:
            raise RuntimeError("unavailable")
        return original(patch)

    monkeypatch.setattr(layer, "_activate", reject)
    req = choose(s,"economy")
    with pytest.raises(RuntimeError):
        s.center.commit({**req,"ticket":s.center.preview(req)["ticket"],"confirm":True})
    assert s.m.runtime.feedback_eval._select_provider_id() == "a"
    assert s.w.clock.narrative_provider_id == "a"
    assert s.core.store.get_kv("models_center_v1", None) is None


def test_saved_selection_is_applied_when_companions_load_after_core(stack):
    s = stack
    approve(s, choose(s, "economy"))
    s.v.stop()
    s.w.dispose()
    s.m.dispose()
    asyncio.run(s.core.terminate())
    reset_hub()
    s.core = boot(s.path,s.ctx)
    s.center = s.core.web_host.model_center
    assert s.center.overview()["active"] and s.center.overview()["warnings"]
    s.m, s.w, s.v = companions(s.path, s.ctx)
    assert s.w.horizons.analysis_provider == s.m.runtime.feedback_eval._select_provider_id() == LOCAL
    assert s.v.generation.checker.provider_id == LOCAL
    assert s.core.scheduler.resolve_reply_provider_id(is_private=True) == "a"
    assert s.w.horizons.review_provider == "c"
    assert len(s.center.overview()["tasks"]) == 21


def test_vision_only_profile_and_explicit_specialization(stack):
    s = stack
    candidate = s.ctx.models["loop"]
    candidate.provider_config["modalities"]=["image"]
    detail = dict(provider_id="loop",model="reader",provider_source_id="mine",port=8123,capabilities=["vision"])
    model_profiles.set_profiles([detail])
    info = dispatch(s)
    found = next(p for p in info["pools"]["chat"] if p["id"]=="loop")
    assert not found["text"] and found["vision"]
    assert s.center.preview(choose(s, main="loop"))["blocked"]
    approve(s, choose(s,vision="loop"))
    assert s.v.config["vision_provider_id"] == "loop"
    assert s.core.scheduler.config.reply_provider == "a"


def test_local_template_does_not_enforce_global_sdk_policy_on_other_plugins(stack):
    s = stack
    s.w.config_service.update({"allow_same_provider_for_review":True, "review_provider":"a"})
    info = approve(s, choose(s,"local"))
    assert info["form"]["local_text"]
    other = get_hub().register_extension("other", "1.0")
    calls = []

    async def track(**kw):
        calls.append(kw["chat_provider_id"])
        return "ok"

    s.ctx.llm_generate = track
    try:
        assert asyncio.run(other.llm.chat("sample", provider_id="a")) == "ok"
        with pytest.raises(ValueError):
            asyncio.run(s.m.handle.llm.chat("sample", provider_id="a"))
        assert calls == ["a"]
    finally:
        other.dispose()


def test_cold_restart_then_back_to_quality_and_restore_all(stack):
    s = stack
    s.w.config_service.update({"allow_same_provider_for_review":True,"review_provider":"a"})
    first = approve(s,choose(s,main="b"))
    assert first["form"]["main"] == "b"
    local = approve(s,choose(s,"local"))
    assert local["form"]["main"]==LOCAL
    asyncio.run(s.core.terminate())
    s.core = boot(s.path,s.ctx)
    s.center=s.core.web_host.model_center
    assert s.core.scheduler.runtime_tuning["_models_local_text"]
    quality = approve(s,choose(s,"quality"))
    assert quality["form"]["main"]==s.core.scheduler.config.reply_provider=="b"
    assert not s.core.scheduler.runtime_tuning["_models_local_text"]
    approve(s,dict(action="release",revision=quality["revision"]))
    assert s.core.scheduler.config.reply_provider==s.m.runtime.feedback_eval._select_provider_id()=="a"


def test_rollback_without_unloaded_optional_extension(stack):
    s=stack
    approve(s,choose(s,"economy"))
    s.v.stop()
    info = dispatch(s)
    assert any("未加载" in line for line in info["warnings"])
    assert s.center.preview(choose(s,main="b"))["blocked"]
    info = approve(s, dict(action="release", revision=info["revision"]))
    assert not info["active"] and not get_hub().model_routes.layers


def test_profile_and_scheme_do_not_expose_service_secrets(stack):
    s=stack
    for pid in ["https://foo.invalid/test","key=fake","sk-notavalidkeybutlongenough","x#private","x?abc=def"]:
        with pytest.raises(ValueError):
            s.center.preview(choose(s,main=pid))
    with pytest.raises(ValueError):
        s.center.preset(dict(revision=dispatch(s)["revision"],confirm=True,name="__proto__",form=choose(s)["form"]))
    s.ctx.models["b"].provider_config["model"]="https://example.invalid/private"
    public = json.dumps(dispatch(s))
    assert "https://" not in public and "NEVER-RETURN-THIS" not in public


def test_overview_safe_and_precise(stack):
    info = dispatch(stack)
    assert len(info["tasks"]) == 21 and not info["active"]
    assert info["form"]["links"][WORLD] == "native"
    assert info["repeated"] >= 8
    assert {p["id"] for p in info["pools"]["chat"]} == {"a", "b", "c", LOCAL, "loop"}
    out = json.dumps(info)
    assert "NEVER-RETURN-THIS" not in out and "127.0.0.1" not in out and "example.invalid" not in out
    loop = next(p for p in info["pools"]["chat"] if p["id"] == "loop")
    assert loop["local"] and not loop["registered"] and loop["candidate"]["port"] == 8123
    assert loop["candidate"]["provider_source_id"] == "mine"
    assert next(p for p in info["pools"]["chat"] if p["id"] == LOCAL)["vision"]
    assert next(p for p in info["pools"]["chat"] if p["id"] == "b")["tools"] is False
    assert set(info["pools"]) == {"chat", "decision", "embedding", "rerank"}
    assert info["warnings"] and stack.core.store.get_kv("models_center_v1", None) is None


def test_astra_capability_follows_selected_provider_not_its_id(stack):
    selected = stack.ctx.models["b"]
    selected.provider_config.update(type="openai_responses", model="tenant/gpt-6.3-astra",
                                    provider_source_id="edge", modalities=["text", "image"])
    selected.chosen_api_key = "test-only"
    save_full_core_config(stack.core.scheduler, dict(vision_provider="b", astra_vision_scope="groups",
                                                    media_privacy_strict=False, media_understand_reply_enabled=True))
    info = dispatch(stack)
    item = next(p for p in info["pools"]["chat"] if p["id"] == "b")
    assert item["astra_vision"] and not item["vision"]
    assert any("已允许 Astra" in line for line in info["warnings"])
    assert "example.invalid" not in json.dumps(info) and "test-only" not in json.dumps(info)
    assert any("Astra" in line for line in stack.center.preview(choose(stack))["notes"])
    selected.client.base_url = "https://changed.invalid/v1"
    assert any("未通过 Astra" in line for line in dispatch(stack)["warnings"])


def test_preview_apply_switch_release_and_audit(stack):
    s = stack
    sc = s.core.scheduler
    before = load_full_core_config(sc)
    req = choose(s, "economy")
    assert req["form"]["vision"] == LOCAL
    draft = dispatch(s, BASE + "/preview", req)
    assert sc.config.reply_provider == "a" and s.m.config["feedback_eval_provider_id"] == "a"
    assert s.w.horizons.analysis_provider == "a"
    assert s.v.config["vision_provider_id"] == "a"
    dispatch(s, BASE + "/apply", req, 400)
    dispatch(s, BASE + "/apply", dict(req, ticket=draft["ticket"], confirm=1), 400)
    info = approve(s, req)
    assert info["title"] == "性价比优先"
    assert sc.config.reply_provider == "a"
    assert sc.runtime_tuning["vision_provider"] == LOCAL
    assert sc.decider.decision_llm_provider == LOCAL and sc.config.decision_provider == "decision"
    assert s.w.horizons.analysis_provider == s.w.clock.narrative_provider_id == LOCAL
    assert s.w.horizons.review_provider == "c"
    assert s.v.generation.checker.provider_id == LOCAL and s.v.config["vision_provider_id"] == LOCAL
    assert s.m.runtime.feedback_distill._select_provider_id() == LOCAL
    assert s.m.runtime.impression_service.config["provider_settings_background_llm_provider_id"] == LOCAL
    assert s.m.runtime.chronicle_service.config["chronicle_llm_provider_id"] == LOCAL
    assert s.core.store.list_audit(domain="core", limit=10)[0]["action"] == "model_switch"
    dispatch(s, BASE + "/apply", dict(req, ticket=draft["ticket"], confirm=True), 400)
    req = choose(s, main="b")
    info = approve(s, req)
    assert sc.resolve_reply_provider_id() == sc.resolve_reply_provider_id(is_private=True) == "b"
    assert sc.decider.decision_llm_provider == LOCAL
    info = approve(s, dict(action="undo", revision=info["revision"]))
    assert sc.config.reply_provider == "a" and s.w.horizons.analysis_provider == LOCAL
    assert info["title"] == "性价比优先" and not info["previous"]
    info = approve(s, dict(action="release", revision=info["revision"]))
    assert not info["active"]
    assert load_full_core_config(sc) == before
    assert s.m.runtime.feedback_eval._select_provider_id() == s.v.generation.checker.provider_id == "a"
    assert s.w.horizons.analysis_provider == "a" and s.w.horizons.review_provider == "c"


def test_native_model_and_unrelated_settings_survive_reload(stack):
    s = stack
    original = s.core.store.get_kv("full_config")
    info = approve(s, choose(s, main="b"))
    assert info["active"]
    dispatch(s, "/api/dynamics/core/config", {"presence_knob":"lively"})
    dispatch(s, "/api/dynamics/core/config", {"reply_provider":"c"}, 400)
    dispatch(s, "/api/dynamics/memory/config", {"config":{"feedback_eval_provider_id":"c"}}, 400)
    dispatch(s, "/api/dynamics/memory/config", {"config":{"feedback_eval_provider_id":"b","feedback_distill_min_cases":14}})
    s.w.config_service.update({"analysis_provider": "b", "horizons_daily_read_limit": 5})
    s.v.update_config({"character_check_enabled": False})
    assert s.m.runtime.feedback_eval._select_provider_id() == "b"
    assert s.m.store.get_setting("plugin_config", {}).get("feedback_eval_provider_id") is None
    assert s.w.store.get_config_overrides().get("analysis_provider") is None
    assert s.core.store.get_kv("full_config")["private_reply_provider_id"] == original["private_reply_provider_id"]
    assert s.core.store.load_config_override().get("reply_provider") is None
    asyncio.run(s.core.terminate())
    assert s.w.horizons.analysis_provider == "a" and s.m.runtime.feedback_distill._select_provider_id() == "a"
    s.core = boot(s.path, s.ctx)
    assert s.core.scheduler.config.reply_provider == s.w.horizons.analysis_provider == "b"
    assert s.core.scheduler.config.presence_knob == "lively"
    s.m.dispose()
    s.m = DynamicsMemoryPlugin(s.ctx, dict(feedback_eval_provider_id="a"), data_dir=s.path / "mem")
    assert s.m.runtime.feedback_eval._select_provider_id() == "b"
    assert s.m.config["feedback_distill_min_cases"] == 14
    info = approve(s, {"action": "undo", "revision": dispatch(s)["revision"]})
    assert not info["active"] and s.m.runtime.feedback_eval._select_provider_id() == "a"
    assert s.core.scheduler.config.presence_knob == "lively"


def test_manual_exceptions_and_saved_presets(stack):
    s = stack
    form = choose(s, main="b")["form"]
    form["links"][MEM] = "fixed:c"
    form["links"][mp.PRIVATE] = "native"
    initial = dispatch(s)
    req = dict(form=form, name="周末", revision=initial["revision"], confirm=True)
    info = dispatch(s, BASE + "/presets", req)
    assert s.core.scheduler.config.reply_provider == "a" and info["presets"]["周末"] == form
    dispatch(s, BASE + "/presets", req, 400)
    saved = approve(s, {"revision": info["revision"], "form": form})
    assert saved["title"] == "周末"
    assert s.core.scheduler.resolve_reply_provider_id(is_private=True) == "a"
    assert s.m.runtime.feedback_eval._select_provider_id() == "c"
    assert s.w.horizons.analysis_provider == "b"
    after = dispatch(s, BASE + "/presets", {"action":"delete","revision":saved["revision"], "name":"周末","confirm":True})
    assert not after["presets"] and s.core.scheduler.config.reply_provider == "b"


def test_rejected_confirmations_and_stale_preview(stack):
    s = stack
    req = choose(s, main="b")
    draft = dispatch(s, BASE + "/preview", req)
    altered = dict(req, form={**req["form"],"main":"c"}, confirm=True, ticket=draft["ticket"])
    dispatch(s, BASE + "/apply", altered, 400)
    req.update(ticket=draft["ticket"], confirm=True)
    s.ctx.models["b"].provider_config["enable"] = False
    dispatch(s, BASE + "/apply", req, 400)
    assert s.core.scheduler.config.reply_provider == "a"
    assert dispatch(s, BASE + "/preview", choose(s, main="b"))["blocked"]
    assert dispatch(s, BASE + "/preview", choose(s, main="rank"))["blocked"]
    assert dispatch(s, BASE + "/preview", choose(s, vision="b"))["blocked"]
    assert dispatch(s, BASE + "/preview", choose(s, main="loop", local_text=True))["blocked"]
    assert dispatch(s, BASE + "/preview", choose(s, decision="a"))["blocked"]
    assert dispatch(s, BASE + "/preview", choose(s, rerank="embed"))["blocked"]


def test_transaction_restores_every_subscriber_on_write_error(stack, monkeypatch):
    s = stack
    req = choose(s, "economy")
    draft = s.center.preview(req)
    before = load_full_core_config(s.core.scheduler)

    def fail(*args, **kwargs):
        raise RuntimeError("write failed")

    monkeypatch.setattr(s.core.web_host, "record_audit", fail)
    with pytest.raises(RuntimeError):
        s.center.commit(dict(req, ticket=draft["ticket"], confirm=True))
    assert load_full_core_config(s.core.scheduler) == before
    assert s.m.runtime.feedback_eval._select_provider_id() == s.w.horizons.analysis_provider == "a"
    assert s.v.config["vision_provider_id"] == "a"
    assert s.core.store.get_kv("models_center_v1", None) is None


def test_embedding_confirmation_and_existing_index_guard(stack):
    s = stack
    req = choose(s, embedding="embed")
    draft = s.center.preview(req)
    assert draft["embedding_change"]
    dispatch(s, BASE + "/apply", dict(req, ticket=draft["ticket"], confirm=True), 400)
    approve(s, req, confirm_embedding=True)
    assert s.v.library.embedding_provider_id == "embed"
    assert s.m.runtime.recall_service.config["embedding_provider_id"] == "embed"
    layer = get_hub().model_routes.members[mp.MEMORY]
    layer._indexed = lambda: True
    back = s.center.preview(dict(action="undo", revision=dispatch(s)["revision"]))
    assert back["blocked"] and "索引" in back["blocked"][0]


def test_independent_review_no_silent_bypass(stack):
    req = choose(stack, main="b")
    req["form"]["links"][WORLD] = "follow"
    assert "独立审查" in stack.center.preview(req)["blocked"][0]
    req["form"]["links"][WORLD] = "fixed:c"
    approve(stack, req)
    assert stack.w.horizons.review_provider == "c"


def test_command_session_bound_expiring_confirmation(stack, monkeypatch):
    s = stack

    def run(arg, uid="u", room="7", admin=True):
        e = NS(is_admin=lambda: admin, get_sender_id=lambda:uid, get_self_id=lambda:"bot", get_group_id=lambda:room,
               unified_msg_origin=f"qa:GroupMessage:{room}", message_str="/群间模型 " + arg,
               get_messages=lambda:[], plain_result=str)

        async def collect():
            return [v async for v in s.core.cmd_models(e)]
        return asyncio.run(collect())[0]

    assert "仅 AstrBot" in run("切换 性价比", admin=False)
    assert "性价比优先" in run("方案")
    assert "原配置" in run("状态")
    text = run("切换 性价比")
    assert "预览" in text and LOCAL not in text
    code = re.search("确认 ([0-9a-f]{6})", text)[1]
    assert "无效" in run("确认 " + code, uid="other")
    assert "无效" in run("确认 " + code, room="8")
    assert s.m.runtime.feedback_eval._select_provider_id() == "a"
    assert "已切换" in run("确认 " + code)
    assert "无效" in run("确认 " + code)
    text = run("回滚")
    assert "预览" in text
    assert "取消" in run("取消")
    assert "无效" in run("确认 " + re.search("确认 ([0-9a-f]{6})", text)[1])


@pytest.mark.parametrize("change", [{"links":{"fake":"follow"}}, {"main":"https://bad.invalid"},
                                    {"background":None}, {"local_text":1}, {"main":[]}, {"links":{MEM:"fixed:"}}])
def test_malformed_input(stack, change):
    req = copy.deepcopy(choose(stack))
    req["form"].update(change)
    dispatch(stack, BASE + "/preview", req, 400)
    assert not dispatch(stack)["active"]
