<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from "vue";
import { useDynamics } from "@/composables/useDynamics";
import { useTheme } from "@/composables/useTheme";
import AppIcon from "@/components/AppIcon.vue";
import ConfirmDialog from "@/components/ConfirmDialog.vue";
import CommandPalette, { type PaletteCommand } from "@/components/CommandPalette.vue";
import AuditLogDrawer from "@/components/AuditLogDrawer.vue";
import CoreOverviewView from "@/views/CoreOverviewView.vue";
import ExtensionsSlotsView from "@/views/ExtensionsSlotsView.vue";
import ConfigConsoleView from "@/views/ConfigConsoleView.vue";
import MemoryView from "@/views/MemoryView.vue";
import WorldView from "@/views/WorldView.vue";
import VisualView from "@/views/VisualView.vue";
import SteamView from "@/views/SteamView.vue";
import SchemaTabRenderer from "@/components/SchemaTabRenderer.vue";
import IframeTabMounter from "@/components/IframeTabMounter.vue";

const {
  capabilities,
  plugins,
  officialTabs,
  extensionTabs,
  activeTabId,
  requestedCoreSubtab,
  requestedWorldSubtab,
  activeTab,
  trippedSlotsCount,
  loading,
  backendError,
  offlineMockMode,
  lastConnectionError,
  toasts,
  refreshAll,
  toggleMockMode,
} = useDynamics();

const { theme, setTheme } = useTheme();
const railExpanded = ref(false);
const mobileMenuOpen = ref(false);
const paletteOpen = ref(false);
const auditOpen = ref(false);

function selectTab(tabId: string) {
  activeTabId.value = tabId;
  mobileMenuOpen.value = false;
}

const currentEyebrow = computed(() => {
  if (activeTabId.value === "__config_console__") return "3-PANE CONFIG CONSOLE · LIVE PREVIEW";
  if (activeTabId.value === "__extensions__") return "SDK V2 GOVERNANCE · SLOTS";
  if (activeTab.value?.tab_id === "core") return "CHAT DYNAMICS OBSERVATORY";
  if (activeTab.value?.tab_id === "memory") return "UNIFIED MEMORY & CHRONICLE ARCHIVE";
  if (activeTab.value?.tab_id === "world") return "LIVING CABIN STAGE & HORIZONS";
  if (activeTab.value?.tab_id === "visual") return "CURATED VISUAL WORKSHOP";
  if (activeTab.value?.tab_id === "steam") return "STEAM ACTIVITY & PLAYTIME MONITOR";
  return "ASTRBOT DYNAMICS V2";
});

const currentTitle = computed(() => {
  if (activeTabId.value === "__config_console__") return "全局参数控制台";
  if (activeTabId.value === "__extensions__") return "扩展与策略槽位";
  return activeTab.value?.title || "群间 Dynamics v2";
});

const paletteCommands = computed<PaletteCommand[]>(() => {
  const cmds: PaletteCommand[] = [
    {
      id: "nav:config-console",
      label: "打开全局参数控制台（3 栏实时预览）",
      category: "专业配置",
      hint: "统一搜索与预览全部 4 大模块参数，带防误触编辑锁",
      icon: "settings",
      keywords: "config console settings 配置 控制台 预览",
      run: () => selectTab("__config_console__"),
    },
    {
      id: "nav:token-usage",
      label: "查看 Token 用量统计",
      category: "可观测性",
      hint: "查看 24h/7d/30d Token 趋势图、插件与模型分布及调用明细",
      icon: "zap",
      keywords: "token usage cost 消耗 用量 统计 账单",
      run: () => {
        requestedCoreSubtab.value = "tokens";
        selectTab("core");
      },
    },
    {
      id: "nav:world-schedule",
      label: "查看角色日程与作息",
      category: "群间世界",
      hint: "查看今日时间轴日程、精力/饱腹/水分状态与历史日程轨迹",
      icon: "clock",
      keywords: "schedule agenda body 日程 作息 精力 时间轴",
      run: () => {
        requestedWorldSubtab.value = "schedule";
        selectTab("world");
      },
    },
    {
      id: "nav:world-works",
      label: "查看生活作品与随身素描本",
      category: "群间世界",
      hint: "沉浸阅读角色原创故事、构思修订手稿与随身素描本",
      icon: "book",
      keywords: "works stories sketchbook 作品 手稿 素描本 故事",
      run: () => {
        requestedWorldSubtab.value = "works";
        selectTab("world");
      },
    },
  ];
  for (const tab of officialTabs.value) {
    const extraKeywords =
      tab.tab_id === "steam"
        ? " 游戏 游玩 时长 成就 绑定 监控 gamepad playtime"
        : "";
    cmds.push({
      id: `tab:${tab.tab_id}`,
      label: `打开模块：${tab.title}`,
      category: "官方模块",
      hint: tab.api_prefix || tab.tab_id,
      icon: tab.icon || "layers",
      keywords: `${tab.tab_id} ${tab.title}${extraKeywords}`,
      run: () => selectTab(tab.tab_id),
    });
  }
  for (const tab of extensionTabs.value) {
    cmds.push({
      id: `ext:${tab.tab_id}`,
      label: `打开扩展：${tab.title}`,
      category: "第三方扩展",
      hint: tab.kind,
      icon: tab.icon || "puzzle",
      keywords: `${tab.tab_id} ${tab.title}`,
      run: () => selectTab(tab.tab_id),
    });
  }
  cmds.push(
    {
      id: "nav:slots",
      label: "扩展与策略槽位治理",
      category: "系统治理",
      hint: "切换 6 大核心策略槽位与查看熔断器状态",
      icon: "sliders",
      keywords: "slots 槽位 扩展 插件",
      run: () => selectTab("__extensions__"),
    },
    {
      id: "open:audit",
      label: "打开管理操作审计日志",
      category: "安全治理",
      hint: "查看近期配置变更、槽位切换与删除记录",
      icon: "history",
      keywords: "audit log 审计 日志 操作记录",
      run: () => {
        auditOpen.value = true;
      },
    },
    {
      id: "action:theme",
      label: theme.value === "day" ? "切换到深色主题（深林观星台）" : "切换到浅色主题（植系手账纸）",
      category: "外观偏好",
      icon: theme.value === "day" ? "moon" : "sun",
      keywords: "theme dark light 主题 深色 浅色",
      run: () => setTheme(theme.value === "day" ? "night" : "day"),
    },
    {
      id: "action:refresh",
      label: "同步刷新全部模块状态",
      category: "快捷操作",
      icon: "refresh",
      keywords: "refresh reload 刷新 同步",
      run: () => {
        void refreshAll(false);
      },
    },
  );
  return cmds;
});

function onGlobalKeydown(e: KeyboardEvent) {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
    e.preventDefault();
    paletteOpen.value = !paletteOpen.value;
  }
}

onMounted(() => {
  window.addEventListener("keydown", onGlobalKeydown);
  void refreshAll(true);
});

onUnmounted(() => {
  window.removeEventListener("keydown", onGlobalKeydown);
});
</script>

<template>
  <div class="app-shell" :class="{ 'rail-expanded': railExpanded }">
    <div v-if="mobileMenuOpen" class="sidebar-backdrop" @click="mobileMenuOpen = false" />

    <!-- 56px Collapsible Icon Rail (expands to 208px) -->
    <aside class="app-sidebar" :class="{ open: mobileMenuOpen }">
      <div class="rail-brand">
        <div class="brand-mark" title="群间 Dynamics v2">群</div>
        <div v-if="railExpanded" style="min-width: 0">
          <div class="brand-title">群间 Dynamics</div>
          <div class="brand-meta">
            <span class="pulse-dot" :class="{ 'is-warn': offlineMockMode, 'is-danger': Boolean(backendError) }" />
            <span>v{{ capabilities?.sdk_version ?? "2.0" }}</span>
            <span>·</span>
            <span>{{ plugins.length }} 模块</span>
          </div>
        </div>
      </div>

      <div class="rail-divider" />

      <div v-if="railExpanded" class="nav-section-label">
        <span>模块观星台</span>
        <span class="badge" style="font-size: 10px">{{ officialTabs.length }}</span>
      </div>
      <nav class="nav-list" aria-label="官方模块">
        <button
          v-for="tab in officialTabs"
          :key="tab.tab_id"
          class="nav-item"
          :class="{ active: activeTabId === tab.tab_id }"
          :title="tab.title"
          @click="selectTab(tab.tab_id)"
        >
          <AppIcon :name="tab.icon || 'layers'" :size="17" style="flex: none" />
          <span v-if="railExpanded" class="nav-item-label">{{ tab.title }}</span>
        </button>
      </nav>

      <template v-if="extensionTabs.length">
        <div class="rail-divider" />
        <div v-if="railExpanded" class="nav-section-label">
          <span>第三方扩展</span>
          <span class="badge badge-info" style="font-size: 10px">{{ extensionTabs.length }}</span>
        </div>
        <nav class="nav-list" aria-label="第三方扩展">
          <button
            v-for="tab in extensionTabs"
            :key="tab.tab_id"
            class="nav-item"
            :class="{ active: activeTabId === tab.tab_id }"
            :title="tab.title"
            @click="selectTab(tab.tab_id)"
          >
            <AppIcon :name="tab.icon || (tab.kind === 'iframe' ? 'window' : 'puzzle')" :size="17" style="flex: none" />
            <span v-if="railExpanded" class="nav-item-label">{{ tab.title }}</span>
          </button>
        </nav>
      </template>

      <div class="rail-divider" />

      <div v-if="railExpanded" class="nav-section-label">
        <span>专业治理</span>
      </div>
      <nav class="nav-list" aria-label="系统治理">
        <button
          class="nav-item"
          :class="{ active: activeTabId === '__config_console__' }"
          title="控制台配置（全部参数 + 实时预览）"
          @click="selectTab('__config_console__')"
        >
          <AppIcon name="settings" :size="17" style="flex: none" />
          <span v-if="railExpanded" class="nav-item-label">控制台配置</span>
        </button>
        <button
          class="nav-item"
          :class="{ active: activeTabId === '__extensions__' }"
          title="扩展与策略槽位"
          @click="selectTab('__extensions__')"
        >
          <AppIcon name="sliders" :size="17" style="flex: none" />
          <span v-if="railExpanded" class="nav-item-label">扩展与策略槽位</span>
          <span v-if="!railExpanded && trippedSlotsCount > 0" class="rail-badge-dot" />
          <span v-else-if="railExpanded && trippedSlotsCount > 0" class="badge badge-danger">
            {{ trippedSlotsCount }}
          </span>
        </button>
      </nav>

      <div class="sidebar-footer">
        <button
          class="nav-item"
          :title="railExpanded ? '折叠为窄图标栏' : '展开导航标签'"
          @click="railExpanded = !railExpanded"
        >
          <AppIcon name="panel-left" :size="16" style="flex: none" />
          <span v-if="railExpanded" class="nav-item-label">折叠导航栏</span>
        </button>
        <button
          class="nav-item"
          :title="offlineMockMode ? '退出离线模拟' : '离线演示模式'"
          @click="toggleMockMode"
        >
          <AppIcon :name="offlineMockMode ? 'zap' : 'eye'" :size="16" style="flex: none" />
          <span v-if="railExpanded" class="nav-item-label">
            {{ offlineMockMode ? "退出离线模拟" : "离线演示模式" }}
          </span>
        </button>
      </div>
    </aside>

    <!-- 1680px Airy Canvas + Sticky Floating Frosted-Glass Topbar -->
    <div class="app-main">
      <header class="app-topbar">
        <div class="topbar-left">
          <button class="btn btn-sm mobile-menu-btn" aria-label="打开菜单" @click="mobileMenuOpen = !mobileMenuOpen">
            <AppIcon name="menu" :size="16" />
          </button>
          <div style="min-width: 0">
            <div class="eyebrow">{{ currentEyebrow }}</div>
            <div class="row" style="gap: 8px">
              <span style="font-weight: 700; font-size: 15.5px; letter-spacing: -0.02em">{{ currentTitle }}</span>
              <span v-if="offlineMockMode" class="badge badge-warn">离线模拟</span>
              <span v-else-if="backendError" class="badge badge-danger">连接异常</span>
              <span v-else class="badge badge-accent">
                <span class="pulse-dot" style="width: 6px; height: 6px" /> 实时在线
              </span>
            </div>
          </div>
        </div>

        <div class="topbar-right">
          <button
            type="button"
            class="btn btn-sm"
            title="快捷命令面板 (Ctrl+K)"
            @click="paletteOpen = true"
          >
            <AppIcon name="search" :size="14" />
            <span>快捷跳转</span>
            <kbd class="kbd-hint">Ctrl K</kbd>
          </button>
          <button
            type="button"
            class="btn btn-sm"
            title="查看管理审计日志"
            @click="auditOpen = true"
          >
            <AppIcon name="history" :size="14" />
            <span>审计日志</span>
          </button>
          <button
            type="button"
            class="btn btn-sm"
            :title="theme === 'day' ? '切换深林夜色' : '切换植系纸感'"
            @click="setTheme(theme === 'day' ? 'night' : 'day')"
          >
            <AppIcon :name="theme === 'day' ? 'moon' : 'sun'" :size="14" />
            <span>{{ theme === "day" ? "深色" : "浅色" }}</span>
          </button>
          <button class="btn btn-sm" :disabled="loading" @click="refreshAll(false)">
            <AppIcon name="refresh" :size="14" />
            <span>{{ loading ? "同步中..." : "刷新" }}</span>
          </button>
        </div>
      </header>

      <main class="page-content">
        <div
          v-if="offlineMockMode"
          class="alert alert-danger row-between"
          style="border-width: 1.5px; font-weight: 550"
        >
          <div class="row">
            <AppIcon name="alert" :size="18" style="flex: none" />
            <div>
              <strong>离线模拟预览模式 — 当前为演示数据（非线上实时数据）：</strong>
              {{ lastConnectionError || "正在展示本地模拟数据，所有修改不会写入线上 AstrBot。" }}
            </div>
          </div>
          <button class="btn btn-sm" @click="toggleMockMode">切回线上核心</button>
        </div>

        <div v-else-if="backendError" class="alert alert-danger row-between">
          <div class="row">
            <AppIcon name="alert" :size="18" style="flex: none" />
            <div>
              <strong>后端连接异常：</strong>{{ backendError }}
            </div>
          </div>
          <div class="row">
            <button class="btn btn-sm" @click="refreshAll(false)">重试</button>
            <button class="btn btn-sm" @click="toggleMockMode">进入离线预览</button>
          </div>
        </div>

        <ConfigConsoleView v-if="activeTabId === '__config_console__'" />
        <ExtensionsSlotsView v-else-if="activeTabId === '__extensions__'" />

        <template v-else-if="activeTab">
          <CoreOverviewView
            v-if="activeTab.kind === 'official' && activeTab.tab_id === 'core'"
            :api-prefix="activeTab.api_prefix || '/api/dynamics/core'"
          />
          <MemoryView
            v-else-if="activeTab.kind === 'official' && activeTab.tab_id === 'memory'"
            :api-prefix="activeTab.api_prefix || '/api/dynamics/memory'"
          />
          <WorldView
            v-else-if="activeTab.kind === 'official' && activeTab.tab_id === 'world'"
            :tab="activeTab"
          />
          <VisualView
            v-else-if="activeTab.kind === 'official' && activeTab.tab_id === 'visual'"
            :api-prefix="activeTab.api_prefix || '/api/dynamics/visual'"
          />
          <SteamView
            v-else-if="activeTab.kind === 'official' && activeTab.tab_id === 'steam'"
            :api-prefix="activeTab.api_prefix || '/api/dynamics/steam'"
          />
          <SchemaTabRenderer v-else-if="activeTab.kind === 'schema'" :tab="activeTab" />
          <IframeTabMounter v-else-if="activeTab.kind === 'iframe'" :tab="activeTab" />
          <div v-else class="empty-state">
            <AppIcon name="puzzle" :size="24" />
            <span>暂不支持的标签页类型：<span class="mono">{{ activeTab.kind }}</span>（{{ activeTab.tab_id }}）。</span>
          </div>
        </template>

        <div v-else-if="loading" class="stack">
          <div class="kpi-strip">
            <div v-for="n in 4" :key="n" class="kpi-cell"><div class="skeleton" style="height: 62px" /></div>
          </div>
          <div class="grid-2">
            <div class="skeleton" style="height: 260px" />
            <div class="skeleton" style="height: 260px" />
          </div>
        </div>

        <div v-else class="empty-state">
          <AppIcon name="layers" :size="24" />
          <span>暂无可用标签页。</span>
        </div>
      </main>
    </div>

    <div v-if="toasts.length" class="toast-stack" role="status" aria-live="polite">
      <div v-for="t in toasts" :key="t.id" class="toast" :class="`toast-${t.kind}`">
        <AppIcon
          :name="t.kind === 'success' ? 'check-circle' : t.kind === 'error' ? 'x-circle' : 'sparkles'"
          :size="16"
          :style="{
            color:
              t.kind === 'success'
                ? 'var(--ds-success)'
                : t.kind === 'error'
                  ? 'var(--ds-danger)'
                  : 'var(--ds-info)',
            flex: 'none',
          }"
        />
        <span>{{ t.message }}</span>
      </div>
    </div>

    <ConfirmDialog />
    <CommandPalette :open="paletteOpen" :commands="paletteCommands" @close="paletteOpen = false" />
    <AuditLogDrawer :open="auditOpen" @close="auditOpen = false" />
  </div>
</template>
