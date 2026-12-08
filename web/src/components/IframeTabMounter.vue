<script setup lang="ts">
import { computed, ref, watch } from "vue";
import {
  getPluginPageBridge,
  isSameOriginUrl,
  navigateToPluginPage,
  parsePluginPageDescriptor,
  resolveApiUrl,
  resolveStaticUrl,
  toPlainCloneable,
} from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { useTheme } from "@/composables/useTheme";
import AppIcon from "@/components/AppIcon.vue";
import type { TabSpec } from "@/types/sdk";

const props = defineProps<{
  tab?: TabSpec;
  iframeUrl?: string;
  title?: string;
  height?: string;
  /**
   * Only set to true for trusted official plugin static mounts.
   * 3rd-party `kind: "iframe"` tabs strictly omit `allow-same-origin` and never receive host tokens.
   */
  trustedSameOrigin?: boolean;
  initPayload?: Record<string, unknown> | null;
}>();

const { theme, exportCssVars } = useTheme();
const iframeRef = ref<HTMLIFrameElement | null>(null);
const loaded = ref(false);

const sandboxPolicy = computed(() =>
  props.trustedSameOrigin
    ? "allow-scripts allow-same-origin allow-forms"
    : "allow-scripts allow-forms",
);

const hostPluginPageTarget = computed(() => {
  const bridge = getPluginPageBridge();
  if (!bridge || typeof bridge.navigateToPlugin !== "function") return null;
  const raw = (props.iframeUrl || props.tab?.iframe_url || "").trim();
  if (!raw) return null;
  try {
    return parsePluginPageDescriptor(raw);
  } catch {
    return null;
  }
});

async function openInHost() {
  const target = hostPluginPageTarget.value;
  if (!target) return;
  try {
    const ok = await navigateToPluginPage(target.plugin, target.page);
    if (!ok) {
      pushToast("当前宿主不支持插件页跳转。", "error");
    }
  } catch (err) {
    pushToast(`跳转插件页失败：${err instanceof Error ? err.message : String(err)}`, "error");
  }
}

const urlResolution = computed<{ url: string; error: string }>(() => {
  const raw = (props.iframeUrl || props.tab?.iframe_url || "").trim();
  if (!raw) return { url: "", error: "" };
  try {
    const resolved = resolveStaticUrl(raw);
    if (!isSameOriginUrl(resolved)) {
      return { url: "", error: `已拦截跨域内嵌页地址：${raw}` };
    }
    return { url: resolved, error: "" };
  } catch (err) {
    return { url: "", error: err instanceof Error ? err.message : String(err) };
  }
});

const safeUrl = computed(() => urlResolution.value.url);
const urlError = computed(() => urlResolution.value.error);

watch(safeUrl, () => {
  loaded.value = false;
});

function postInitMessage() {
  const win = iframeRef.value?.contentWindow;
  if (!win || !safeUrl.value) return;

  const resolvedOrigin = new URL(safeUrl.value, window.location.href).origin;
  if (resolvedOrigin !== window.location.origin) return;

  const targetOrigin = props.trustedSameOrigin ? resolvedOrigin : "*";

  win.postMessage(
    toPlainCloneable({
      type: "dynamics:init",
      theme: theme.value === "night" ? "dark" : "light",
      cssVars: exportCssVars(),
      apiBase: resolveApiUrl("/api/dynamics"),
    }),
    targetOrigin,
  );
  if (props.trustedSameOrigin && props.initPayload) {
    win.postMessage(toPlainCloneable(props.initPayload), resolvedOrigin);
  }
}

function onLoad() {
  loaded.value = true;
  postInitMessage();
}

watch([theme, () => props.initPayload], () => {
  if (loaded.value) {
    postInitMessage();
  }
});
</script>

<template>
  <div class="stack">
    <div v-if="tab" class="row-between">
      <div class="row">
        <h2 class="section-heading">{{ title || tab.title }}</h2>
        <span class="badge badge-info"><AppIcon name="window" :size="12" /> 沙箱内嵌页</span>
        <span class="badge mono">{{ tab.plugin_id }}</span>
      </div>
      <a
        v-if="trustedSameOrigin && safeUrl && !hostPluginPageTarget"
        :href="safeUrl"
        target="_blank"
        rel="noopener noreferrer"
        class="btn btn-sm"
      >
        <AppIcon name="external" :size="13" />
        <span>独立窗口打开</span>
      </a>
    </div>

    <div v-if="hostPluginPageTarget" class="card row-between">
      <div class="row">
        <span class="kpi-icon kpi-icon-info"><AppIcon name="window" :size="18" /></span>
        <div>
          <h3 class="card-title">{{ title || tab?.title || hostPluginPageTarget.page }}</h3>
          <p class="card-desc">
            该页面由 AstrBot 独立插件页安全托管（<span class="mono">{{ hostPluginPageTarget.plugin }} / {{ hostPluginPageTarget.page }}</span>）。
          </p>
        </div>
      </div>
      <button class="btn btn-primary" @click="openInHost">
        <AppIcon name="external" :size="14" />
        <span>打开插件页</span>
      </button>
    </div>

    <div v-else-if="urlError" class="alert alert-danger">{{ urlError }}</div>

    <div v-else-if="safeUrl" class="iframe-frame card" style="padding: 0; overflow: hidden">
      <div v-if="!loaded" class="iframe-loading muted">
        <div class="skeleton" style="width: 240px; height: 18px" />
        <span style="margin-top: 8px">正在加载沙箱页面...</span>
      </div>
      <iframe
        ref="iframeRef"
        :src="safeUrl"
        :title="title || tab?.title || '插件内嵌视图'"
        :sandbox="sandboxPolicy"
        class="sandbox-iframe"
        :style="{ height: height || 'calc(100dvh - 180px)' }"
        @load="onLoad"
      />
    </div>
    <div v-else class="empty-state">
      <AppIcon name="window" :size="24" />
      <span>该标签页尚未配置有效的内嵌页面地址。</span>
    </div>
  </div>
</template>

<style scoped>
.iframe-frame {
  position: relative;
  min-height: 420px;
}

.iframe-loading {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  background: var(--ds-surface-subtle);
  font-size: 13px;
  pointer-events: none;
}

.sandbox-iframe {
  width: 100%;
  border: 0;
  display: block;
  background: var(--ds-surface);
}
</style>
