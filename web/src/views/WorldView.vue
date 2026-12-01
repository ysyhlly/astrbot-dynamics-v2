<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import {
  apiGet,
  apiPost,
  getPluginPageBridge,
  navigateToPluginPage,
  parsePluginPageDescriptor,
  unwrapWorld,
} from "@/api/client";
import { pushToast, useDynamics } from "@/composables/useDynamics";
import AppIcon from "@/components/AppIcon.vue";
import IframeTabMounter from "@/components/IframeTabMounter.vue";
import SchemaConfigEditor from "@/components/SchemaConfigEditor.vue";
import WorldStageHero from "@/views/world/WorldStageHero.vue";
import WorldScheduleTab from "@/views/world/WorldScheduleTab.vue";
import WorldWorksTab from "@/views/world/WorldWorksTab.vue";
import WorldCommunityTab from "@/views/world/WorldCommunityTab.vue";
import WorldLifeTab from "@/views/world/WorldLifeTab.vue";
import WorldLoreSceneTab from "@/views/world/WorldLoreSceneTab.vue";
import WorldHorizonsTab from "@/views/world/WorldHorizonsTab.vue";
import type { TabSpec } from "@/types/sdk";

interface WorldOverviewData {
  persona_id?: string;
  personas?: string[];
  character?: { name?: string; description?: string };
  subjective_state?: string;
  schedule_count?: number;
  works_count?: number;
  residents_count?: number;
  enabled_residents_count?: number;
  invitations_count?: number;
  keepsakes_count?: number;
  activity_count?: number;
  body?: { energy?: number; satiety?: number; hydration?: number };
  clock?: Record<string, unknown> & {
    state?: string;
    activity_code?: string;
    activity_label?: string;
    mood?: string;
    location?: string;
    outfit?: string;
    summary?: string;
    quiet_hours?: string;
  };
  weather?: { condition?: string; label?: string; temperature_c?: number; temperature?: number; summary?: string };
  map?: { mode?: string; seed?: string; name?: string; latitude?: number; longitude?: number };
  scene?: { cabin_style?: string; keepsakes?: Array<{ title?: string; note?: string }> };
  static_mounts?: { azgaar?: string; cabin3d?: string; azgaar_index?: string; cabin3d_index?: string };
  horizons?: { sources_count?: number; books_count?: number; notes_count?: number };
}

const props = defineProps<{ tab: TabSpec }>();
const { requestedWorldSubtab } = useDynamics();

const personaId = ref("default");
const availablePersonas = ref<string[]>([]);
const autoSelectedPersona = ref(false);
const subtab = ref<"schedule" | "works" | "community" | "life" | "lore" | "spaces" | "horizons" | "config">("schedule");
const loading = ref(false);
const overview = ref<WorldOverviewData>({});
const activeViewer = ref<"none" | "azgaar" | "cabin3d">("none");

const inAstrBotHost = computed(() => {
  const bridge = getPluginPageBridge();
  return Boolean(bridge && typeof bridge.navigateToPlugin === "function");
});

const azgaarDescriptor = computed(() => {
  try {
    return (
      parsePluginPageDescriptor(props.tab.static_mounts?.azgaar) ?? {
        plugin: "astrbot_plugin_dynamics_world",
        page: "azgaar",
        file: "index.html",
      }
    );
  } catch {
    return { plugin: "astrbot_plugin_dynamics_world", page: "azgaar", file: "index.html" };
  }
});

const cabinDescriptor = computed(() => {
  try {
    return (
      parsePluginPageDescriptor(props.tab.static_mounts?.cabin3d) ?? {
        plugin: "astrbot_plugin_dynamics_world",
        page: "cabin3d",
        file: "index.html",
      }
    );
  } catch {
    return { plugin: "astrbot_plugin_dynamics_world", page: "cabin3d", file: "index.html" };
  }
});

const characterDisplayName = computed(
  () => overview.value.character?.name || personaId.value || "默认角色",
);

const azgaarUrl = computed(() => {
  const fromCap = props.tab.static_mounts?.azgaar;
  if (fromCap) return fromCap.endsWith(".html") ? fromCap : `${fromCap.replace(/\/$/, "")}/index.html`;
  return overview.value.static_mounts?.azgaar_index || "/static/dynamics/dynamics_world/azgaar/index.html";
});

const cabinUrl = computed(() => {
  const fromCap = props.tab.static_mounts?.cabin3d;
  if (fromCap) return fromCap.endsWith(".html") ? fromCap : `${fromCap.replace(/\/$/, "")}/index.html`;
  return overview.value.static_mounts?.cabin3d_index || "/static/dynamics/dynamics_world/cabin3d/index.html";
});

function weatherText(): string {
  const w = overview.value.weather;
  if (!w) return "晴朗微风";
  if (w.summary) return w.summary;
  const temp = w.temperature_c ?? w.temperature;
  return [w.label || w.condition || "", temp != null ? `${temp}°C` : ""].filter(Boolean).join(" · ") || "晴朗微风";
}

async function openWorldPluginPage(kind: "azgaar" | "cabin3d") {
  const desc = kind === "azgaar" ? azgaarDescriptor.value : cabinDescriptor.value;
  try {
    const ok = await navigateToPluginPage(desc.plugin, desc.page);
    if (!ok) activeViewer.value = activeViewer.value === kind ? "none" : kind;
  } catch (err) {
    pushToast(`打开失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

async function loadOverview() {
  loading.value = true;
  try {
    const res = await apiGet(`${props.tab.api_prefix}/overview`, { persona_id: personaId.value });
    const data = unwrapWorld<WorldOverviewData>(res);
    overview.value = data;
    if (Array.isArray(data.personas) && data.personas.length) {
      availablePersonas.value = data.personas;
      if (!autoSelectedPersona.value && personaId.value === "default" && data.personas[0] !== "default") {
        autoSelectedPersona.value = true;
        personaId.value = data.personas[0];
        const retry = await apiGet(`${props.tab.api_prefix}/overview`, { persona_id: personaId.value });
        overview.value = unwrapWorld<WorldOverviewData>(retry);
      }
    }
  } catch (err) {
    pushToast(`加载世界总览失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

async function triggerClockTick() {
  try {
    await apiPost(`${props.tab.api_prefix}/clock`, { persona_id: personaId.value, action: "tick" });
    pushToast("已推进一次角色时钟滴答", "success");
    await loadOverview();
  } catch (err) {
    pushToast(`推进时钟失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

function handlePersonaChange(nextId: string) {
  autoSelectedPersona.value = true;
  personaId.value = nextId;
  void loadOverview();
}

function handleHeroOpenSpace(kind: "cabin3d" | "azgaar") {
  if (inAstrBotHost.value) {
    void openWorldPluginPage(kind);
  } else {
    subtab.value = "spaces";
    activeViewer.value = kind;
  }
}

function consumeRequestedWorldSubtab() {
  const req = requestedWorldSubtab.value;
  if (req && ["schedule", "works", "community", "life", "lore", "spaces", "horizons", "config"].includes(req)) {
    subtab.value = req as typeof subtab.value;
    requestedWorldSubtab.value = "";
  }
}

watch(requestedWorldSubtab, consumeRequestedWorldSubtab);

onMounted(() => {
  consumeRequestedWorldSubtab();
  void loadOverview();
});
</script>

<template>
  <div class="stack">
    <!-- Living Cabin Atmosphere Stage Hero -->
    <WorldStageHero
      :persona-id="overview.persona_id || personaId"
      :available-personas="availablePersonas"
      :character-name="characterDisplayName"
      :character-description="overview.character?.description"
      :subjective-state="overview.subjective_state"
      :clock="overview.clock"
      :weather="overview.weather"
      :cabin-style="overview.scene?.cabin_style"
      :keepsake-count="overview.scene?.keepsakes?.length"
      :loading="loading"
      @update:persona-id="handlePersonaChange"
      @tick="triggerClockTick"
      @refresh="loadOverview"
      @open-space="handleHeroOpenSpace"
    />

    <div class="subtabs">
      <button class="subtab" :class="{ active: subtab === 'schedule' }" @click="subtab = 'schedule'">
        <AppIcon name="clock" :size="14" />
        <span>日程与作息</span>
        <span v-if="overview.schedule_count" class="subtab-count">{{ overview.schedule_count }}</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'works' }" @click="subtab = 'works'">
        <AppIcon name="book" :size="14" />
        <span>生活作品与手稿</span>
        <span v-if="overview.works_count" class="subtab-count">{{ overview.works_count }}</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'community' }" @click="subtab = 'community'">
        <AppIcon name="users" :size="14" />
        <span>邻里、花园与动态</span>
        <span v-if="overview.residents_count || overview.activity_count" class="subtab-count">
          {{ overview.residents_count ?? overview.activity_count }}
        </span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'life' }" @click="subtab = 'life'">
        <AppIcon name="sparkles" :size="14" />
        <span>叙事、日记与外联</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'lore' }" @click="subtab = 'lore'">
        <AppIcon name="layers" :size="14" />
        <span>世界书、角色卡与明信片</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'spaces' }" @click="subtab = 'spaces'">
        <AppIcon name="map" :size="14" />
        <span>地图与 3D 小屋</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'horizons' }" @click="subtab = 'horizons'">
        <AppIcon name="compass" :size="14" />
        <span>见闻订阅、书架与笔记</span>
        <span v-if="overview.horizons?.notes_count" class="subtab-count">{{ overview.horizons.notes_count }}</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'config' }" @click="subtab = 'config'">
        <AppIcon name="sliders" :size="14" />
        <span>世界参数设置</span>
      </button>
    </div>

    <WorldScheduleTab
      v-if="subtab === 'schedule'"
      :api-prefix="tab.api_prefix || '/api/dynamics/world'"
      :persona-id="personaId"
      @changed="loadOverview"
    />
    <WorldWorksTab
      v-else-if="subtab === 'works'"
      :api-prefix="tab.api_prefix || '/api/dynamics/world'"
      :persona-id="personaId"
      @changed="loadOverview"
    />
    <WorldCommunityTab
      v-else-if="subtab === 'community'"
      :api-prefix="tab.api_prefix || '/api/dynamics/world'"
      :persona-id="personaId"
      @changed="loadOverview"
    />
    <WorldLifeTab
      v-else-if="subtab === 'life'"
      :api-prefix="tab.api_prefix || '/api/dynamics/world'"
      :persona-id="personaId"
      :clock="overview.clock"
      @changed="loadOverview"
    />
    <WorldLoreSceneTab
      v-else-if="subtab === 'lore'"
      :api-prefix="tab.api_prefix || '/api/dynamics/world'"
      :persona-id="personaId"
      :scene="overview.scene"
      :map-doc="overview.map"
      @changed="loadOverview"
    />
    <section v-else-if="subtab === 'spaces'" class="stack">
      <div class="grid-2">
        <article class="showcase-card">
          <div class="showcase-cover" style="background: linear-gradient(135deg, #174536 0%, #2b6e55 55%, #8d6841 100%)">
            <svg viewBox="0 0 420 170" fill="none" style="position: absolute; inset: 0; width: 100%; height: 100%; opacity: 0.42" aria-hidden="true">
              <path d="M-20 130 C 70 80, 130 155, 220 105 C 300 60, 355 115, 440 70" stroke="#e9f5ee" stroke-width="1.6" />
              <path d="M-10 95 C 85 45, 160 120, 250 75 C 325 38, 370 88, 440 42" stroke="#e9f5ee" stroke-width="1.1" stroke-dasharray="4 4" />
              <circle cx="348" cy="54" r="24" stroke="#f5deb8" stroke-width="1.4" />
              <polygon points="348,34 353,54 348,74 343,54" fill="#f5deb8" opacity="0.85" />
            </svg>
            <div style="position: relative; z-index: 1; color: #ffffff">
              <span class="badge" style="background: rgba(255, 255, 255, 0.18); color: #ffffff">离线奇幻地理沙盘</span>
              <h3 style="margin: 8px 0 0; font-size: 20px; font-weight: 800">Azgaar 世界地图</h3>
            </div>
          </div>
          <div class="showcase-body">
            <p class="card-desc" style="margin: 0; font-size: 13px">完整离线版 Azgaar 交互式世界疆域图，支持城市、路线与角色足迹探索。</p>
            <div class="row">
              <span class="badge badge-accent">{{ overview.map?.mode === "real" ? "现实坐标" : "虚拟世界" }}</span>
              <span v-if="overview.map?.seed" class="badge mono">Seed: {{ overview.map.seed }}</span>
            </div>
            <button
              class="btn btn-primary"
              style="margin-top: auto"
              @click="inAstrBotHost ? openWorldPluginPage('azgaar') : (activeViewer = activeViewer === 'azgaar' ? 'none' : 'azgaar')"
            >
              <AppIcon name="external" :size="15" />
              <span>{{ inAstrBotHost ? "打开 Azgaar 世界地图" : activeViewer === "azgaar" ? "收起内嵌预览" : "启动 Azgaar 世界地图" }}</span>
            </button>
          </div>
        </article>

        <article class="showcase-card">
          <div class="showcase-cover" style="background: linear-gradient(135deg, #213731 0%, #3d584b 50%, #b8643a 100%)">
            <svg viewBox="0 0 420 170" fill="none" style="position: absolute; inset: 0; width: 100%; height: 100%; opacity: 0.45" aria-hidden="true">
              <polygon points="290,34 366,76 290,118 214,76" fill="#fff4e0" opacity="0.22" stroke="#fff4e0" stroke-width="1.4" />
              <polygon points="214,76 290,118 290,154 214,112" fill="#e9f5ee" opacity="0.14" stroke="#e9f5ee" stroke-width="1.3" />
              <polygon points="366,76 290,118 290,154 366,112" fill="#f5c994" opacity="0.2" stroke="#f5c994" stroke-width="1.3" />
              <circle cx="88" cy="54" r="18" fill="#ffe1a8" opacity="0.45" />
            </svg>
            <div style="position: relative; z-index: 1; color: #ffffff">
              <span class="badge" style="background: rgba(255, 255, 255, 0.18); color: #ffffff">Three.js 实时渲染空间</span>
              <h3 style="margin: 8px 0 0; font-size: 20px; font-weight: 800">3D 实况小屋</h3>
            </div>
          </div>
          <div class="showcase-body">
            <p class="card-desc" style="margin: 0; font-size: 13px">实时联动角色作息、昼夜光影、室外天气与纪念品陈设的 3D 沉浸式小屋。</p>
            <div class="row">
              <span class="badge badge-terracotta">风格：{{ overview.scene?.cabin_style || "cottage" }}</span>
              <span class="badge badge-info">天气：{{ weatherText() }}</span>
            </div>
            <button
              class="btn btn-terracotta"
              style="margin-top: auto"
              @click="inAstrBotHost ? openWorldPluginPage('cabin3d') : (activeViewer = activeViewer === 'cabin3d' ? 'none' : 'cabin3d')"
            >
              <AppIcon name="external" :size="15" />
              <span>{{ inAstrBotHost ? "打开 3D 实况小屋" : activeViewer === "cabin3d" ? "收起内嵌预览" : "启动 3D 实况小屋" }}</span>
            </button>
          </div>
        </article>
      </div>

      <template v-if="!inAstrBotHost">
        <IframeTabMounter v-if="activeViewer === 'azgaar'" :iframe-url="azgaarUrl" title="Azgaar 奇幻地图" height="680px" :trusted-same-origin="true" />
        <IframeTabMounter
          v-else-if="activeViewer === 'cabin3d'"
          :iframe-url="cabinUrl"
          title="3D 角色小屋"
          height="680px"
          :trusted-same-origin="true"
          :init-payload="{ type: 'world:snapshot', snapshot: overview }"
        />
      </template>
    </section>
    <WorldHorizonsTab
      v-else-if="subtab === 'horizons'"
      :api-prefix="tab.api_prefix || '/api/dynamics/world'"
      :persona-id="personaId"
    />
    <SchemaConfigEditor
      v-else
      :api-prefix="tab.api_prefix || '/api/dynamics/world'"
      domain="world"
      title="世界与视野系统设置"
      subtitle="实时配置角色时钟节奏、天气模式、世界书注入与 Horizons 轮询参数（默认防误触锁定）。"
      :reset-body="{ action: 'reset' }"
      @saved="loadOverview"
    />
  </div>
</template>
