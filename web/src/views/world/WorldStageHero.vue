<script setup lang="ts">
import { computed } from "vue";
import AppIcon from "@/components/AppIcon.vue";

interface ClockData {
  state?: string;
  activity_code?: string;
  activity_label?: string;
  mood?: string;
  location?: string;
  outfit?: string;
  summary?: string;
  quiet_hours?: string;
}

interface WeatherData {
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
}

interface SceneSummary {
  location_mode?: "home" | "outing" | string;
  current_room?: string;
  active_place_id?: string;
  active_place_name?: string;
  rooms?: Record<string, { name?: string; label?: string; items?: string[] }> | Array<{ id?: string; name?: string }>;
  carrying?: string[];
}

interface MapSummary {
  city?: string;
  district?: string;
  home_label?: string;
  name?: string;
}

const props = defineProps<{
  personaId: string;
  availablePersonas: string[];
  characterName: string;
  characterDescription?: string;
  subjectiveState?: string;
  clock?: ClockData;
  weather?: WeatherData;
  scene?: SceneSummary;
  mapDoc?: MapSummary;
  keepsakeCount?: number;
  loading?: boolean;
}>();

const emit = defineEmits<{
  "update:personaId": [val: string];
  tick: [];
  refresh: [];
}>();

function requestPersona(event: Event) {
  const select = event.target as HTMLSelectElement;
  const next = select.value;
  select.value = props.personaId;
  emit("update:personaId", next);
}

const CLOCK_STATE_LABELS: Record<string, string> = {
  awake: "清醒活跃",
  busy: "忙碌中",
  idle: "空闲可阅读",
  idle_awake: "空闲可阅读",
  sleep: "夜间休眠",
};

const ROOM_LABELS: Record<string, string> = {
  study: "书房",
  bedroom: "卧室",
  living_room: "客厅",
  kitchen: "厨房",
  dining_room: "餐厅",
  balcony: "阳台",
  courtyard: "庭院",
  home: "家中",
};

const skyPhase = computed<"dawn" | "noon" | "dusk" | "night">(() => {
  if (props.clock?.state === "sleep") return "night";
  const h = new Date().getHours();
  if (h >= 5 && h < 9) return "dawn";
  if (h >= 9 && h < 17) return "noon";
  if (h >= 17 && h < 20) return "dusk";
  return "night";
});

const skyLabel = computed(() => {
  if (skyPhase.value === "dawn") return "清晨微光";
  if (skyPhase.value === "noon") return "正午晴窗";
  if (skyPhase.value === "dusk") return "黄昏暖霞";
  return "静谧星空";
});

const weatherKind = computed<"rain" | "snow" | "sun" | "breeze">(() => {
  const w = props.weather;
  const effect = w?.current?.effect ?? w?.condition ?? "";
  const label = w?.current?.label ?? w?.label ?? "";
  const txt = `${effect} ${label} ${w?.summary || ""}`.toLowerCase();
  if (txt.includes("rain") || txt.includes("雨") || txt.includes("storm")) return "rain";
  if (txt.includes("snow") || txt.includes("雪")) return "snow";
  if (txt.includes("sun") || txt.includes("clear") || txt.includes("晴")) return "sun";
  return "breeze";
});

const weatherText = computed(() => {
  const w = props.weather;
  if (!w) return "晴朗微风";
  if (w.summary) return w.summary;
  const label = (w.current?.label ?? w.label) || (w.current?.effect ?? w.condition) || "";
  const temp = w.current?.temperature ?? w.temperature_c ?? w.temperature;
  return [label, temp != null ? `${temp}°C` : ""].filter(Boolean).join(" · ") || "晴朗微风";
});

const cityLabel = computed(() => {
  const city = (props.mapDoc?.city || props.mapDoc?.name || "").trim();
  const district = (props.mapDoc?.district || "").trim();
  if (city && district && !city.includes(district)) return `${city}·${district}`;
  return city || district;
});

const roomLabel = computed(() => {
  const roomId = (props.scene?.current_room || "").trim();
  if (!roomId) return "";
  const rooms = props.scene?.rooms;
  if (rooms && !Array.isArray(rooms)) {
    const found = rooms[roomId];
    if (found?.name || found?.label) return found.name || found.label || "";
  } else if (Array.isArray(rooms)) {
    const found = rooms.find((r) => r.id === roomId);
    if (found?.name) return found.name;
  }
  return ROOM_LABELS[roomId] || roomId;
});

const unifiedLocationText = computed(() => {
  const city = (props.mapDoc?.city || props.mapDoc?.name || "").trim();
  if (props.scene?.location_mode === "outing") {
    const place = (props.scene.active_place_name || props.clock?.location || "外出中").trim();
    const withCity = city && !place.includes(city) ? `${city} ${place}` : place;
    return `外出 · ${withCity}`;
  }
  const homeSpot = roomLabel.value || props.clock?.location || "家中";
  return `居家 · ${homeSpot}`;
});

const carryingCount = computed(() => (Array.isArray(props.scene?.carrying) ? props.scene.carrying.length : 0));

const stageGradient = computed(() => {
  if (skyPhase.value === "dawn") return "linear-gradient(135deg, #274c47 0%, #5b8272 48%, #d69c6d 100%)";
  if (skyPhase.value === "noon") return "linear-gradient(135deg, #1d4d3a 0%, #37785b 52%, #6e9c84 100%)";
  if (skyPhase.value === "dusk") return "linear-gradient(135deg, #263937 0%, #5b524b 48%, #b97049 100%)";
  return "linear-gradient(135deg, #0d1c19 0%, #17302a 55%, #26413b 100%)";
});

const monogram = computed(() => (props.characterName || props.personaId || "世").trim().slice(0, 1));
</script>

<template>
  <section class="cabin-stage" :style="{ background: stageGradient }">
    <!-- Botanical Vector Window & Sky Atmosphere SVG -->
    <svg class="cabin-stage-art" viewBox="0 0 960 230" preserveAspectRatio="xMidYMid slice" aria-hidden="true">
      <!-- Distant hills -->
      <path d="M0 190 Q 180 128 380 168 T 760 152 T 960 175 L 960 230 L 0 230 Z" fill="rgba(12, 24, 19, 0.28)" />
      <path d="M0 205 Q 240 162 490 194 T 960 184 L 960 230 L 0 230 Z" fill="rgba(12, 24, 19, 0.42)" />

      <!-- Celestial body -->
      <g v-if="skyPhase === 'night'">
        <circle cx="810" cy="56" r="22" fill="#f7eccb" opacity="0.88" />
        <circle cx="819" cy="50" r="19" fill="#17302a" />
        <circle cx="670" cy="36" r="1.8" fill="#fff7dd" opacity="0.8" />
        <circle cx="725" cy="64" r="1.4" fill="#fff7dd" opacity="0.65" />
        <circle cx="882" cy="40" r="2" fill="#fff7dd" opacity="0.85" />
        <circle cx="590" cy="48" r="1.5" fill="#fff7dd" opacity="0.6" />
      </g>
      <g v-else>
        <circle cx="820" cy="58" r="34" fill="#ffe7b3" opacity="0.22" />
        <circle cx="820" cy="58" r="20" fill="#fff1cf" opacity="0.72" />
      </g>

      <!-- Weather atmospheric particles -->
      <g v-if="weatherKind === 'rain'" stroke="rgba(225, 244, 250, 0.52)" stroke-width="1.4" stroke-linecap="round">
        <line x1="560" y1="22" x2="548" y2="56" class="rain-drop" />
        <line x1="635" y1="36" x2="623" y2="70" class="rain-drop" />
        <line x1="710" y1="18" x2="698" y2="52" class="rain-drop" />
        <line x1="785" y1="44" x2="773" y2="78" class="rain-drop" />
        <line x1="860" y1="26" x2="848" y2="60" class="rain-drop" />
      </g>
      <g v-else-if="weatherKind === 'snow'" fill="rgba(255, 255, 255, 0.72)">
        <circle cx="580" cy="44" r="2.8" class="snow-flake" />
        <circle cx="665" cy="74" r="2.2" class="snow-flake" />
        <circle cx="745" cy="38" r="3.1" class="snow-flake" />
        <circle cx="830" cy="84" r="2.4" class="snow-flake" />
        <circle cx="902" cy="52" r="2.6" class="snow-flake" />
      </g>
      <g v-else-if="weatherKind === 'sun'" opacity="0.22">
        <polygon points="820,58 640,230 740,230" fill="#fff4cf" />
        <polygon points="820,58 770,230 885,230" fill="#fff4cf" />
      </g>

      <!-- Cozy Window Frame + Warm Desk Lamp Silhouette -->
      <g opacity="0.26" stroke="#fcfdfb" stroke-width="1.5" fill="none">
        <rect x="615" y="18" width="290" height="145" rx="12" />
        <line x1="760" y1="18" x2="760" y2="163" />
        <line x1="615" y1="92" x2="905" y2="92" />
      </g>
      <!-- Warm desk lamp glow on sill -->
      <circle cx="648" cy="160" r="28" fill="#ffdf9e" :opacity="skyPhase === 'night' ? 0.38 : 0.16" />
      <rect x="636" y="160" width="24" height="8" rx="3" fill="rgba(252,253,251,0.55)" />
      <!-- Potted plant silhouette on sill -->
      <path d="M858 164 C850 144, 868 134, 870 158 C876 136, 892 146, 882 164 Z" fill="rgba(235, 248, 238, 0.55)" />
      <rect x="862" y="162" width="16" height="12" rx="3" fill="rgba(252,253,251,0.45)" />
    </svg>

    <!-- Foreground Interactive Stage Overlay -->
    <div class="cabin-stage-content stack" style="gap: 14px">
      <div class="row-between" style="align-items: flex-start; flex-wrap: wrap; gap: 12px">
        <div class="stage-identity">
          <div class="stage-avatar">{{ monogram }}</div>
          <div style="min-width: 0; flex: 1">
            <div class="row" style="gap: 8px; flex-wrap: wrap">
              <span class="stage-pill">{{ skyLabel }}</span>
              <span class="stage-pill is-live">
                <span class="pulse-dot" style="width: 6px; height: 6px; background: #8fd1a6" />
                {{ CLOCK_STATE_LABELS[clock?.state || "awake"] || clock?.state || "清醒活跃" }}
              </span>
              <span v-if="cityLabel" class="stage-pill">{{ cityLabel }}</span>
              <span class="stage-pill mono">{{ personaId }}</span>
            </div>
            <h2 class="stage-title">{{ characterName }}</h2>
            <div class="stage-speech">
              「{{ subjectiveState || clock?.summary || characterDescription || "窗外微风拂过，正在整理今天的日常与手记。" }}」
            </div>
          </div>
        </div>

        <!-- Persona Switcher + Clock Actions -->
        <div class="row stage-actions">
          <select
            v-if="availablePersonas.length"
            :value="personaId"
            class="stage-select"
            aria-label="切换角色"
            @change="requestPersona"
          >
            <option v-for="pid in availablePersonas" :key="pid" :value="pid">{{ pid }}</option>
          </select>
          <button type="button" class="stage-btn is-primary" @click="emit('tick')">
            <AppIcon name="clock" :size="13" /> 推进时钟
          </button>
          <button type="button" class="stage-btn" aria-label="刷新世界总览" :disabled="loading" @click="emit('refresh')">
            <AppIcon name="refresh" :size="13" />
          </button>
        </div>
      </div>

      <!-- Atmosphere Status Pills -->
      <div class="row" style="gap: 7px; flex-wrap: wrap">
        <span class="stage-pill is-location">{{ unifiedLocationText }}</span>
        <span v-if="carryingCount" class="stage-pill">随身 {{ carryingCount }} 件</span>
        <span class="stage-pill">活动：{{ clock?.activity_label || clock?.activity_code || "休息" }}</span>
        <span class="stage-pill">心情：{{ clock?.mood || "平静" }}</span>
        <span class="stage-pill">穿搭：{{ clock?.outfit || "日常便服" }}</span>
        <span class="stage-pill">天气：{{ weatherText }}</span>
        <span class="stage-pill mono">静默 {{ clock?.quiet_hours || "00:00-08:00" }}</span>
        <span v-if="keepsakeCount" class="stage-pill">身边物件 {{ keepsakeCount }} 件</span>
      </div>
    </div>
  </section>
</template>

<style scoped>
.cabin-stage {
  position: relative;
  border-radius: var(--ds-radius-lg);
  overflow: hidden;
  color: #fcfdfb;
  padding: 20px 22px;
  box-shadow: var(--ds-shadow-float);
  border: 1px solid rgba(255, 255, 255, 0.14);
}

.cabin-stage-art {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  pointer-events: none;
}

.cabin-stage-content {
  position: relative;
  z-index: 2;
}

.stage-identity {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 14px;
  flex: 1 1 340px;
  min-width: 0;
  overflow-wrap: anywhere;
}

.stage-actions {
  flex-wrap: wrap;
  max-width: 100%;
  min-width: 0;
}

.stage-select, .stage-pill {
  max-width: 100%;
  overflow-wrap: anywhere;
}

@media (max-width: 640px) {
  .cabin-stage { padding: 16px; }
  .stage-actions { width: 100%; }
  .stage-actions .stage-select { flex: 1 1 100px; min-width: 0; }
  .stage-actions .stage-btn, .stage-actions .stage-select { min-height: 40px; }
  .stage-identity { gap: 10px; }
  .stage-identity .stage-avatar { width: 40px; height: 40px; font-size: 18px; }
}

.stage-avatar {
  width: 56px;
  height: 56px;
  border-radius: 16px;
  background: rgba(252, 253, 251, 0.18);
  border: 1px solid rgba(252, 253, 251, 0.34);
  backdrop-filter: blur(8px);
  display: grid;
  place-items: center;
  font-size: 24px;
  font-weight: 800;
  flex: none;
}

.stage-title {
  margin: 6px 0 4px;
  font-size: 22px;
  font-weight: 750;
  letter-spacing: -0.03em;
  color: #ffffff;
}

.stage-speech {
  display: inline-block;
  margin-top: 2px;
  padding: 6px 12px;
  border-radius: 10px;
  background: rgba(12, 24, 19, 0.36);
  border: 1px solid rgba(255, 255, 255, 0.16);
  backdrop-filter: blur(8px);
  font-size: 12.5px;
  line-height: 1.5;
  color: rgba(252, 253, 251, 0.94);
  max-width: 620px;
}

.stage-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 10px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 600;
  background: rgba(12, 24, 19, 0.34);
  border: 1px solid rgba(255, 255, 255, 0.18);
  color: rgba(252, 253, 251, 0.92);
  backdrop-filter: blur(8px);
}

.stage-pill.is-live {
  background: rgba(36, 98, 70, 0.6);
  border-color: rgba(143, 209, 166, 0.45);
}

.stage-pill.is-location {
  background: rgba(252, 253, 251, 0.22);
  border-color: rgba(252, 253, 251, 0.38);
  color: #ffffff;
}

.stage-btn,
.stage-select {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 12px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
  color: #ffffff;
  background: rgba(12, 24, 19, 0.42);
  border: 1px solid rgba(255, 255, 255, 0.22);
  backdrop-filter: blur(10px);
  cursor: pointer;
  transition: background 140ms ease, transform 120ms ease;
}

.stage-select option {
  color: #1e2c24;
  background: #fcfdfb;
}

.stage-btn:hover:not(:disabled) {
  background: rgba(12, 24, 19, 0.62);
}

.stage-btn.is-primary {
  background: rgba(252, 253, 251, 0.94);
  color: #1e2c24;
  border-color: transparent;
}

.stage-btn.is-primary:hover:not(:disabled) {
  background: #ffffff;
}

.rain-drop {
  animation: stage-rain 1.4s linear infinite;
}

.snow-flake {
  animation: stage-snow 3.4s ease-in-out infinite;
}

@keyframes stage-rain {
  0% { transform: translate(0, -10px); opacity: 0; }
  30% { opacity: 0.7; }
  100% { transform: translate(-10px, 34px); opacity: 0; }
}

@keyframes stage-snow {
  0%, 100% { transform: translate(0, 0); opacity: 0.45; }
  50% { transform: translate(6px, 14px); opacity: 0.9; }
}
</style>
