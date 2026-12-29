<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import { pushToast, useDynamics } from "@/composables/useDynamics";
import { navigate, position, openSettings } from "@/composables/consoleNavigation";
import { confirmDiscardDirty } from "@/composables/useSafety";
import { useLatestRequest } from "@/composables/useLatestRequest";
import AppIcon from "@/components/AppIcon.vue";
import WorldStageHero from "@/views/world/WorldStageHero.vue";
import WorldScheduleTab from "@/views/world/WorldScheduleTab.vue";
import WorldWorksTab from "@/views/world/WorldWorksTab.vue";
import WorldCommunityTab from "@/views/world/WorldCommunityTab.vue";
import WorldLifeTab from "@/views/world/WorldLifeTab.vue";
import WorldLoreSceneTab from "@/views/world/WorldLoreSceneTab.vue";
import WorldHorizonsTab from "@/views/world/WorldHorizonsTab.vue";
import type { TabSpec } from "@/types/sdk";

export interface WorldPlaceItem {
  id: string;
  name: string;
  address?: string;
  x?: number;
  y?: number;
  kind?: string;
  distance_m?: number;
  source?: string;
}

export interface WorldMapData {
  map_type?: string;
  mode?: string;
  city?: string;
  district?: string;
  home_label?: string;
  name?: string;
  center?: [number, number];
  latitude?: number;
  longitude?: number;
  timezone?: string;
  walking_kmh?: number;
  places?: WorldPlaceItem[];
  poi_cache_meta?: {
    provider?: string;
    updated_at?: number | string;
    status?: string;
    message?: string;
  };
  traffic_hint?: string | { summary?: string; updated_at?: number | string };
  actor_place_id?: string;
}

export interface WorldSceneData {
  location_mode?: "home" | "outing" | string;
  current_room?: string;
  active_place_id?: string;
  active_place_name?: string;
  rooms?: Record<string, { name?: string; label?: string; items?: string[]; description?: string }>;
  carrying?: string[];
  active_action?: Record<string, unknown> | null;
  keepsakes?: Array<{ title?: string; note?: string }>;
}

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
  ecology_enabled?: boolean;
  snapshot_available?: boolean;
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
  weather?: {
    condition?: string;
    label?: string;
    temperature_c?: number;
    temperature?: number;
    summary?: string;
    current?: {
      label?: string;
      effect?: string;
      temperature?: number;
      weather_code?: number;
    };
  };
  map?: WorldMapData;
  scene?: WorldSceneData;
  horizons?: { sources_count?: number; books_count?: number; notes_count?: number };
}

type WorldSubtab = "schedule" | "works" | "community" | "life" | "lore" | "horizons";

const props = defineProps<{ tab: TabSpec }>();
const { requestedWorldSubtab } = useDynamics();

const personaId = ref("");
const availablePersonas = ref<string[]>([]);
const beginOverview = useLatestRequest();
const beginSwitch = useLatestRequest();
const subtab = ref<WorldSubtab>(position?.value.tab === "world" ? position.value.sub as WorldSubtab : "schedule");
const loading = ref(false);
const overview = ref<WorldOverviewData>({});

const characterDisplayName = computed(
  () => overview.value.character?.name || personaId.value || "默认角色",
);

async function loadOverview() {
  const current = beginOverview();
  loading.value = true;
  try {
    const query = personaId.value ? { persona_id: personaId.value } : undefined;
    const res = await apiGet(`${props.tab.api_prefix}/overview`, query);
    if (!current()) return;
    const data = unwrapWorld<WorldOverviewData>(res);
    overview.value = data;
    if (Array.isArray(data.personas) && data.personas.length) {
      availablePersonas.value = data.personas;
    }
    if (!personaId.value) {
      personaId.value = data.persona_id || data.personas?.[0] || "default";
    }
  } catch (err) {
    if (!current()) return;
    if (!personaId.value) personaId.value = "default";
    pushToast(`加载世界总览失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    if (current()) loading.value = false;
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

async function handlePersonaChange(nextId: string) {
  if (!nextId || nextId === personaId.value) return;
  const current = beginSwitch();
  if (!await confirmDiscardDirty("切换角色") || !current()) return;
  overview.value = {};
  personaId.value = nextId;
  await loadOverview();
}

async function selectSubtab(next: WorldSubtab) {
  if (next === subtab.value) return;
  if (typeof navigate === "function" ? await navigate({tab:"world", sub:next}) : await confirmDiscardDirty("切换子标签页")) subtab.value = next;
}

async function consumeRequestedWorldSubtab(skipDirtyCheck = false) {
  const req = requestedWorldSubtab.value;
  if (req && ["schedule", "works", "community", "life", "lore", "horizons"].includes(req)) {
    const target = req as WorldSubtab;
    requestedWorldSubtab.value = "";
    if (skipDirtyCheck) {
      subtab.value = target;
    } else {
      await selectSubtab(target);
    }
  }
}

watch(requestedWorldSubtab, () => {
  void consumeRequestedWorldSubtab(false);
});

onMounted(() => {
  void consumeRequestedWorldSubtab(true);
  void loadOverview();
});
</script>

<template>
  <div class="stack">
    <!-- Lightweight Sky & Weather Atmosphere Stage Hero -->
    <WorldStageHero
      :persona-id="overview.persona_id || personaId"
      :available-personas="availablePersonas"
      :character-name="characterDisplayName"
      :character-description="overview.character?.description"
      :subjective-state="overview.subjective_state"
      :clock="overview.clock"
      :weather="overview.weather"
      :scene="overview.scene"
      :map-doc="overview.map"
      :keepsake-count="overview.keepsakes_count ?? overview.scene?.keepsakes?.length"
      :loading="loading"
      @update:persona-id="handlePersonaChange"
      @tick="triggerClockTick"
      @refresh="loadOverview"
    />

    <div class="subtabs">
      <button class="subtab" :class="{ active: subtab === 'schedule' }" @click="selectSubtab('schedule')">
        <AppIcon name="clock" :size="14" />
        <span>日程与作息</span>
        <span v-if="overview.schedule_count" class="subtab-count">{{ overview.schedule_count }}</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'works' }" @click="selectSubtab('works')">
        <AppIcon name="book" :size="14" />
        <span>生活作品与手稿</span>
        <span v-if="overview.works_count" class="subtab-count">{{ overview.works_count }}</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'community' }" @click="selectSubtab('community')">
        <AppIcon name="users" :size="14" />
        <span>社交圈、物件与生活动态</span>
        <span v-if="overview.residents_count || overview.activity_count" class="subtab-count">
          {{ overview.residents_count ?? overview.activity_count }}
        </span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'life' }" @click="selectSubtab('life')">
        <AppIcon name="sparkles" :size="14" />
        <span>叙事、日记与外联</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'lore' }" @click="selectSubtab('lore')">
        <AppIcon name="layers" :size="14" />
        <span>世界书、角色卡与随手拍</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'horizons' }" @click="selectSubtab('horizons')">
        <AppIcon name="compass" :size="14" />
        <span>见闻订阅、书架与笔记</span>
        <span v-if="overview.horizons?.notes_count" class="subtab-count">{{ overview.horizons.notes_count }}</span>
      </button>
      <button type="button" class="subtab" @click="openSettings('world')">
        <AppIcon name="sliders" :size="14" />
        <span>前往插件设置 ↗</span>
      </button>
    </div>

    <div v-if="!personaId" class="card stack">
      <div class="skeleton" style="height: 24px; width: 180px" />
      <div class="skeleton" style="height: 120px" />
    </div>
    <WorldScheduleTab
      v-else-if="subtab === 'schedule'"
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
      :snapshot-available="overview.snapshot_available"
      @changed="loadOverview"
    />
    <WorldHorizonsTab
      v-else-if="subtab === 'horizons'"
      :key="personaId"
      :api-prefix="tab.api_prefix || '/api/dynamics/world'"
      :persona-id="personaId"
    />
  </div>
</template>



