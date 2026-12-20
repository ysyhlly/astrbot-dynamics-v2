<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { apiPost } from "@/api/client";
import { confirmAction } from "@/composables/useConfirm";
import { pushToast } from "@/composables/useDynamics";
import { displayStage, prettyMoment } from "./format";
import { lifePatch, lifeStatus, type LifeSettings, type LifeState } from "./life";

const props = defineProps<{
  settings: LifeSettings; state: LifeState; mode: string; growthOnly: boolean;
  prefix: string; now: number; busy: boolean; reload: () => Promise<void>;
}>();
const editing = ref(false);
const working = ref(false);
const expand = ref(false);
const draft = ref({ ...props.settings });
const status = computed(() => lifeStatus(props.state, props.settings, props.mode));
const latest = computed(() => props.state.recent?.[0]);
function reset() {
  draft.value = { ...props.settings };
  expand.value = false;
  editing.value = false;
}
watch(() => props.settings, reset);
async function save() {
  if (working.value || props.busy) return;
  working.value = true;
  try {
    const patch = lifePatch(props.settings, draft.value, props.growthOnly && expand.value);
    if (!Object.keys(patch).length) { reset(); return; }
    const initial = props.settings;
    const notes = [];
    if (patch.autonomy_growth_life_writes_only)
      notes.push("将写入范围从仅成长扩展到成长与生活。其他自主写入仍受限。");
    if (patch.autonomy_life_enabled || patch.autonomy_growth_life_writes_only)
      notes.push("正式模式下角色可改变自己的日程、手稿、园艺、料理和世界内的邀约。");
    if (draft.value.enabled && draft.value.share && (patch.autonomy_life_sharing_enabled || notes.length))
      notes.push("公开经历可以进入相关回复，也可能在接管群中主动聊起。");
    if (notes.length && !await confirmAction({title:"保存自主生活设置", target:"所有接管角色",
      message:notes.join(""), confirmLabel:"确认保存"})) return;
    if (initial !== props.settings || props.busy) return;
    const response = await apiPost<{config?:Record<string,unknown>}>(props.prefix+"/config", {config:patch});
    if (!response?.config || Object.entries(patch).some(([k,v]) => response.config?.[k] !== v))
      throw new Error("设置未能完整生效，请刷新后核对。");
    reset();
    await props.reload();
    pushToast("已保存自主生活设置", "success");
  } catch (e) {
    pushToast(e instanceof Error ? e.message : String(e), "error");
  } finally { working.value = false; }
}
</script>

<template>
  <article class="card life" aria-label="自主生活">
    <header class="row-between">
      <div class="row"><h2 class="card-title">自主生活</h2>
        <span class="badge" :class="{'badge-accent': !state.blocked && state.available?.length}">{{status}}</span>
        <small class="ds-meta" v-if="state.used!=null">近 24 小时已用 {{state.used}} / {{settings.limit}} 次</small>
      </div>
      <button type="button" class="btn btn-sm" :disabled="working || busy" :aria-expanded="editing"
              @click="editing ? reset() : editing=true">{{editing?'取消':'生活设置'}}</button>
    </header>
    <div v-if="state.used!=null" class="life-body">
      <div>
        <div class="row life-weather">
          <strong>{{state.home ? '在家' : '在外'}}</strong><span v-if="state.weather">{{state.weather}}</span>
          <span>饱腹 {{state.satiety}}</span><span>水分 {{state.hydration}}</span>
        </div>
        <p v-if="state.available?.length">可以考虑 {{state.available.map(op => displayStage(op)).join('、')}}</p>
        <p v-else-if="state.next_at">最早可在 {{prettyMoment(state.next_at,now)}} 再次行动。</p>
        <p v-else>角色会根据作息、体力和世界变化再做决定。</p>
        <small class="ds-meta">{{state.sharing ? '允许聊起公开经历' : '生活分享已关闭'}} · {{state.ecology?'园艺与料理已启用':'园艺与料理已停用'}}</small>
      </div>
      <div>
        <strong>最近做过的事</strong>
        <ul v-if="latest">
          <li v-for="event in state.recent.slice(0,3)" :key="event.event_id">
            <time>{{prettyMoment(event.created_at,now)}}</time><span>{{event.summary}}
              <small v-if="event.cause_event_id && state.recent.some(other => other.event_id === event.cause_event_id)" class="ds-meta">
                · 前一步为{{ displayStage(state.recent.find(other => other.event_id === event.cause_event_id)?.operation) }}
              </small>
            </span>
          </li>
        </ul>
        <p v-else>近两天还没有已完成的生活行动。</p>
      </div>
    </div>
    <p v-else-if="state.blocked==='disabled'">让角色自己照料花草、准备餐点、推进手稿或调整日程。生活行动单独计数。</p>
    <p v-else-if="state.blocked==='growth_only'">在生活设置里允许成长与生活写入后，角色才能实际行动。</p>
    <p v-else-if="['actions_off','writes_off'].includes(state.blocked || '')">可在全局参数控制台检查自主行动、内部写入和每日行动次数。</p>
    <form v-if="editing" @submit.prevent="save">
      <fieldset :disabled="busy || working">
        <legend>所有接管角色共用设置，每个角色独立计数</legend>
        <label><input type="checkbox" v-model="draft.enabled"/>启用自主生活</label>
        <label><input type="checkbox" v-model="draft.share" :disabled="!draft.enabled"/>允许在相关回复和主动话题中聊起公开经历</label>
        <label v-if="growthOnly && draft.enabled">
          <input type="checkbox" v-model="expand"/>允许成长与生活写入，继续禁止自主随手拍和自由改写日程
        </label>
        <div class="row controls">
          <label>24 小时上限<input class="input" type="number" v-model.number="draft.limit" min="0" max="20" required/>次</label>
          <label>最短间隔<input class="input" type="number" v-model.number="draft.gap" min="15" max="1440" required/>分钟</label>
          <button class="btn btn-primary btn-sm" type="submit">{{working?'保存中…':'保存设置'}}</button>
        </div>
        <small class="ds-meta">不会更改主动发言额度。影子模式仅预演，实际写入仍受内部写入开关约束。</small>
      </fieldset>
    </form>
  </article>
</template>

<style scoped>
.life { display:grid; gap:13px; min-width:0; font-size:14px; line-height:1.6; }
.life .row,.life header { gap:10px; flex-wrap:wrap; }
.life p { margin:4px 0; color:var(--ds-text-secondary); }
.life-body { display:grid; grid-template-columns: minmax(0,1fr) minmax(0,1.2fr); gap:22px; }
.life-weather { font-variant-numeric:tabular-nums; }
.life-weather strong { color:var(--ds-accent); }
ul { padding:0; margin:4px 0 0; }
li { display:flex; align-items:baseline; gap:12px; }
time { flex:none; font-size:12px; color:var(--ds-text-secondary); font-variant-numeric:tabular-nums; }
form { border-top:1px solid var(--ds-border); padding-top:14px; }
fieldset { margin:0; border:0; padding:0; display:grid; gap:10px; min-width:0; }
legend { margin-bottom:10px; font-weight:600; }
label { display:flex; align-items:center; gap:7px; }
input[type=checkbox] { flex:none; accent-color:var(--ds-accent); }
.controls .input { width:90px; min-width:0; padding:6px 10px; }
@media(max-width:760px) { .life-body { grid-template-columns:minmax(0,1fr); gap:12px; } }
</style>
