<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { apiGet, apiPost, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { logAudit } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import BaseDrawer from "@/components/BaseDrawer.vue";

interface ScheduleSlot {
  id: string;
  start?: string | number;
  end?: string | number;
  start_label?: string;
  end_label?: string;
  activity: string;
  fact_kind?: string;
  location?: string;
  place_id?: string;
  is_outing?: boolean;
  activity_code?: string;
  mood?: string;
  status?: "past" | "current" | "upcoming" | string;
  date?: string;
  original?: string;
}

interface KeyframeItem {
  id?: number | string;
  occurred?: string | number;
  occurred_at?: number;
  date?: string;
  time_label?: string;
  kind?: string;
  clock_label?: string;
  weather_label?: string;
  place_name?: string;
  pose?: string;
  summary?: string;
  payload?: Record<string, unknown>;
}

interface BodyState {
  energy?: number;
  satiety?: number;
  hydration?: number;
  reasons?: string[] | Record<string, unknown>;
}

interface SchedulePayload {
  persona_id?: string;
  plan_date?: string;
  selected_date?: string;
  available_dates?: string[];
  subjective_state?: string;
  body?: BodyState;
  growth?: Record<string, unknown>;
  daily_plan?: ScheduleSlot[];
  agenda?: ScheduleSlot[];
  agenda_total?: number;
  keyframes?: KeyframeItem[];
}

const props = defineProps<{
  apiPrefix: string;
  personaId: string;
}>();

const emit = defineEmits<{ changed: [] }>();

const loading = ref(false);
const regenerating = ref(false);
const selectedDate = ref("");
const lastPlanDate = ref("");
const agendaSearch = ref("");
const payload = ref<SchedulePayload>({});

// Add/Edit Schedule Slot Drawer
const drawerOpen = ref(false);
const saving = ref(false);
const editingSlot = ref<ScheduleSlot | null>(null);
const slotForm = reactive({
  id: "",
  start: "09:00",
  end: "10:30",
  activity: "",
  fact_kind: "routine",
});

const dailyPlan = computed(() => payload.value.daily_plan ?? []);
const availableDates = computed(() => payload.value.available_dates ?? []);
const keyframes = computed(() => payload.value.keyframes ?? []);

const filteredAgenda = computed(() => {
  const list = payload.value.agenda ?? [];
  const q = agendaSearch.value.trim().toLowerCase();
  if (!q) return list.slice(0, 60);
  return list
    .filter((item) => {
      const hay = `${item.activity || ""} ${item.start_label || item.start || ""} ${item.fact_kind || ""} ${item.date || ""}`.toLowerCase();
      return hay.includes(q);
    })
    .slice(0, 60);
});

const bodyMeters = computed(() => {
  const b = payload.value.body ?? {};
  const toPct = (v?: number) => {
    if (v == null || !Number.isFinite(Number(v))) return null;
    const n = Number(v);
    return Math.max(0, Math.min(100, Math.round(n <= 1.05 ? n * 100 : n)));
  };
  return [
    { key: "energy", label: "精力 Energy", pct: toPct(b.energy), color: "var(--ds-accent)" },
    { key: "satiety", label: "饱腹 Satiety", pct: toPct(b.satiety), color: "var(--ds-terracotta)" },
    { key: "hydration", label: "水分 Hydration", pct: toPct(b.hydration), color: "var(--ds-info)" },
  ].filter((m) => m.pct !== null);
});

const bodyReasons = computed(() => {
  const r = payload.value.body?.reasons;
  if (!r) return [];
  if (Array.isArray(r)) return r.map((x) => String(x)).filter(Boolean);
  if (typeof r === "object") {
    return Object.entries(r)
      .filter(([, v]) => Boolean(v))
      .map(([k, v]) => `${k}: ${String(v)}`);
  }
  return [];
});

const growthBadges = computed(() => {
  const g = payload.value.growth;
  if (!g || typeof g !== "object") return [];
  const LABELS: Record<string, string> = {
    gardening: "园艺照料",
    writing: "写作练习",
    reading: "深度阅读",
    cooking: "烹饪料理",
  };
  return Object.entries(g).map(([k, v]) => {
    const val =
      typeof v === "object" && v !== null
        ? (v as Record<string, unknown>).count ?? (v as Record<string, unknown>).sessions ?? JSON.stringify(v)
        : v;
    return { key: k, label: LABELS[k] || k, value: String(val ?? 0) };
  });
});

function slotTimeRange(s: ScheduleSlot): string {
  const a = s.start_label || (s.start != null ? String(s.start) : "");
  const b = s.end_label || (s.end != null ? String(s.end) : "");
  if (a && b) return `${a} – ${b}`;
  return a || b || "全天";
}

function statusMeta(st?: string): { label: string; cls: string } {
  if (st === "current") return { label: "正在进行", cls: "badge-accent" };
  if (st === "upcoming") return { label: "待进行", cls: "badge-info" };
  if (st === "past") return { label: "已过", cls: "" };
  return { label: st || "计划", cls: "" };
}

function kfField(kf: KeyframeItem, key: "clock_label" | "weather_label" | "place_name" | "pose"): string {
  const direct = kf[key];
  if (direct) return String(direct);
  const fromPayload = kf.payload?.[key];
  return fromPayload ? String(fromPayload) : "";
}

function formatOccurred(val?: string | number): string {
  if (!val) return "";
  if (typeof val === "number") {
    try {
      return new Date(val * (val > 1e12 ? 1 : 1000)).toLocaleString("zh-CN", {
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      });
    } catch {
      return String(val);
    }
  }
  return String(val).replace("T", " ").slice(0, 16);
}

async function loadSchedule(explicitDate?: string) {
  loading.value = true;
  try {
    const queryDate = explicitDate !== undefined ? explicitDate : selectedDate.value;
    const raw = await apiGet(`${props.apiPrefix}/schedule`, {
      persona_id: props.personaId,
      date: queryDate || undefined,
    });
    const data = unwrapWorld<SchedulePayload>(raw);
    const prevPlanDate = lastPlanDate.value;
    const nextPlanDate = data.plan_date || "";

    // If plan_date rolled over across midnight while viewing "today", auto-advance selectedDate to the new plan_date
    if (nextPlanDate && (!selectedDate.value || (prevPlanDate && selectedDate.value === prevPlanDate && nextPlanDate !== prevPlanDate))) {
      selectedDate.value = nextPlanDate;
      lastPlanDate.value = nextPlanDate;
      if (queryDate && queryDate !== nextPlanDate) {
        const freshRaw = await apiGet(`${props.apiPrefix}/schedule`, {
          persona_id: props.personaId,
          date: nextPlanDate,
        });
        payload.value = unwrapWorld<SchedulePayload>(freshRaw);
        return;
      }
    } else if (nextPlanDate) {
      lastPlanDate.value = nextPlanDate;
    }

    payload.value = data;
  } catch (err) {
    pushToast(`加载日程与作息失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    loading.value = false;
  }
}

async function regenerateTodaySchedule() {
  const ok = await confirmAction({
    title: "重新生成今日日程",
    target: `${props.personaId} · ${payload.value.plan_date || "今日"}`,
    message: "确定为当前角色重新生成今日日程安排吗？原有历史日程会自动保留在完整日程档案中。",
    confirmLabel: "确认生成今日日程",
    danger: false,
  });
  if (!ok) return;
  regenerating.value = true;
  try {
    const raw = await apiPost(`${props.apiPrefix}/schedule`, {
      persona_id: props.personaId,
      action: "regenerate",
      use_llm: true,
    });
    const data = unwrapWorld<SchedulePayload>(raw);
    if (data?.plan_date) {
      selectedDate.value = data.plan_date;
      lastPlanDate.value = data.plan_date;
    }
    if (data && Array.isArray(data.daily_plan)) {
      payload.value = data;
    } else {
      await loadSchedule(selectedDate.value);
    }
    void logAudit("world", "regenerate_daily_schedule", {
      persona_id: props.personaId,
      plan_date: selectedDate.value || payload.value.plan_date,
    });
    pushToast(`已生成 ${selectedDate.value || "今日"} 的最新日程`, "success");
    emit("changed");
  } catch (err) {
    pushToast(`生成今日日程失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    regenerating.value = false;
  }
}

function openSlotDrawer(slot?: ScheduleSlot) {
  editingSlot.value = slot ?? null;
  slotForm.id = slot?.id || "";
  slotForm.start = slot?.start_label || (typeof slot?.start === "string" ? slot.start : "09:00");
  slotForm.end = slot?.end_label || (typeof slot?.end === "string" ? slot.end : "10:30");
  slotForm.activity = slot?.activity || "";
  slotForm.fact_kind = slot?.fact_kind || "routine";
  drawerOpen.value = true;
}

async function saveSlot() {
  if (!slotForm.activity.trim()) {
    pushToast("请填写日程活动内容", "error");
    return;
  }
  saving.value = true;
  try {
    // Keep the original date and ID. The server merges only editable fields into this slot.
    const date = editingSlot.value?.date || selectedDate.value || payload.value.plan_date || undefined;
    await apiPost(`${props.apiPrefix}/schedule`, {
      persona_id: props.personaId,
      action: "upsert",
      date,
      item: {
        id: slotForm.id || undefined,
        date,
        start_label: slotForm.start.trim(),
        end_label: slotForm.end.trim(),
        activity: slotForm.activity.trim(),
        fact_kind: slotForm.fact_kind.trim() || "routine",
      },
    });
    void logAudit("world", "upsert_schedule_slot", { persona_id: props.personaId, id: slotForm.id, date });
    drawerOpen.value = false;
    pushToast("日程项已保存", "success");
    await loadSchedule();
    emit("changed");
  } catch (err) {
    pushToast(`保存日程失败：${err instanceof Error ? err.message : String(err)}`, "error");
  } finally {
    saving.value = false;
  }
}

async function deleteSlot(slot: ScheduleSlot) {
  const ok = await confirmAction({
    title: "删除日程项",
    target: `${slotTimeRange(slot)} · ${slot.activity}`,
    message: "确定从今日时间轴中移除这条日程安排吗？",
    confirmLabel: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await apiPost(`${props.apiPrefix}/schedule`, {
      persona_id: props.personaId,
      action: "delete",
      item: { id: slot.id },
      id: slot.id,
      date: selectedDate.value || payload.value.plan_date || undefined,
    });
    void logAudit("world", "delete_schedule_slot", { persona_id: props.personaId, id: slot.id });
    pushToast("已移除该日程项", "success");
    await loadSchedule();
    emit("changed");
  } catch (err) {
    pushToast(`删除日程失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

watch(
  () => props.personaId,
  () => {
    drawerOpen.value = false;
    editingSlot.value = null;
    selectedDate.value = "";
    lastPlanDate.value = "";
    void loadSchedule("");
  },
);

onMounted(() => {
  void loadSchedule();
});
</script>

<template>
  <div class="stack">
    <!-- Subjective State & Body Meters Bar -->
    <section v-if="payload.subjective_state || bodyMeters.length || growthBadges.length" class="card stack" style="gap: 14px">
      <div class="grid-2" style="align-items: start; gap: 18px">
        <div class="stack" style="gap: 10px">
          <div>
            <div class="eyebrow">SUBJECTIVE STATE &amp; GROWTH</div>
            <h3 class="card-title" style="margin-top: 2px">角色此刻主观心境</h3>
          </div>
          <blockquote
            v-if="payload.subjective_state"
            style="margin: 0; padding: 12px 15px; border-left: 3px solid var(--ds-accent); background: var(--ds-accent-soft); border-radius: 0 var(--ds-radius-sm) var(--ds-radius-sm) 0; font-size: 13.5px; line-height: 1.68"
          >
            {{ payload.subjective_state }}
          </blockquote>
          <div v-else class="muted" style="font-size: 13px">暂无最新主观心境记录。</div>

          <div v-if="growthBadges.length" class="row" style="gap: 6px; flex-wrap: wrap">
            <span class="muted" style="font-size: 11.5px">日常积累：</span>
            <span v-for="g in growthBadges" :key="g.key" class="badge badge-terracotta">
              {{ g.label }} · {{ g.value }}
            </span>
          </div>
        </div>

        <div class="stack" style="gap: 10px">
          <div class="row-between">
            <div>
              <div class="eyebrow">PHYSIOLOGICAL RHYTHM</div>
              <h3 class="card-title" style="margin-top: 2px">生理状态仪表</h3>
            </div>
            <span v-if="payload.plan_date" class="badge badge-info mono">{{ payload.plan_date }}</span>
          </div>

          <div v-if="bodyMeters.length" class="stack" style="gap: 9px">
            <div v-for="m in bodyMeters" :key="m.key" class="stack" style="gap: 4px">
              <div class="row-between" style="font-size: 12.5px">
                <span style="font-weight: 600">{{ m.label }}</span>
                <span class="mono" style="font-weight: 650">{{ m.pct }}%</span>
              </div>
              <div class="progress-track" style="height: 8px">
                <div class="progress-fill" :style="{ width: `${m.pct}%`, background: m.color }" />
              </div>
            </div>
          </div>
          <div v-else class="muted" style="font-size: 12.5px">暂无生理状态数值。</div>

          <div v-if="bodyReasons.length" class="row" style="gap: 5px; flex-wrap: wrap">
            <span v-for="(r, i) in bodyReasons" :key="i" class="badge" style="font-size: 11px">{{ r }}</span>
          </div>
        </div>
      </div>
    </section>

    <!-- Today's Daily Plan Timeline -->
    <section class="card stack">
      <div class="row-between" style="flex-wrap: wrap; gap: 10px">
        <div>
          <div class="eyebrow">DAILY SCHEDULE TIMELINE</div>
          <h3 class="card-title" style="margin-top: 2px">
            日程时间轴（{{ selectedDate || payload.plan_date || "今日" }} · {{ dailyPlan.length }} 项）
          </h3>
        </div>
        <div class="row" style="flex-wrap: wrap">
          <select
            v-if="availableDates.length"
            v-model="selectedDate"
            class="select mono"
            style="width: 155px"
            @change="loadSchedule()"
          >
            <option v-for="d in availableDates" :key="d" :value="d">{{ d }}</option>
          </select>
          <button
            type="button"
            class="btn btn-sm"
            :disabled="regenerating || loading"
            @click="regenerateTodaySchedule"
          >
            <AppIcon name="wand" :size="13" />
            <span>{{ regenerating ? "生成中..." : "生成今日日程" }}</span>
          </button>
          <button type="button" class="btn btn-sm btn-primary" @click="openSlotDrawer()">
            <AppIcon name="sparkles" :size="13" /> 新增日程
          </button>
          <button type="button" class="btn btn-sm" :disabled="loading" @click="loadSchedule()">
            <AppIcon name="refresh" :size="13" />
          </button>
        </div>
      </div>

      <div v-if="loading && !dailyPlan.length" class="stack">
        <div v-for="n in 4" :key="n" class="skeleton" style="height: 58px" />
      </div>

      <div v-else-if="dailyPlan.length" class="timeline">
        <div
          v-for="slot in dailyPlan"
          :key="slot.id"
          class="timeline-item"
          :style="
            slot.status === 'current'
              ? 'border-color: var(--ds-accent); background: var(--ds-accent-soft)'
              : slot.status === 'past'
                ? 'opacity: 0.72'
                : ''
          "
        >
          <span
            class="timeline-dot"
            :class="{ 'is-diary': slot.status === 'current', 'is-info': slot.status === 'upcoming' }"
          />
          <div class="row-between" style="flex-wrap: wrap; gap: 8px">
            <div class="row" style="gap: 8px; flex-wrap: wrap">
              <span class="badge mono" :class="slot.status === 'current' ? 'badge-accent' : ''">
                {{ slotTimeRange(slot) }}
              </span>
              <strong style="font-size: 13.5px">{{ slot.activity }}</strong>
              <span v-if="slot.fact_kind" class="badge">{{ slot.fact_kind }}</span>
              <span v-if="slot.location" class="muted">{{ slot.is_outing ? "外出 · " : "" }}{{ slot.location }}</span>
              <span class="badge" :class="statusMeta(slot.status).cls">
                {{ statusMeta(slot.status).label }}
              </span>
            </div>
            <div class="row">
              <button type="button" class="btn btn-sm btn-ghost" @click="openSlotDrawer(slot)">编辑</button>
              <button type="button" class="btn btn-sm btn-ghost" style="color: var(--ds-danger)" @click="deleteSlot(slot)">
                <AppIcon name="trash" :size="12" />
              </button>
            </div>
          </div>
        </div>
      </div>
      <div v-else class="empty-state">
        <AppIcon name="clock" :size="24" />
        <span>当前日期暂无时间轴日程安排，可切换历史日期或点击右上角新增。</span>
      </div>
    </section>

    <!-- Bottom 2-Col: Full Historical Agenda (168) + Timeline Keyframes (71) -->
    <div class="grid-2" style="align-items: start">
      <section class="card stack">
        <div class="row-between" style="flex-wrap: wrap; gap: 8px">
          <div>
            <div class="eyebrow">HISTORICAL AGENDA ARCHIVE</div>
            <h3 class="card-title" style="margin-top: 2px">完整日程档案（{{ payload.agenda_total ?? payload.agenda?.length ?? 0 }}）</h3>
          </div>
          <input
            v-model="agendaSearch"
            type="text"
            class="input"
            style="width: 190px; padding: 5px 10px"
            placeholder="筛选日程关键词..."
          />
        </div>

        <div v-if="filteredAgenda.length" class="stack" style="gap: 7px; max-height: 400px; overflow-y: auto">
          <article v-for="(item, idx) in filteredAgenda" :key="item.id || idx" class="card-subtle" style="padding: 9px 11px">
            <div class="row-between" style="gap: 8px">
              <strong style="font-size: 13px">{{ item.activity }}</strong>
              <span class="badge mono" style="flex: none">{{ slotTimeRange(item) }}</span>
            </div>
            <div class="row" style="gap: 6px; margin-top: 4px">
              <span v-if="item.date" class="muted mono" style="font-size: 11px">{{ item.date }}</span>
              <span v-if="item.fact_kind" class="badge" style="font-size: 10.5px">{{ item.fact_kind }}</span>
            </div>
          </article>
        </div>
        <div v-else class="empty-state">暂无匹配的历史日程记录。</div>
      </section>

      <section class="card stack">
        <div class="row-between">
          <div>
            <div class="eyebrow">TIMELINE KEYFRAMES</div>
            <h3 class="card-title" style="margin-top: 2px">时刻关键帧轨迹（{{ keyframes.length }}）</h3>
          </div>
          <span class="badge badge-terracotta">实况快照</span>
        </div>

        <div v-if="keyframes.length" class="timeline" style="max-height: 400px; overflow-y: auto">
          <div v-for="(kf, idx) in keyframes.slice(0, 40)" :key="kf.id ?? idx" class="timeline-item" style="padding: 9px 11px">
            <span class="timeline-dot" />
            <div class="row-between" style="gap: 6px; flex-wrap: wrap">
              <div class="row" style="gap: 5px; flex-wrap: wrap">
                <span v-if="kf.time_label || kfField(kf, 'clock_label')" class="badge badge-accent">
                  {{ kf.time_label || kfField(kf, "clock_label") }}
                </span>
                <span v-if="kfField(kf, 'place_name')" class="badge badge-info">{{ kfField(kf, "place_name") }}</span>
                <span v-if="kfField(kf, 'weather_label')" class="badge">{{ kfField(kf, "weather_label") }}</span>
                <span v-if="kfField(kf, 'pose')" class="badge badge-terracotta">{{ kfField(kf, "pose") }}</span>
              </div>
              <span class="muted mono" style="font-size: 10.5px">
                {{ formatOccurred(kf.occurred ?? kf.occurred_at) }}
              </span>
            </div>
            <div v-if="kf.summary || kf.kind" class="muted" style="font-size: 12px; margin-top: 4px">
              {{ kf.summary || kf.kind }}
            </div>
          </div>
        </div>
        <div v-else class="empty-state">暂无时刻关键帧轨迹。</div>
      </section>
    </div>

    <!-- Add / Edit Schedule Slot Drawer -->
    <BaseDrawer
      :open="drawerOpen"
      :title="slotForm.id ? '编辑日程项' : '新增日程项'"
      :subtitle="`目标人设：${personaId}`"
      @close="drawerOpen = false"
    >
      <div class="stack" style="gap: 12px">
        <div class="grid-2">
          <label class="field">
            <span class="field-label">开始时间</span>
            <input v-model="slotForm.start" class="input mono" placeholder="09:00" />
          </label>
          <label class="field">
            <span class="field-label">结束时间</span>
            <input v-model="slotForm.end" class="input mono" placeholder="10:30" />
          </label>
        </div>
        <label class="field">
          <span class="field-label">日程活动内容</span>
          <input v-model="slotForm.activity" class="input" placeholder="如：在窗边整理随身素描本、散步买咖啡" />
          <span v-if="editingSlot?.location" class="muted">
            {{ slotForm.activity.trim() === editingSlot.activity.trim()
              ? `保留原地点「${editingSlot.location}」和出行状态`
              : "活动内容已改变，保存时会重新判断地点和出行状态。" }}
          </span>
        </label>
        <label class="field">
          <span class="field-label">分类标签</span>
          <select v-model="slotForm.fact_kind" class="select">
            <option value="plan">计划 (plan)</option>
            <option value="routine">日常作息 (routine)</option>
            <option value="writing">创作写作 (writing)</option>
            <option value="reading">阅读见闻 (reading)</option>
            <option value="outing">外出探索 (outing)</option>
            <option value="rest">休憩睡眠 (rest)</option>
          </select>
        </label>
      </div>
      <template #footer>
        <button type="button" class="btn" @click="drawerOpen = false">取消</button>
        <button type="button" class="btn btn-primary" :disabled="saving" @click="saveSlot">
          {{ saving ? "保存中..." : "保存日程" }}
        </button>
      </template>
    </BaseDrawer>
  </div>
</template>
