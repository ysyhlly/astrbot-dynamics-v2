<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { apiGet, unwrapWorld } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import AppIcon from "@/components/AppIcon.vue";

interface CommandSpec {
  command: string;
  plugin_id: string;
  permission?: string;
  usage?: string;
  description?: string;
}

interface LlmToolSpec {
  name: string;
  plugin_id: string;
  description?: string;
}

interface CommandsPayload {
  commands?: CommandSpec[];
  llm_tools?: LlmToolSpec[];
  total_commands?: number;
  total_llm_tools?: number;
}

const loading = ref(false);
const query = ref("");
const pluginFilter = ref("");
const data = ref<CommandsPayload>({});

const commands = computed(() => data.value.commands ?? []);
const llmTools = computed(() => data.value.llm_tools ?? []);

const pluginIds = computed(() => {
  const s = new Set<string>();
  for (const c of commands.value) if (c.plugin_id) s.add(c.plugin_id);
  for (const t of llmTools.value) if (t.plugin_id) s.add(t.plugin_id);
  return Array.from(s);
});

const filteredCommands = computed(() => {
  const q = query.value.trim().toLowerCase();
  return commands.value.filter((c) => {
    if (pluginFilter.value && c.plugin_id !== pluginFilter.value) return false;
    if (!q) return true;
    return `${c.command} ${c.usage || ""} ${c.description || ""} ${c.plugin_id}`.toLowerCase().includes(q);
  });
});

const filteredTools = computed(() => {
  const q = query.value.trim().toLowerCase();
  return llmTools.value.filter((t) => {
    if (pluginFilter.value && t.plugin_id !== pluginFilter.value) return false;
    if (!q) return true;
    return `${t.name} ${t.description || ""} ${t.plugin_id}`.toLowerCase().includes(q);
  });
});

function formatAliases(aliases: unknown): string {
  if (Array.isArray(aliases)) {
    const items = aliases.map((x) => String(x ?? "").trim()).filter(Boolean);
    return items.length ? `（别名：${items.join(" / ")}）` : "";
  }
  if (typeof aliases === "string" && aliases.trim()) {
    return `（别名：${aliases.trim()}）`;
  }
  return "";
}

async function load() {
  loading.value = true;
  try {
    interface MemCommandsResp {
      items?: Array<{ kind?: string; name?: string; aliases?: string[] | string; description?: string }>;
    }
    interface VisualCommandsResp {
      commands?: Array<{ command?: string; name?: string; permission?: string; usage?: string; description?: string }>;
      llm_tools?: Array<{ name?: string; description?: string }>;
    }
    const [coreRes, memRes, worldRes, visualRes, steamRes] = await Promise.all([
      apiGet<CommandsPayload>("/api/dynamics/core/commands").catch(() => ({} as CommandsPayload)),
      apiGet<MemCommandsResp>("/api/dynamics/memory/commands").catch(() => ({} as MemCommandsResp)),
      apiGet("/api/dynamics/world/commands").catch(() => ({})),
      apiGet<VisualCommandsResp>("/api/dynamics/visual/commands").catch(() => ({} as VisualCommandsResp)),
      apiGet<VisualCommandsResp>("/api/dynamics/steam/commands").catch(() => ({} as VisualCommandsResp)),
    ]);

    const cmdMap = new Map<string, CommandSpec>();
    const toolMap = new Map<string, LlmToolSpec>();

    const addCmd = (c: CommandSpec) => {
      const cmd = String(c.command ?? "").trim();
      if (!cmd) return;
      const pid = String(c.plugin_id || "chat_dynamics");
      const key = `${pid}:${cmd}`.toLowerCase();
      if (!cmdMap.has(key)) cmdMap.set(key, { ...c, command: cmd, plugin_id: pid });
    };
    const addTool = (t: LlmToolSpec) => {
      const name = String(t.name ?? "").trim();
      if (!name) return;
      const pid = String(t.plugin_id || "chat_dynamics");
      const key = `${pid}:${name}`.toLowerCase();
      if (!toolMap.has(key)) toolMap.set(key, { ...t, name, plugin_id: pid });
    };

    try {
      for (const c of coreRes?.commands ?? []) addCmd(c);
      for (const t of coreRes?.llm_tools ?? []) addTool(t);
    } catch {
      // keep other plugins intact
    }

    try {
      for (const it of memRes?.items ?? []) {
        if (!it?.name) continue;
        if (it.kind === "llm_tool") {
          addTool({ name: it.name, plugin_id: "dynamics_memory", description: it.description });
        } else {
          const aliases = formatAliases(it.aliases);
          const cmd = it.name.startsWith("/") ? it.name : `/${it.name}`;
          addCmd({
            command: cmd,
            plugin_id: "dynamics_memory",
            permission: "member",
            usage: cmd,
            description: `${it.description || ""}${aliases}`.trim(),
          });
        }
      }
    } catch {
      // keep other plugins intact
    }

    try {
      const wData = unwrapWorld<{
        commands?: Array<{ name?: string; aliases?: string[] | string; usage?: string; scope?: string; desc?: string }>;
        tools?: Array<{ name?: string; scope?: string; desc?: string }>;
      }>(worldRes);
      for (const c of wData?.commands ?? []) {
        if (!c?.name) continue;
        const aliases = formatAliases(c.aliases);
        const cmd = c.name.startsWith("/") ? c.name : `/${c.name}`;
        addCmd({
          command: cmd,
          plugin_id: "dynamics_world",
          permission: c.scope === "admin" ? "admin" : "member",
          usage: c.usage || cmd,
          description: `${c.desc || ""}${aliases}`.trim(),
        });
      }
      for (const t of wData?.tools ?? []) {
        if (!t?.name) continue;
        addTool({ name: t.name, plugin_id: "dynamics_world", description: t.desc });
      }
    } catch {
      // keep other plugins intact
    }

    try {
      for (const c of visualRes?.commands ?? []) {
        const raw = c?.command || c?.name;
        if (!raw) continue;
        const cmd = raw.startsWith("/") ? raw : `/${raw}`;
        addCmd({
          command: cmd,
          plugin_id: "visual_media",
          permission: c.permission || "member",
          usage: c.usage || cmd,
          description: c.description,
        });
      }
      for (const t of visualRes?.llm_tools ?? []) {
        if (!t?.name) continue;
        addTool({ name: t.name, plugin_id: "visual_media", description: t.description });
      }
    } catch {
      // keep other plugins intact
    }

    try {
      for (const c of steamRes?.commands ?? []) {
        const raw = c?.command || c?.name;
        if (!raw) continue;
        const cmd = raw.startsWith("/") ? raw : `/${raw}`;
        addCmd({
          command: cmd,
          plugin_id: "steam_monitor",
          permission: c.permission || "member",
          usage: c.usage || cmd,
          description: c.description,
        });
      }
      for (const t of steamRes?.llm_tools ?? []) {
        if (!t?.name) continue;
        addTool({ name: t.name, plugin_id: "steam_monitor", description: t.description });
      }
    } catch {
      // keep other plugins intact
    }

    const mergedCommands = Array.from(cmdMap.values());
    const mergedTools = Array.from(toolMap.values());
    data.value = {
      commands: mergedCommands,
      llm_tools: mergedTools,
      total_commands: mergedCommands.length,
      total_llm_tools: mergedTools.length,
    };
  } catch {
    data.value = {};
  } finally {
    loading.value = false;
  }
}

async function copyUsage(text: string) {
  try {
    await navigator.clipboard?.writeText(text);
    pushToast(`已复制指令：${text}`, "success");
  } catch {
    pushToast("复制失败", "error");
  }
}

onMounted(load);
</script>

<template>
  <section class="card stack">
    <div class="row-between" style="flex-wrap: wrap; gap: 10px">
      <div>
        <div class="eyebrow">CHAT COMMANDS &amp; LLM TOOLS DIRECTORY</div>
        <h3 class="card-title" style="margin-top: 2px">
          QQ 聊天指令与大模型工具一览（{{ commands.length }} 指令 · {{ llmTools.length }} 工具）
        </h3>
        <p class="card-desc">实时汇总所有已加载 Dynamics 模块的群聊指令、权限分级与可供大模型自动调用的 Function Tools。</p>
      </div>
      <div class="row" style="flex-wrap: wrap">
        <input
          v-model="query"
          type="text"
          class="input"
          style="width: 200px; padding: 5px 10px"
          placeholder="搜索指令或工具..."
        />
        <select v-model="pluginFilter" class="select" style="width: 170px; padding: 5px 10px">
          <option value="">全部模块</option>
          <option v-for="pid in pluginIds" :key="pid" :value="pid">{{ pid }}</option>
        </select>
        <button type="button" class="btn btn-sm" :disabled="loading" @click="load">
          <AppIcon name="refresh" :size="13" />
        </button>
      </div>
    </div>

    <div class="grid-2" style="align-items: start">
      <!-- Chat Commands -->
      <div class="stack" style="gap: 8px">
        <div class="row-between">
          <span class="field-label">群聊 / 私聊指令（{{ filteredCommands.length }}）</span>
        </div>
        <div v-if="filteredCommands.length" class="stack" style="gap: 7px; max-height: 360px; overflow-y: auto">
          <article v-for="(c, idx) in filteredCommands" :key="`${c.plugin_id}:${c.command}:${idx}`" class="card-subtle stack" style="gap: 5px; padding: 9px 11px">
            <div class="row-between" style="gap: 6px; flex-wrap: wrap">
              <div class="row" style="gap: 6px">
                <strong class="mono" style="color: var(--ds-accent)">{{ c.command }}</strong>
                <span class="badge" :class="c.permission === 'admin' ? 'badge-warn' : 'badge-accent'" style="font-size: 10.5px">
                  {{ c.permission === "admin" ? "管理员" : "全体成员" }}
                </span>
                <span class="badge mono muted" style="font-size: 10.5px">{{ c.plugin_id }}</span>
              </div>
              <button
                type="button"
                class="btn btn-sm btn-ghost"
                style="padding: 2px 6px"
                title="复制指令用法"
                @click="copyUsage(c.usage || c.command)"
              >
                <AppIcon name="copy" :size="12" />
              </button>
            </div>
            <div v-if="c.usage" class="mono muted" style="font-size: 11.5px">{{ c.usage }}</div>
            <div v-if="c.description" class="muted" style="font-size: 12px">{{ c.description }}</div>
          </article>
        </div>
        <div v-else class="empty-state">暂无匹配的聊天指令。</div>
      </div>

      <!-- LLM Tools -->
      <div class="stack" style="gap: 8px">
        <div class="row-between">
          <span class="field-label">大模型可调用工具 LLM Tools（{{ filteredTools.length }}）</span>
        </div>
        <div v-if="filteredTools.length" class="stack" style="gap: 7px; max-height: 360px; overflow-y: auto">
          <article v-for="(t, idx) in filteredTools" :key="`${t.plugin_id}:${t.name}:${idx}`" class="card-subtle stack" style="gap: 4px; padding: 9px 11px">
            <div class="row-between" style="gap: 6px; flex-wrap: wrap">
              <strong class="mono" style="font-size: 12.5px">{{ t.name }}</strong>
              <span class="badge badge-info mono" style="font-size: 10.5px">{{ t.plugin_id }}</span>
            </div>
            <div v-if="t.description" class="muted" style="font-size: 12px; line-height: 1.5">{{ t.description }}</div>
          </article>
        </div>
        <div v-else class="empty-state">暂无匹配的 LLM 工具。</div>
      </div>
    </div>
  </section>
</template>
