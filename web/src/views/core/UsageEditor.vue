<script setup lang="ts">
import { computed, nextTick, ref } from "vue";
import { serialize, type Draft } from "./usagePolicy";

const draft = defineModel<Draft>({ required: true });
const props = defineProps<{ scope: string; busy: boolean; dirty: boolean; stale: boolean }>();
defineEmits<{ save: []; discard: [] }>();
const form = ref<HTMLFormElement>();
const validation = computed(() => {
  try { serialize(draft.value); return ""; }
  catch (error) { return (error as Error).message; }
});
const defaults = { global: "全局合计", per_umo: "每个会话的默认值" };
const fields = { tokens: "Token / 日", cost: "元 / 日" };
const prices = { input: "输入", cached: "缓存（选填）", output: "输出" };
async function add(kind: "room" | "model") {
  const d = draft.value;
  if (kind === "room") {
    const umo = d.overrides.some(row => row.umo === props.scope) ? "" : props.scope;
    d.overrides.push({ umo, ...d.per_umo });
  } else {
    d.prices.push({ provider_id: "", model: "", input: NaN, output: NaN, cached: "" });
  }
  await nextTick();
  const inputs = form.value?.querySelectorAll<HTMLInputElement>("." + kind);
  inputs?.item(inputs.length - 1)?.focus();
}
</script>

<template>
  <details>
    <summary>编辑后台日预算与模型价目表 {{ dirty ? "（有未保存修改）" : "" }}</summary>
    <form ref="form" @submit.prevent="$emit('save')">
      <fieldset :disabled="busy" class="stack">
        <p>0 表示不限。例：全局 100,000 Token，每群 20,000 Token。任一范围的 Token 或金额用完，就暂停相关可延后任务。</p>
        <div v-for="(title, key) in defaults" :key="key" class="line">
          <strong>{{ title }}</strong>
          <label v-for="(label, field) in fields" :key="field">{{ label }}
            <input v-model.number="draft[key][field]" class="input" required type="number" min="0" :step="field === 'tokens' ? 1 : 'any'" />
          </label>
        </div>
        <div class="line">
          <strong>接近限额时</strong>
          <label>限频阈值（0.8 即 80%）<input v-model.number="draft.near_ratio" class="input" type="number" required step="any" min="0" max="1" /></label>
          <label>间隔秒数<input v-model.number="draft.cooldown_seconds" class="input" type="number" required min="1" max="86400" /></label>
        </div>
        <p>单群设置替换该会话的两项默认值，全局限额仍有效。移除后恢复默认值。</p>
        <fieldset v-for="(row, i) in draft.overrides" :key="i" class="line">
          <legend>单独设置 {{ i + 1 }}</legend>
          <label>群 / 会话 UMO<input v-model="row.umo" class="input room" required list="usage-rooms" placeholder="qq:group:123" /></label>
          <label v-for="(label, field) in fields" :key="field">{{ label }}
            <input v-model.number="row[field]" class="input" required type="number" min="0" :step="field === 'tokens' ? 1 : 'any'" />
          </label>
          <button type="button" class="btn" :aria-label="'移除单群设置 ' + (row.umo || i+1)" @click="draft.overrides.splice(i, 1)">移除</button>
        </fieldset>
        <button type="button" class="btn" @click="add('room')">添加单群设置</button>
        <strong>模型价目表（元 / 百万 Token）</strong>
        <p>按提供方 ID 和模型名精确匹配，仅影响新调用。例：输入 2、缓存 0.5、输出 8。缓存价留空且明确命中缓存时，费用未知。填 0 则按零元计。</p>
        <fieldset v-for="(row, i) in draft.prices" :key="i" class="line">
          <legend>模型 {{ i + 1 }}</legend>
          <label>提供方 ID<input v-model="row.provider_id" class="input model" required placeholder="cloud" /></label>
          <label>模型名<input v-model="row.model" class="input" required placeholder="model-a" /></label>
          <label v-for="(label, field) in prices" :key="field">{{ label }}
            <input v-model.number="row[field]" class="input" type="number" min="0" step="any" :required="field !== 'cached'" />
          </label>
          <button type="button" class="btn" :aria-label="'移除模型 ' + (row.model || i+1)" @click="draft.prices.splice(i, 1)">移除</button>
        </fieldset>
        <button type="button" class="btn" @click="add('model')">添加模型</button>
        <p v-if="validation || stale" role="alert">{{ stale ? "服务器设置已更新，请记下修改，放弃草稿后重新编辑。" : validation }}</p>
        <div class="line">
          <button class="btn btn-primary" type="submit" :disabled="!dirty || !!validation || stale">保存预算与价目表</button>
          <button class="btn" type="button" :disabled="!dirty" @click="$emit('discard')">放弃草稿</button>
        </div>
      </fieldset>
    </form>
  </details>
</template>

<style scoped>
fieldset { min-width: 0; padding: 0; margin: 0; border: 0; }
.line { display: flex; align-items: end; gap: 10px; flex-wrap: wrap; }
.line > :is(label,strong) { display: grid; gap: 5px; flex: 1 1 135px; min-width: 0; }
.line strong { align-self: center; }
input { width: 100%; min-width: 0; }
legend { padding: 8px 0; font-weight: 600; }
.stack > button { align-self: flex-start; }
[role="alert"] { color: var(--ds-danger); }
</style>
