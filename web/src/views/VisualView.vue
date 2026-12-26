<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { apiGet } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { navigate, position } from "@/composables/consoleNavigation";
import { confirmDiscardDirty } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import VisualGalleryTab from "@/views/visual/VisualGalleryTab.vue";
import VisualSplitterTab from "@/views/visual/VisualSplitterTab.vue";
import VisualStudioTab from "@/views/visual/VisualStudioTab.vue";
import VisualGovernanceTab from "@/views/visual/VisualGovernanceTab.vue";

interface VisualOverview {
  counts?: Record<string, number>;
  active_image_backend?: string;
  categories?: string[];
  duplicate_clusters?: number;
}

const props = defineProps<{ apiPrefix: string }>();

type VisualSubtab = "stickers" | "splitter" | "characters" | "studio" | "governance";
const subtab = ref<VisualSubtab>(position?.value.tab === "visual" ? position.value.sub as VisualSubtab : "stickers");

async function selectSubtab(next: VisualSubtab) {
  if (next === subtab.value) return;
  if (typeof navigate === "function" ? await navigate({tab:"visual", sub:next}) : await confirmDiscardDirty("切换子标签页")) subtab.value = next;
}
const overview = ref<VisualOverview>({});
const categories = computed(() => overview.value.categories ?? ["general", "reaction", "cute"]);

async function loadOverview() {
  try {
    overview.value = await apiGet<VisualOverview>(`${props.apiPrefix}/overview`);
  } catch (err) {
    pushToast(`加载群间视觉概览失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

onMounted(loadOverview);
</script>

<template>
  <div class="stack">
    <div class="row-between">
      <div>
        <h2 class="section-heading">群间视觉 · 表情画廊、智能切图与多模态创作</h2>
        <p class="card-desc">
          实景表情缩略图画廊（支持灯箱预览、行内编辑、批量管理与重复合并）、交互切图、角色参考与生图策略。
        </p>
      </div>
      <button class="btn" @click="loadOverview">
        <AppIcon name="refresh" :size="14" /> 刷新概览
      </button>
    </div>

    <!-- Unified Hairline KPI Strip -->
    <div class="kpi-strip">
      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>策展表情库</span>
          <AppIcon name="image" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ overview.counts?.stickers ?? 0 }}</div>
        <div class="kpi-cell-sub">疑似重复簇：{{ overview.duplicate_clusters ?? 0 }}</div>
      </div>

      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>角色参考档案</span>
          <AppIcon name="users" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ overview.counts?.characters ?? 0 }}</div>
        <div class="kpi-cell-sub">支持 VLM 外貌一致性检测</div>
      </div>

      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>多模态生图任务</span>
          <AppIcon name="wand" :size="14" />
        </div>
        <div class="kpi-cell-value">{{ overview.counts?.jobs ?? 0 }}</div>
        <div class="kpi-cell-sub">媒体策略规则：{{ overview.counts?.preferences ?? 0 }} 条</div>
      </div>

      <div class="kpi-cell">
        <div class="kpi-cell-label">
          <span>当前生图后端</span>
          <AppIcon name="sparkles" :size="14" />
        </div>
        <div class="kpi-cell-value" style="font-size: 18px">{{ overview.active_image_backend || "builtin" }}</div>
        <div class="kpi-cell-sub">策略槽位：visual.image_backend</div>
      </div>
    </div>

    <div class="subtabs">
      <button class="subtab" :class="{ active: subtab === 'stickers' }" @click="selectSubtab('stickers')">
        <AppIcon name="image" :size="14" />
        <span>表情画廊与去重</span>
        <span class="subtab-count">{{ overview.counts?.stickers ?? 0 }}</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'splitter' }" @click="selectSubtab('splitter')">
        <AppIcon name="scissors" :size="14" />
        <span>交互智能切图</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'characters' }" @click="selectSubtab('characters')">
        <AppIcon name="users" :size="14" />
        <span>角色参考档案</span>
        <span v-if="overview.counts?.characters" class="subtab-count">{{ overview.counts.characters }}</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'studio' }" @click="selectSubtab('studio')">
        <AppIcon name="wand" :size="14" />
        <span>生图与群偏好</span>
      </button>
      <button class="subtab" :class="{ active: subtab === 'governance' }" @click="selectSubtab('governance')">
        <AppIcon name="shield" :size="14" />
        <span>提示词模板与限流</span>
        <span v-if="overview.counts?.templates" class="subtab-count">{{ overview.counts.templates }}</span>
      </button>
    </div>

    <VisualGalleryTab
      v-if="subtab === 'stickers'"
      :api-prefix="apiPrefix"
      :categories="categories"
      @changed="loadOverview"
    />
    <VisualSplitterTab
      v-else-if="subtab === 'splitter'"
      :api-prefix="apiPrefix"
      :categories="categories"
      @saved="loadOverview"
    />
    <VisualGovernanceTab
      v-else-if="subtab === 'governance'"
      :api-prefix="apiPrefix"
      @changed="loadOverview"
    />
    <VisualStudioTab
      v-else
      :key="subtab"
      :api-prefix="apiPrefix"
      :mode="subtab === 'characters' ? 'characters' : 'studio'"
      @changed="loadOverview"
    />
  </div>
</template>



