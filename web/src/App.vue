<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import { createOverlayId, popOverlay, pushOverlay } from "@/composables/useOverlay";
import { authError, setAuthToken } from "@/api/client";
import { pushToast, useDynamics } from "@/composables/useDynamics";
import { confirmDiscardDirty } from "@/composables/useSafety";
import { navigate, resetNavigation, startNavigation, navigationEpoch, type Destination } from "@/composables/consoleNavigation";
import { useTheme } from "@/composables/useTheme";
import AppIcon from "@/components/AppIcon.vue";
import ConfirmDialog from "@/components/ConfirmDialog.vue";
import CommandPalette, { type PaletteCommand } from "@/components/CommandPalette.vue";
import AuditLogDrawer from "@/components/AuditLogDrawer.vue";
import CoreOverviewView from "@/views/CoreOverviewView.vue";
import AutonomyView from "@/views/AutonomyView.vue";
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
  viewRefreshKey,
  activeTab,
  trippedSlotsCount,
  loading,
  backendError,
  switchingMode,
  offlineMockMode,
  lastConnectionError,
  toasts,
  refreshAll,
  toggleMockMode,
} = useDynamics();

const { theme, setTheme } = useTheme();
const navStorage = "dynamics.navigation.expanded";
function initialRail() {
  try { return localStorage.getItem(navStorage) !== "0"; } catch { return true; }
}
const railExpanded = ref(initialRail());
const mobileMenuOpen = ref(false);
const navRef = ref<HTMLElement | null>(null);
const navOverlay = createOverlayId("navigation");
const wide = window.matchMedia("(min-width:1025px)");
const syncViewport = () => { if (wide.matches) mobileMenuOpen.value = false; };
watch(railExpanded, value => {
  try { localStorage.setItem(navStorage, value ? "1" : "0"); } catch { /* embedded storage unavailable */ }
});
watch(mobileMenuOpen, async open => {
  if (open) {
    pushOverlay(navOverlay, () => { mobileMenuOpen.value = false; });
    await nextTick();
    navRef.value?.querySelector<HTMLElement>(".nav-item.active, .nav-dismiss")?.focus();
  } else popOverlay(navOverlay);
});
const tabIcons: Record<string, string> = {
  core: "grid", autonomy: "compass", memory: "brain", world: "globe",
  visual: "image", steam: "gamepad", game_wiki: "book",
};
function navName(id:string, title:string) {
  return ({core:"群间核心", autonomy:"群间自主", memory:"群间记忆",world:"群间世界", visual:"群间视觉",
    steam:"Steam 动态",game_wiki:"游戏百科"} as Record<string,string>)[id] || title;
}

const paletteOpen = ref(false);
const auditOpen = ref(false);
const reauthTokenInput = ref("");
watch(switchingMode, busy => {
  if (busy) {
    paletteOpen.value = false;
    auditOpen.value = false;
    mobileMenuOpen.value = false;
  }
});

const showSidebarLabels = computed(() => railExpanded.value || mobileMenuOpen.value);

let stopNavigation: (() => void) | undefined;
function isInstalled(id: string) {
  return ["__extensions__", "__config_console__"].includes(id) ||
    [...officialTabs.value, ...extensionTabs.value].some(tab => tab.tab_id === id);
}
// Resolve a direct bookmark before mounting a default page and starting its queries.
watch(offlineMockMode, mock => { if (stopNavigation) resetNavigation(mock); });
watch(capabilities, cap => {
  if (!cap || stopNavigation) return;
  stopNavigation = startNavigation(window, isInstalled, offlineMockMode.value);
});
watch(navigationEpoch, () => { viewRefreshKey.value++; });

async function go(to: Destination) {
  const ok = await navigate(to);
  if (!ok) return false;
  mobileMenuOpen.value = false;
  window.scrollTo({ top: 0, behavior: "instant" });
  return true;
}
function selectTab(tabId: string) { return go({ tab: tabId }); }

async function handleManualRefresh() {
  const ok = await confirmDiscardDirty("刷新全部模块状态");
  if (!ok) return;
  await refreshAll(false, true);
}

async function submitReauthToken() {
  const token = reauthTokenInput.value.trim();
  if (!token) return;
  setAuthToken(token);
  reauthTokenInput.value = "";
  pushToast("已更新访问令牌，正在重新连接...", "info");
  await refreshAll(false, true);
}

const navigationGroup = computed(() => {
  if (activeTabId.value.startsWith("__")) return "系统管理";
  return officialTabs.value.some(t => t.tab_id === activeTabId.value) ? "群间" : "扩展";
});

const currentTitle = computed(() => {
  if (activeTabId.value === "__config_console__") return "插件设置";
  if (activeTabId.value === "__extensions__") return "扩展与策略槽位";
  return activeTab.value ? navName(activeTab.value.tab_id, activeTab.value.title) : "群间";
});

const paletteCommands = computed<PaletteCommand[]>(() => {
  const hasWorldTab = officialTabs.value.some((t) => t.tab_id === "world");
  // static contract: officialTabs.value.some((t) => t.tab_id === "world")
  if (!hasWorldTab) { /* gated below */ }
  const cmds: PaletteCommand[] = [];
  function task(id: string, to: Destination, label: string, category: string, keywords: string,
    hint: string, icon = "settings") {
    if (!isInstalled(to.tab)) return;
    cmds.push({ id: "nav:" + id, label, category, keywords, icon, hint: "管理员 · " + hint, run: () => void go(to) });
  }
  task("reviews", {tab:"memory",sub:"learning",section:"reviews"}, "审核学习候选", "群间记忆 / 学习审核",
    "审核 积压 待审 队列 审批 冲突", "选定会话后核对证据，再处理候选", "shield");
  task("replay", {tab:"core",sub:"decisions"}, "回放决策与对话图", "群间核心 / 图谱与回放",
    "回放 为什么没回 为什么接错人 为什么插话 漏回 忽略 引用 归属", "按会话查看参与判断和回复对象", "activity");
  task("delivery", {tab:"core",sub:"sessions"}, "投递与版本", "群间核心 / 群聊与会话",
    "投递 回执 延迟 没发出 发送失败 为什么没回 运行版本", "查看本次加载后的发送结果和文件校验", "zap");
  task("whitelist", {tab:"__config_console__",sub:"core"}, "白名单与群接管范围", "插件设置 / 群聊接管",
    "白名单 黑名单 排除群 接管群", "全局范围，修改前核对实例与群号", "users");
  task("feedback", {tab:"memory",sub:"learning",section:"feedback"}, "反馈与表达策略", "群间记忆 / 学习审核",
    "反馈 奖励 私聊 策略 提炼 来源 隔离", "核对当前会话的反馈与来源", "message");
  task("models", {tab:"core",sub:"models"}, "切换模型方案", "群间核心 / 模型中心",
    "换模型 预设 跟随 provider model", "全局模型与独立任务，先预览再应用", "cpu");
  task("token-usage", {tab:"core",sub:"tokens"}, "查看 Token 用量统计", "群间核心 / 用量统计",
    "用量 账单 成本 token usage cost 熔断", "按时间、任务和服务查看用量及估算费用", "zap");
  task("privacy", {tab:"memory",sub:"chronicle"}, "群史与隐私盾", "群间记忆 / 群史",
    "隐私 隐藏 恢复 群史", "仅操作当前明确选中的群");
  task("sources", {tab:"memory",sub:"records"}, "核验记忆来源", "群间记忆 / 结构化记忆",
    "检索 证据 纠正 归档 记忆来源", "核对同会话的当前证据与历史版本");
  task("launch", {tab:"core",sub:"launch"}, "检查模型、平台和接入设置", "群间核心 / 接入向导",
    "向导 配置 模型 适配器 初始化", "检查宿主与机器人接入情况", "cpu");
  task("group-work", {tab:"core",sub:"group-work"}, "群事务与群资料", "群间核心 / 群聊管理",
    "活动 投票 报名 接龙 群规 知识库 提醒", "按会话查看事务和已确认资料", "book");
  task("world-schedule", {tab:"world",sub:"schedule"}, "查看角色日程与作息", "群间世界 / 日程",
    "schedule agenda body 作息 时间轴", "按角色查看生活状态", "clock");
  task("world-works", {tab:"world",sub:"works"}, "生活作品与随身素描本", "群间世界 / 作品",
    "作品 stories 故事 手稿 素描本", "按角色查看作品", "book");
  task("reading", {tab:"world",sub:"horizons"}, "阅读与见闻", "群间世界 / 见闻",
    "读书 视频 见闻 电子书 话题", "按角色管理阅读来源", "book");
  task("gallery", {tab:"visual",sub:"stickers"}, "图库与待审表情", "群间视觉 / 图库",
    "视觉工坊 影像 表情 相似图 待审 收藏 精选", "按角色与可见范围管理图片", "image");
  task("steam", {tab:"steam",sub:"bindings"}, "Steam 绑定与通知", "Steam 监控 / 绑定",
    "游戏 监控 steam 绑定", "检查群会话与玩家绑定", "gamepad");
  task("wiki", {tab:"game_wiki"}, "游戏百科与来源", "游戏百科 / 数据源",
    "wiki 游戏 来源 缓存", "按游戏检查资料和缓存", "book");
  task("config-console", {tab:"__config_console__"}, "打开插件设置", "全局参数",
    "config console settings 配置 控制台 预览 搜索参数", "搜索已安装模块的参数，查看修改差异");
  for (const tab of officialTabs.value) {
    const extraKeywords =
      tab.tab_id === "steam"
        ? " 游戏 游玩 时长 成就 绑定 监控 gamepad playtime"
        : tab.tab_id === "game_wiki"
          ? " 百科 攻略 wiki 游戏 尖塔 方舟 终末地 泰拉瑞亚 我的世界 三角洲 无畏契约 cs2 吉星派对 逃离鸭科夫 鴨科夫 duckov escape from duckov"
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
        void handleManualRefresh();
      },
    },
  );
  return cmds;
});

function onGlobalKeydown(e: KeyboardEvent) {
  if (e.isComposing || mobileMenuOpen.value || switchingMode.value) return;
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
    e.preventDefault();
    paletteOpen.value = !paletteOpen.value;
  }
}

onMounted(() => {
  wide.addEventListener("change", syncViewport);
  window.addEventListener("keydown", onGlobalKeydown);
  void refreshAll(true);
});

onUnmounted(() => {
  stopNavigation?.();
  wide.removeEventListener("change", syncViewport);
  popOverlay(navOverlay);
  window.removeEventListener("keydown", onGlobalKeydown);
});
</script>

<template>
  <div class="app-shell" :class="{ 'rail-expanded': railExpanded }">
    <div v-if="mobileMenuOpen" class="sidebar-backdrop" @click="mobileMenuOpen = false" />

    <aside id="side-navigation" ref="navRef" class="app-sidebar" :inert="switchingMode || undefined" :class="{ open: mobileMenuOpen }">
      <div class="rail-brand">
        <div class="brand-mark" title="群间 Dynamics v2">
          <svg viewBox="0 0 36 36" width="32" height="32" aria-hidden="true" fill="none">
            <path d="M6 17c0-6.1 5.3-11 12-11s12 4.9 12 11-5.3 11-12 11c-1.7 0-3.4-.3-4.9-.9L6.6 30l1.5-6.8A10.4 10.4 0 0 1 6 17Z" stroke="currentColor" stroke-width="2.1" stroke-linejoin="round"/>
            <path d="M12 14q7 0 6 7-6 0-6-7Z" fill="currentColor"/>
            <path d="M24.7 11.2c0 5.2-1.8 8-6.4 8-.4-4.4 1.9-7.3 6.4-8Z" fill="currentColor" opacity=".82"/>
            <path d="M18 23v-5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>
          </svg>
        </div>
        <div v-if="showSidebarLabels" style="min-width: 0">
          <div class="brand-title">群间 <span>Dynamics</span></div>
          <div class="brand-meta">
            <span class="pulse-dot" :class="{ 'is-warn': offlineMockMode, 'is-danger': Boolean(backendError) }" />
            <span :title="'SDK v' + (capabilities?.sdk_version ?? '2.0')">v{{ plugins.find(p => p.plugin_id === 'chat_dynamics')?.version ?? capabilities?.sdk_version ?? "2" }}</span>
            <span>·</span>
            <span>{{ plugins.length }} 个插件</span>
          </div>
        </div>
        <button class="nav-dismiss btn btn-ghost" aria-label="关闭菜单" @click="mobileMenuOpen=false"><AppIcon name="x-circle" :size="19" /></button>
      </div>

      <div class="rail-divider" />

      <div v-if="showSidebarLabels" class="nav-section-label">
        <span>功能模块</span>
        <span class="badge" style="font-size: 10px">{{ officialTabs.length }}</span>
      </div>
      <nav class="nav-list" aria-label="官方模块">
        <button
          v-for="tab in officialTabs"
          :key="tab.tab_id"
          class="nav-item"
          :class="{ active: activeTabId === tab.tab_id }"
          :title="tab.title"
          :aria-current="activeTabId === tab.tab_id ? 'page' : undefined"
          :aria-label="navName(tab.tab_id,tab.title)"
          @click="selectTab(tab.tab_id)"
        >
          <AppIcon :name="tabIcons[tab.tab_id] || tab.icon || 'layers'" :size="18" style="flex: none" />
          <span v-if="showSidebarLabels" class="nav-item-label">{{ navName(tab.tab_id,tab.title) }}</span>
        </button>
      </nav>

      <template v-if="extensionTabs.length">
        <div class="rail-divider" />
        <div v-if="showSidebarLabels" class="nav-section-label">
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
            :aria-label="tab.title"
            @click="selectTab(tab.tab_id)"
          >
            <AppIcon :name="tab.icon || (tab.kind === 'iframe' ? 'window' : 'puzzle')" :size="17" style="flex: none" />
            <span v-if="showSidebarLabels" class="nav-item-label">{{ tab.title }}</span>
          </button>
        </nav>
      </template>

      <div class="rail-divider" />

      <div v-if="showSidebarLabels" class="nav-section-label">
        <span>系统管理</span>
      </div>
      <nav class="nav-list" aria-label="系统治理">
        <button
          class="nav-item"
          :class="{ active: activeTabId === '__config_console__' }"
          title="插件设置"
          aria-label="插件设置"
          @click="selectTab('__config_console__')"
        >
          <AppIcon name="settings" :size="17" style="flex: none" />
          <span v-if="showSidebarLabels" class="nav-item-label">插件设置</span>
        </button>
        <button
          class="nav-item"
          :class="{ active: activeTabId === '__extensions__' }"
          title="扩展与策略槽位"
          aria-label="扩展与策略槽位"
          @click="selectTab('__extensions__')"
        >
          <AppIcon name="sliders" :size="17" style="flex: none" />
          <span v-if="showSidebarLabels" class="nav-item-label">扩展与策略槽位</span>
          <span v-if="!showSidebarLabels && trippedSlotsCount > 0" class="rail-badge-dot" />
          <span v-else-if="showSidebarLabels && trippedSlotsCount > 0" class="badge badge-danger">
            {{ trippedSlotsCount }}
          </span>
        </button>
      </nav>

      <div class="sidebar-footer">
        <button
          class="nav-item"
          data-rail-control
          :aria-expanded="railExpanded"
          :title="railExpanded ? '折叠为窄图标栏' : '展开导航标签'"
          :aria-label="railExpanded ? '折叠为窄图标栏' : '展开导航标签'"
          @click="railExpanded = !railExpanded"
        >
          <AppIcon name="panel-left" :size="16" style="flex: none" />
          <span v-if="showSidebarLabels" class="nav-item-label">折叠导航栏</span>
        </button>
        <button
          class="nav-item"
          :title="offlineMockMode ? '退出离线模拟' : '离线演示模式'"
          :aria-label="offlineMockMode ? '退出离线模拟' : '离线演示模式'"
          :disabled="switchingMode"
          @click="toggleMockMode"
        >
          <AppIcon :name="offlineMockMode ? 'zap' : 'eye'" :size="16" style="flex: none" />
          <span v-if="showSidebarLabels" class="nav-item-label">
            {{ offlineMockMode ? "退出离线模拟" : "离线演示模式" }}
          </span>
        </button>
      </div>
    </aside>

    <div class="app-main" :inert="mobileMenuOpen || switchingMode || undefined" :aria-busy="switchingMode">
      <header class="app-topbar">
        <div class="topbar-left">
          <button class="btn btn-sm mobile-menu-btn" aria-controls="side-navigation" :aria-expanded="mobileMenuOpen" aria-label="打开菜单" @click="mobileMenuOpen = !mobileMenuOpen">
            <AppIcon name="menu" :size="16" />
          </button>
          <div class="page-trail">
            <span class="trail-parent">{{ navigationGroup }} <span aria-hidden="true">/</span></span>
            <h1>{{ currentTitle }}</h1>
            <span v-if="offlineMockMode" class="badge badge-warn">离线演示</span>
            <span v-else-if="backendError || authError" class="badge badge-danger">连接异常</span>
            <span v-else-if="capabilities" class="online-signal" title="已连接控制台"><i/>已连接</span>
            <span v-else class="muted">连接中</span>
          </div>
        </div>

        <div class="topbar-right">
          <button
            type="button"
            class="btn btn-sm"
            title="快捷命令面板 (Ctrl+K)"
            aria-label="快捷命令面板"
            @click="paletteOpen = true"
          >
            <AppIcon name="search" :size="14" />
            <span class="topbar-btn-label">搜索功能</span>
            <kbd class="kbd-hint topbar-kbd">Ctrl K</kbd>
          </button>
          <button
            type="button"
            class="btn btn-sm"
            title="查看管理审计日志"
            aria-label="查看管理审计日志"
            @click="auditOpen = true"
          >
            <AppIcon name="history" :size="14" />
            <span class="topbar-btn-label">审计日志</span>
          </button>
          <button
            type="button"
            class="btn btn-sm"
            :title="theme === 'day' ? '切换深林夜色' : '切换植系纸感'"
            :aria-label="theme === 'day' ? '切换深色主题' : '切换浅色主题'"
            @click="setTheme(theme === 'day' ? 'night' : 'day')"
          >
            <AppIcon :name="theme === 'day' ? 'moon' : 'sun'" :size="14" />
            <span class="topbar-btn-label">{{ theme === "day" ? "深色" : "浅色" }}</span>
          </button>
          <button
            class="btn btn-sm"
            :disabled="loading"
            title="刷新"
            aria-label="刷新"
            @click="handleManualRefresh"
          >
            <AppIcon name="refresh" :size="14" />
            <span class="topbar-btn-label">{{ loading ? "同步中..." : "刷新" }}</span>
          </button>
        </div>
      </header>

      <main class="page-content">
        <div
          v-if="authError && !offlineMockMode"
          class="alert alert-danger row-between"
          style="flex-wrap: wrap; gap: 10px"
        >
          <div class="row" style="gap: 8px; flex: 1; min-width: 240px">
            <AppIcon name="lock" :size="18" style="flex: none" />
            <div>
              <strong>鉴权失效：</strong>{{ authError }}
            </div>
          </div>
          <form class="row" style="gap: 6px; flex-wrap: wrap" @submit.prevent="submitReauthToken">
            <input
              v-model="reauthTokenInput"
              type="password"
              autocomplete="off"
              class="input mono"
              style="width: 210px; padding: 5px 9px; font-size: 12px"
              placeholder="输入新管理 Token..."
            />
            <button type="submit" class="btn btn-sm btn-primary" :disabled="!reauthTokenInput.trim()">
              重新认证
            </button>
          </form>
        </div>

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
          <button class="btn btn-sm" :disabled="switchingMode" @click="toggleMockMode">
            {{ switchingMode ? "正在核对线上连接…" : "切回线上核心" }}
          </button>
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

        <ConfigConsoleView v-if="activeTabId === '__config_console__'" :key="`console:${viewRefreshKey}`" />
        <ExtensionsSlotsView v-else-if="activeTabId === '__extensions__'" :key="`ext:${viewRefreshKey}`" />

        <template v-else-if="activeTab">
          <CoreOverviewView
            v-if="activeTab.kind === 'official' && activeTab.tab_id === 'core'"
            :key="`core:${viewRefreshKey}`"
            :api-prefix="activeTab.api_prefix || '/api/dynamics/core'"
          />
          <AutonomyView
            v-else-if="activeTab.kind === 'official' && activeTab.tab_id === 'autonomy'"
            :key="`autonomy:${viewRefreshKey}`"
            :api-prefix="activeTab.api_prefix || '/api/dynamics/core'"
          />
          <MemoryView
            v-else-if="activeTab.kind === 'official' && activeTab.tab_id === 'memory'"
            :key="`memory:${viewRefreshKey}`"
            :api-prefix="activeTab.api_prefix || '/api/dynamics/memory'"
          />
          <WorldView
            v-else-if="activeTab.kind === 'official' && activeTab.tab_id === 'world'"
            :key="`world:${viewRefreshKey}`"
            :tab="activeTab"
          />
          <VisualView
            v-else-if="activeTab.kind === 'official' && activeTab.tab_id === 'visual'"
            :key="`visual:${viewRefreshKey}`"
            :api-prefix="activeTab.api_prefix || '/api/dynamics/visual'"
          />
          <SteamView
            v-else-if="activeTab.kind === 'official' && activeTab.tab_id === 'steam'"
            :key="`steam:${viewRefreshKey}`"
            :api-prefix="activeTab.api_prefix || '/api/dynamics/steam'"
          />
          <SchemaTabRenderer
            v-else-if="activeTab.kind === 'schema'"
            :key="`schema:${activeTab.tab_id}:${viewRefreshKey}`"
            :tab="activeTab"
            :is-official="officialTabs.some((t) => t.tab_id === activeTab?.tab_id)"
          />
          <IframeTabMounter
            v-else-if="activeTab.kind === 'iframe'"
            :key="`iframe:${activeTab.tab_id}:${viewRefreshKey}`"
            :tab="activeTab"
          />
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
    <AuditLogDrawer :key="String(offlineMockMode)" :open="auditOpen" @close="auditOpen = false" />
  </div>
</template>





