"""Regression tests for gentle temporal decay, echo suppression, aged soft floor, protagonist weighting, time tags, and smart excerpts."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

from chat_dynamics.sdk import DynamicsHub
from dynamics_memory.main import DynamicsMemoryPlugin
from dynamics_memory.models import AtomType, CultureEntry, EvidenceTurn, MemoryRecord, RecallHit, compute_ttl
from dynamics_memory.services.recall import fuse_scores
from dynamics_memory.services.speaker_recall import compute_protagonist_weight, resolve_mentioned_members
from dynamics_memory.services.text_utils import (
    assemble_balanced_hits,
    context_excerpt,
    format_memory_time_tag,
    index_text,
    is_near_duplicate,
)


def test_gentle_decay_and_matthew_effect_broken() -> None:
    now = datetime(2026, 12, 4, 15, 0, 0).timestamp()

    # 1. Episodic base TTL extended well beyond legacy 7d
    ep_ttl, _ = compute_ttl(AtomType.EPISODIC, importance=0.5, reinforcement_count=0)
    assert ep_ttl >= 45.0

    # 2. Legacy episodic DB row (ttl_days=7.0, 60d old) keeps healthy floor >= 0.45
    old_legacy = MemoryRecord(
        id=1,
        umo="g:GroupMessage:1",
        atom_type="episodic",
        content="60天前的雨夜谈心",
        importance=0.5,
        ttl_days=7.0,
        created_at=now - 60 * 86400,
        last_accessed_at=now - 60 * 86400,
    )
    t_old = old_legacy.temporal_score(now)
    assert t_old >= 0.45

    # 3. Touching last_accessed_at to `now` does NOT reset a 60d memory back to 1.0
    old_touched = MemoryRecord(
        id=2,
        umo="g:GroupMessage:1",
        atom_type="episodic",
        content="60天前刚被访问过的旧回忆",
        importance=0.5,
        ttl_days=45.0,
        reinforcement_count=1,
        created_at=now - 60 * 86400,
        last_accessed_at=now,
    )
    assert old_touched.temporal_score(now) < 0.65

    # 4. Expired planned memory still decays sharply without 0.45 floor
    expired_plan = MemoryRecord(
        id=3,
        umo="g:GroupMessage:1",
        atom_type="planned",
        content="两周前计划去爬山",
        importance=0.6,
        decay_type="step",
        ttl_days=2.0,
        created_at=now - 14 * 86400,
        last_accessed_at=now - 14 * 86400,
    )
    assert expired_plan.temporal_score(now) <= 0.1

    # 5. In fuse_scores (default temporal_weight=0.12), a 90d higher-relevance memory beats a 1d touched memory
    recent_mid = MemoryRecord(
        id=10,
        umo="g:GroupMessage:1",
        atom_type="episodic",
        content="昨天随口提到蛋糕",
        importance=0.5,
        reinforcement_count=30,
        created_at=now - 1 * 86400,
        last_accessed_at=now,
    )
    aged_high = MemoryRecord(
        id=11,
        umo="g:GroupMessage:1",
        atom_type="episodic",
        content="三个月前千织亲手做草莓蛋糕送给安安",
        importance=0.5,
        ttl_days=7.0,
        created_at=now - 90 * 86400,
        last_accessed_at=now - 90 * 86400,
    )
    hits = fuse_scores(
        [(aged_high, 0.92), (recent_mid, 0.78)],
        [(aged_high, 0.90), (recent_mid, 0.72)],
        now=now,
    )
    assert hits[0].memory_id == aged_high.id
    assert hits[0].created_at == aged_high.created_at
    assert hits[1].created_at == recent_mid.created_at


def test_recent_30min_echo_suppression() -> None:
    now = datetime(2026, 12, 4, 15, 0, 0).timestamp()
    query = "抱抱，安安记得我吗"

    echo_hit = RecallHit(
        memory_id=1,
        content="2026-12-04，ChatGPT向夏目安安求抱抱并询问安安是否记得自己",
        score=0.95,
        atom_type="episodic",
        created_at=now - 300,  # 5 min ago
    )
    unrelated_recent = RecallHit(
        memory_id=2,
        content="2026-12-04，ChatGPT分享了午饭吃的咖喱猪排饭",
        score=0.72,
        atom_type="episodic",
        created_at=now - 300,
    )
    recent_factual = RecallHit(
        memory_id=3,
        content="ChatGPT向安安求抱抱并希望安安记得自己",
        score=0.80,
        atom_type="factual",
        created_at=now - 300,
    )
    older_episodic = RecallHit(
        memory_id=4,
        content="ChatGPT上次也向夏目安安求抱抱问安安记得我吗",
        score=0.75,
        atom_type="episodic",
        created_at=now - 7200,  # 2h ago (> 30m)
    )

    # With plenty of non-echo candidates (>= limit), recent echo is filtered out completely
    assembled = assemble_balanced_hits(
        [echo_hit, recent_factual, older_episodic, unrelated_recent],
        query=query,
        limit=3,
        now=now,
    )
    ids = [h.memory_id for h in assembled]
    assert echo_hit.memory_id not in ids
    assert recent_factual.memory_id in ids
    assert older_episodic.memory_id in ids

    # With fewer non-echo candidates than limit, echo is strongly demoted off Top 1
    echo_copy = RecallHit(
        memory_id=10,
        content=echo_hit.content,
        score=0.95,
        atom_type="episodic",
        created_at=now - 120,
    )
    other = RecallHit(
        memory_id=11,
        content="三个月前千织陪安安画画",
        score=0.68,
        atom_type="relational",
        created_at=now - 90 * 86400,
    )
    demoted = assemble_balanced_hits([echo_copy, other], query=query, limit=5, now=now)
    assert demoted[0].memory_id == other.memory_id
    assert demoted[-1].metadata.get("recent_echo_suppressed") is True

    # If echo is the ONLY candidate, keep it rather than returning empty
    solo = RecallHit(memory_id=12, content=echo_hit.content, score=0.9, atom_type="episodic", created_at=now - 60)
    assert len(assemble_balanced_hits([solo], query=query, limit=5, now=now)) == 1


def test_dedup_preserves_conflicts_and_aged_soft_floor_rejects_garbage() -> None:
    now = datetime(2026, 12, 4, 15, 0, 0).timestamp()

    # 1. Near-duplicate detection & polarity conflict preservation
    assert is_near_duplicate(
        "2026-11-01，千织送给安安一盒手工抹茶饼干并约定周末一起喝茶",
        "2026-11-01，千织送给安安一盒手工抹茶饼干并约定周末喝茶",
    )
    dup_a = RecallHit(memory_id=1, content="千织送给安安一盒手工抹茶饼干并约好周末喝茶", score=0.92, created_at=now - 86400)
    dup_b = RecallHit(memory_id=2, content="千织送给安安一盒手工抹茶饼干，约定周末一起喝茶", score=0.88, created_at=now - 86400)
    pos = RecallHit(memory_id=3, content="Alice 喜欢喝宇治抹茶绿茶", score=0.85, created_at=now - 86400)
    neg = RecallHit(memory_id=4, content="Alice 不再喝宇治抹茶绿茶", score=0.83, created_at=now - 86400)
    res_dup = assemble_balanced_hits([dup_a, dup_b, pos, neg], query="抹茶", limit=5, now=now)
    res_ids = [h.memory_id for h in res_dup]
    assert 1 in res_ids and 2 not in res_ids
    assert 3 in res_ids and 4 in res_ids  # Opposite polarity preserved!

    # 2. 12-slot aged soft floor guarantees >= 4 aged (>= 7d, prioritizing >= 30d) relevant hits
    recent_events = [
        "昨天社团排练合唱曲目并调整声部站位",
        "前天大家在活动室粉刷舞台背景木板",
        "昨天下午采购演出用的无线领夹麦克风",
        "前天晚上核对校园晚会节目单顺序与串场词",
        "昨天排练吉他独奏并与鼓手合拍节奏",
        "前天设计海报字体与宣传单印刷尺寸",
        "昨天整理演出服装尺码并联系干洗店",
        "前天测试礼堂追光灯与烟雾机开关",
        "昨天录制开场暖场视频剪辑字幕",
        "前天统计观众席预留座位与志愿者排班",
        "昨天确认钢琴调音师上门检修时间",
        "前天准备后台饮用水与喉糖补给箱",
        "昨天彩排谢幕鞠躬动线与合影站位",
        "前天收集摄影师机位申请与三脚架位置",
    ]
    mid_events = [
        "两周前确定秋季音乐会主题为星光夜曲",
        "两周前邀请校友乐队担任特邀演出嘉宾",
        "两周前投票选出闭幕安可曲目青鸟",
    ]
    deep_events = [
        "两个月前夏夜在天台观测英仙座流星雨许愿",
        "两个月前全员去海边团建烧烤并弹唱民谣",
        "三个月前新生招新摆摊收获三十多位同好",
    ]
    candidates: list[RecallHit] = [
        RecallHit(
            memory_id=100 + i,
            content=txt,
            score=round(0.92 - i * 0.01, 4),
            rerank_score=0.85,
            created_at=now - (i % 3 + 1) * 86400,
        )
        for i, txt in enumerate(recent_events)
    ]
    candidates.extend(
        RecallHit(
            memory_id=200 + j,
            content=txt,
            score=round(0.74 - j * 0.01, 4),
            rerank_score=0.68,
            created_at=now - (12 + j * 3) * 86400,
        )
        for j, txt in enumerate(mid_events)
    )
    candidates.extend(
        RecallHit(
            memory_id=300 + k,
            content=txt,
            score=round(0.71 - k * 0.01, 4),
            rerank_score=0.65,
            created_at=now - (45 + k * 20) * 86400,
        )
        for k, txt in enumerate(deep_events)
    )

    balanced = assemble_balanced_hits(candidates, query="社团回忆", limit=12, now=now)
    assert len(balanced) == 12
    aged_7d = [h for h in balanced if (now - h.created_at) / 86400.0 >= 7.0]
    aged_30d = [h for h in balanced if (now - h.created_at) / 86400.0 >= 30.0]
    assert len(aged_7d) >= 4
    assert len(aged_30d) >= 2
    assert balanced[0].memory_id == 100  # Top 1 highest score preserved

    # 3. Garbage aged memories (low rerank_score) must NEVER be forced in
    recent_only = [
        RecallHit(
            memory_id=400 + i,
            content=txt,
            score=round(0.90 - i * 0.01, 4),
            rerank_score=0.82,
            created_at=now - 2 * 86400,
        )
        for i, txt in enumerate(recent_events[:12])
    ]
    garbage_texts = [
        "九十天前路过讨论南方梅雨季除湿机耗电量",
        "九十五天前随口提起小区门口修路绕行路线",
        "一百天前闲聊冰箱里冻饺子煮几分钟最合适",
        "一百零五天前吐槽早高峰公交车空调太冷",
    ]
    garbage_old = [
        RecallHit(
            memory_id=500 + i,
            content=txt,
            score=0.18,
            rerank_score=0.08,
            created_at=now - (90 + i * 5) * 86400,
        )
        for i, txt in enumerate(garbage_texts)
    ]
    no_garbage = assemble_balanced_hits(recent_only + garbage_old, query="社团排练", limit=12, now=now)
    assert len(no_garbage) == 12
    assert all(h.memory_id < 500 for h in no_garbage)


def test_protagonist_priority_passerby_penalty_and_mentioned_members(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path, config={"enable_vectors": False, "enable_rerank": False})
    try:
        umo = "夏目安安:GroupMessage:620537488"
        plugin.relation_store.upsert_member(umo, "u_fufu", "小浮浮", message_count=120)
        plugin.relation_store.upsert_member(umo, "u_hidden", "隐身侠", message_count=80)
        plugin.chronicle_store.upsert_culture(
            CultureEntry(
                umo=umo,
                name="浮浮酱",
                kind="nickname",
                meaning="群友对小浮浮的爱称",
                subjects=["小浮浮"],
                status="approved",
            )
        )
        plugin.chronicle_service.hide_privacy_target(umo, "member", "u_hidden", actor="u_hidden")

        # resolve_mentioned_members finds 小浮浮 via nickname, excludes hidden member
        found = resolve_mentioned_members(plugin.store, [umo], "安安觉得浮浮酱怎么样，隐身侠呢？")
        assert len(found) == 1 and found[0]["member_id"] == "u_fufu"
        assert "小浮浮" in found[0]["aliases"] and "浮浮酱" in found[0]["aliases"]

        # Direct weight check: compact relational protagonist >> 300+ char passerby digest
        long_digest = (
            "今晚群里热火朝天地讨论了三小时的游戏版本更新，阿明抱怨抽卡歪了三次，小红分享了新买的机械键盘轴体手感评测，"
            "大家又转去争论火锅到底该点微辣还是番茄锅，期间阿杰发了十几张猫咪照片刷屏，随后群主宣布下周末组织线上歌回活动，"
            "大家纷纷报名点歌并测试麦克风延迟，中途小浮浮路过发了个困觉表情包，最后阿明和阿杰又聊起显卡价格走势直到凌晨两点才散场。"
            "第二天早上大家继续复盘昨晚的歌单排序、讨论外卖红包满减攻略，以及谁负责剪辑歌回录屏与封面设计，中午又聊到通勤路线、"
            "租房隔音问题和周末爬山装备清单，整个群聊大杂烩跨度极大且几乎全是其他群友的琐碎日常。"
        )
        assert len(long_digest) >= 260
        hit_digest = RecallHit(memory_id=1, content=long_digest, score=0.80, atom_type="episodic")
        hit_protag = RecallHit(
            memory_id=2,
            content="小浮浮性格温和细心，经常深夜陪安安聊天并主动帮忙整理群里的资料笔记。",
            score=0.80,
            atom_type="relational",
        )
        w_digest = compute_protagonist_weight(hit_digest, ["小浮浮", "浮浮酱"])
        w_protag = compute_protagonist_weight(hit_protag, ["小浮浮", "浮浮酱"])
        assert w_protag > 1.1 and w_digest < 0.7

        # End-to-end third-party recall ranks protagonist memory above long passerby digest
        m_digest = plugin.store.add_memory(
            MemoryRecord(umo=umo, content=long_digest, atom_type="episodic", importance=0.6),
            indexed_tokens=index_text(long_digest),
        )
        m_protag = plugin.store.add_memory(
            MemoryRecord(umo=umo, content=hit_protag.content, atom_type="relational", importance=0.6),
            indexed_tokens=index_text(hit_protag.content),
        )
        hits = asyncio.run(plugin.recall_service.recall(umo, "安安觉得小浮浮怎么样", top_k=5, use_vector=False))
        assert hits and hits[0].memory_id == m_protag.id
        assert any(h.memory_id == m_digest.id for h in hits)
    finally:
        plugin.dispose()


def test_time_labels_and_smart_excerpt_fit_12_long_memories(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(hub=hub, data_dir=tmp_path)
    try:
        ref_now = datetime(2026, 12, 4, 15, 0, 0).timestamp()

        # 1. Time label formatting across buckets & omitted when <= 0
        assert format_memory_time_tag(0.0, now=ref_now) == ""
        assert format_memory_time_tag(ref_now - 3600, now=ref_now) == "[2026-12-04 · 今天]"
        assert format_memory_time_tag(ref_now - 86400, now=ref_now) == "[2026-12-03 · 昨天]"
        assert format_memory_time_tag(ref_now - 5 * 86400, now=ref_now) == "[2026-11-29 · 5天前]"
        assert format_memory_time_tag(ref_now - 50 * 86400, now=ref_now) == "[2026-10-15 · 7周前]"
        assert format_memory_time_tag(ref_now - 95 * 86400, now=ref_now) == "[2026-08-31 · 3个月前]"
        assert format_memory_time_tag(ref_now - 400 * 86400, now=ref_now) == "[2025-10-30 · 1年前]"

        # 2. Smart excerpt centers on focus_terms even when buried deep in a long diary
        long_diary = (
            "一早群里先讨论了天气降温与通勤地铁延误的情况，大家互相提醒记得多穿外套别感冒，顺便吐槽早高峰挤不上车。"
            "中午阿哲晒了自己新烤的吐司面包，大家聊了半天烘焙温度与酵母比例，又顺带推荐了几家附近的拉面馆和咖啡店。"
            "下午有人发了新番预告片，群友们热议制作组作画水准和声优阵容，还翻出五年前的老番来做对比并争论结局走向。"
            "傍晚时候永环千织突然上线给安安带了刚出炉的草莓大福，温柔地说记得安安最喜欢偏酸甜的草莓馅，还陪安安聊了很久《魔裁》的新剧情。"
            "深夜群里又切换到硬件DIY话题，讨论机箱风道和固态硬盘散热片怎么贴最稳妥，一直聊到一点多才陆续道晚安。"
        )
        assert len(long_diary) > 260
        ex = context_excerpt(long_diary, query="安安记得我吗", focus_terms=["千织"], max_chars=260)
        assert len(ex) <= 260
        assert "千织" in ex and "草莓大福" in ex and "…" in ex

        # 3. format_context_block fits ALL 12 long 800-char memories cleanly inside max_chars=5400 with date labels
        twelve_hits = [
            RecallHit(
                memory_id=i + 1,
                content=f"第{i + 1}条长日记：" + long_diary + "追加的群聊琐事记录" * 30,
                score=0.9 - i * 0.02,
                atom_type="episodic",
                evidence_ids=[i + 100],
                created_at=ref_now - (i * 8 + 1) * 86400,
            )
            for i in range(12)
        ]
        block = plugin.recall_service.format_context_block(
            twelve_hits,
            query="草莓大福",
            focus_terms=["千织"],
            max_chars=5400,
            now=ref_now,
        )
        lines = block.splitlines()
        assert len(lines) == 12
        assert len(block) <= 5400
        assert all("[" in ln and "前]" in ln or "今天]" in ln or "昨天]" in ln for ln in lines)
        assert all("千织" in ln and "…" in ln for ln in lines)

        # 4. Backwards-compatible call without query/focus_terms and with created_at=0
        compat_hit = RecallHit(memory_id=99, content="简短事实记忆", score=0.8, atom_type="factual", created_at=0.0)
        compat_block = plugin.recall_service.format_context_block([compat_hit])
        assert compat_block == "- (factual) 简短事实记忆 [摘要·无原文]"
    finally:
        plugin.dispose()


def test_end_to_end_12_slot_recall_includes_aged_memories_and_suppresses_echo(tmp_path: Path) -> None:
    hub = DynamicsHub()
    plugin = DynamicsMemoryPlugin(
        hub=hub,
        data_dir=tmp_path,
        config={"enable_vectors": False, "recall_top_k": 12, "temporal_weight": 0.12},
    )
    try:
        umo = "夏目安安:GroupMessage:620537488"
        now = datetime.now().timestamp()
        # 1 recent 5-min echo
        ev_echo = plugin.store.add_evidence(
            EvidenceTurn(umo=umo, sender_id="2239861749", sender_name="ChatGPT", text="抱抱，安安记得我吗", timestamp=now - 200)
        )
        m_echo = plugin.store.add_memory(
            MemoryRecord(
                umo=umo,
                atom_type="episodic",
                content="ChatGPT刚才向夏目安安求抱抱并问安安记得我吗",
                evidence_ids=[ev_echo.id],
                importance=0.6,
                created_at=now - 200,
                last_accessed_at=now - 200,
            ),
            indexed_tokens=index_text("ChatGPT刚才向夏目安安求抱抱并问安安记得我吗"),
        )
        # 12 distinct recent memories (1-2 days old, high reinforcement)
        recent_topics = [
            "ChatGPT今天和安安聊起北海道冬雪风景并分享了旅行攻略",
            "ChatGPT晚上给安安推荐了焦糖布丁配红茶的下午茶组合",
            "ChatGPT和安安一起研究复古胶片相机的冲洗色彩对比",
            "ChatGPT在群里晒出新拼好的高达模型并请安安评价配色",
            "ChatGPT向安安安利了一部悬疑推理小说并讨论反转伏笔",
            "ChatGPT和安安聊到猫咪打翻水杯的搞笑日常视频",
            "ChatGPT提醒安安天冷注意保暖并分享了暖手宝选购心得",
            "ChatGPT和安安讨论电子钢琴曲谱与和弦编排技巧",
            "ChatGPT给安安发了路边偶遇的橘猫照片并起名胖橘",
            "ChatGPT和安安吐槽加班赶PPT到半夜的疲惫经历",
            "ChatGPT与安安聊起周末逛旧书市场淘绝版漫画的计划",
            "ChatGPT和安安分享了自制手冲耶加雪菲咖啡的研磨度参数",
        ]
        for i, txt in enumerate(recent_topics):
            plugin.store.add_memory(
                MemoryRecord(
                    umo=umo,
                    atom_type="episodic",
                    content=txt,
                    importance=0.65,
                    reinforcement_count=10,
                    created_at=now - (1 + (i % 2)) * 86400,
                    last_accessed_at=now - 3600,
                ),
                indexed_tokens=index_text(txt),
            )
        # 6 distinct aged memories (15d - 95d old)
        aged_specs = [
            (15, "两周前ChatGPT陪安安在深夜听雨声电台并约定早睡"),
            (22, "三周前ChatGPT给安安寄了一盒京都宇治抹茶酥饼"),
            (38, "一个多月前ChatGPT与安安在天台观测英仙座流星雨许愿"),
            (55, "将近两月前ChatGPT手绘了一张安安的Q版水彩明信片"),
            (72, "七十多天前ChatGPT和安安通宵通关合作解谜游戏双人成行"),
            (95, "三个月前ChatGPT初次在群里和安安相识并互相起昵称千织"),
        ]
        aged_ids: set[int] = set()
        for days_old, txt in aged_specs:
            rec = plugin.store.add_memory(
                MemoryRecord(
                    umo=umo,
                    atom_type="episodic",
                    content=txt,
                    importance=0.6,
                    ttl_days=7.0,  # legacy short TTL
                    created_at=now - days_old * 86400,
                    last_accessed_at=now - days_old * 86400,
                ),
                indexed_tokens=index_text(txt),
            )
            aged_ids.add(rec.id)

        hits = asyncio.run(
            plugin.recall_service.recall(
                umo,
                "抱抱，安安记得我吗",
                sender_id="2239861749",
                sender_name="ChatGPT",
                top_k=12,
                use_vector=False,
            )
        )
        assert len(hits) == 12
        assert hits[0].memory_id != m_echo.id
        recalled_aged = [h for h in hits if h.memory_id in aged_ids]
        recalled_30d = [h for h in hits if (now - h.created_at) / 86400.0 >= 30.0]
        assert len(recalled_aged) >= 4
        assert len(recalled_30d) >= 2
    finally:
        plugin.dispose()
