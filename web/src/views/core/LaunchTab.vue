<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { confirmAction } from "@/composables/useConfirm";
import { pushToast } from "@/composables/useDynamics";
import { confirmDiscardDirty, registerDirtyGuard, unregisterDirtyGuard } from "@/composables/useSafety";
import AppIcon from "@/components/AppIcon.vue";
import LocalProfiles from "./LocalProfiles.vue";
import { initial, pretty, type Inputs, type Launch, type Mode, type Plan, type Pool } from "./launch";

const props = defineProps<{apiPrefix:string}>();
const emit = defineEmits<{saved:[]}>();
const info = ref<Launch>();
const form = ref<Inputs>();
const busy = ref(false);
const preview = ref<Plan>();
const error = ref("");
const first = ref("");
let disposed = false;
const prefix = computed(() => props.apiPrefix + "/launch");
const current = computed(() => info.value?.profiles.find(p => p.id === form.value?.mode));
const chats = computed(() => info.value?.pools.chat.filter(p => form.value?.mode !== "local" || p.local) || []);
const dirty = computed(() => !!form.value && !!first.value && first.value !== JSON.stringify(form.value));
const labels: Record<Pool,string> = {chat:"聊天",decision:"抉择",rerank:"重排",embedding:"向量",stt:"转写"};
const mediaLabels: Record<string,string> = {image:"图片",record:"语音",video:"视频",file:"文件",nodes:"合并转发",share:"分享卡片"};
const access: Record<string,string> = {read:"读取",write:"写入"};
const costs: Record<string,string> = {low:"低", medium:"中", high:"高", free:"免费"};
const icons: Record<Mode,string> = {light:"message",standard:"users",enhanced:"brain",local:"cpu"};
registerDirtyGuard("launch", () => dirty.value, () => {
  const before: Inputs = JSON.parse(first.value);
  const fields: Record<keyof Inputs, string> = {
    mode: "接入方式", group: "接入群", chat: "聊天模型", decision: "抉择模型", rerank: "重排模型", shadow: "影子模式",
  };
  return "接入向导 · " + (Object.keys(fields) as (keyof Inputs)[])
    .filter(key => before[key] !== form.value?.[key]).map(key => fields[key]).join("、");
});
onBeforeUnmount(() => {disposed = true; unregisterDirtyGuard("launch");});

function reset(data: Launch) {
  info.value = data;
  form.value = initial(data);
  first.value = JSON.stringify(form.value);
  preview.value = undefined;
  error.value = "";
}
function choose(mode: Mode) {
  if (!info.value || !form.value || mode === form.value.mode) return;
  const {group,shadow} = form.value;
  const draft = initial(info.value, mode);
  if (info.value.pools.chat.some(p => p.id === form.value!.chat && (mode !== "local" || p.local))) draft.chat = form.value.chat;
  form.value = {...draft,group,shadow};
}
watch(form, () => { preview.value = undefined; }, {deep:true,flush:"sync"});
async function run(task:()=>Promise<void>) {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  try { await task(); }
  catch (e) {error.value = e instanceof Error ? e.message : String(e);}
  finally {busy.value = false;}
}
async function load() {
  if (dirty.value && !await confirmDiscardDirty("重新检查接入")) return;
  await run(async () => reset(await apiGet<Launch>(prefix.value)));
}
function check() {
  if (!form.value) return;
  const values = {...form.value};
  preview.value = undefined;
  void run(async () => {
    const data = await apiPost<Plan>(prefix.value+"/preview", values);
    if (!data?.revision) throw Error("未收到完整的预览，请检查核心插件版本。");
    preview.value = data;
  });
}
async function commit(undo = false) {
  const target = undo ? info.value?.previous : preview.value;
  if (!target || !info.value || !form.value || busy.value) return;
  const body = {...(undo ? {} : form.value), revision:target.revision, confirm:true};
  await run(async () => {
    const ok = await confirmAction({
      title: undo ? "撤销最近的接入设置？" : "应用接入设置？",
      target:target.title,
      message:undo ? "只恢复上次向导更改的参数。如果后来又改过这些参数，将停止恢复。" :
        "配置立即生效。接话方式和回复模型会应用到整个核心，私聊专用模型与群画像仍优先。",
      warning:undo ? "当前尚未保存的向导选择会被重置。" : preview.value?.notes.slice(1).join(" "),
      confirmLabel:undo ? "撤销设置" : "确认应用", danger:true,
    });
    if (!ok || disposed) return;
    const data = await apiPost<Launch>(prefix.value + (undo ? "/undo" : "/apply"), body);
    if (disposed) return;
    reset(data);
    pushToast(undo?"已撤销接入设置":"已应用接入设置","success");
    emit("saved");
  });
}
function formats(capabilities: Record<string,string>) {
  return Object.entries(capabilities).filter(([,v])=>v==="conditional").map(([k])=>mediaLabels[k] || k).join("、") || "未声明附件支持";
}
onMounted(load);
</script>

<template>
  <section class="launch stack" aria-label="接入向导" :aria-busy="busy">
    <div class="launch-top">
      <div>
        <h2>让群间接入聊天</h2>
        <p class="muted">读取当前实例的服务清单。检查和预览不会调用模型或向群里发消息。</p>
      </div>
      <button class="btn btn-sm" type="button" :disabled="busy" @click="load"><AppIcon name="refresh" />重新检测</button>
    </div>
    <p v-if="error" class="alert alert-error" role="alert">{{error}}</p>
    <div v-if="!info && busy" class="muted" role="status">正在读取模型与平台…</div>
    <template v-if="info && form">
      <div class="counts">
        <span v-for="(label,id) in labels" :key="id" :class="{found:info.pools[id].length}">
          <i aria-hidden="true"></i>{{label}} <b>{{info.pools[id].length}}</b>
        </span>
      </div>
      <div v-if="info.warnings.length" class="alerts" role="status">
        <p v-for="item in info.warnings" :key="item.code">{{item.message}}</p>
      </div>
      <div class="connect">
        <div class="modes" role="group" aria-label="接入方式">
          <button v-for="p in info.profiles" :key="p.id" type="button" :disabled="busy"
            :aria-pressed="p.id===form.mode" @click="choose(p.id)">
            <AppIcon :name="icons[p.id]" :size="20"/>
            <span><strong>{{p.title}}</strong><em v-if="p.id===info.recommended && !p.missing.length">推荐</em>
              <small>{{p.hint}}</small><small v-if="p.missing.length" class="need">还缺{{p.missing.join("、")}}</small></span>
          </button>
        </div>
        <form @submit.prevent="check" class="selection">
          <fieldset :disabled="busy">
            <legend>{{current?.title}}的接入设置</legend>
            <label>回复模型
              <select v-model="form.chat" class="select" required>
                <option value="">{{ chats.length ? "选择一个聊天模型" : "请先在 AstrBot 配置可用模型" }}</option>
                <option v-for="p in chats" :key="p.id" :value="p.id">{{p.id}}{{p.local?"（本机）":""}}</option>
              </select>
            </label>
            <label v-if="form.mode==='enhanced'">参与抉择
              <select v-model="form.decision" class="select" required>
                <option value="">选择原生抉择模型</option>
                <option v-for="p in info.pools.decision" :key="p.id" :value="p.id">{{p.id}}</option>
              </select>
            </label>
            <label v-if="form.mode==='enhanced'||form.mode==='standard'">多人讨论归属
              <select v-model="form.rerank" class="select" :required="form.mode==='enhanced'">
                <option value="">{{form.mode==='enhanced'?"选择重排服务":"自动选择唯一可用的重排服务，否则沿用聊天模型"}}</option>
                <option v-for="p in info.pools.rerank" :key="p.id" :value="p.id">{{p.id}}</option>
              </select>
            </label>
            <label>追加接管群（可选）
              <input v-model.trim="form.group" class="input" placeholder="实例:GroupMessage:群号" maxlength="160"/>
              <small>留空保留接管范围。仅填群号会匹配所有实例的同号群。</small>
            </label>
            <label class="check"><input v-model="form.shadow" type="checkbox"/> 全局仅观察，保留判断调用</label>
            <div class="actions">
              <button type="submit" class="btn btn-primary" :disabled="!!current?.missing.length">预览改动</button>
              <button v-if="dirty" class="btn btn-ghost" type="button" @click="reset(info)">重置选择</button>
            </div>
          </fieldset>
        </form>
      </div>
      <div v-if="preview" class="card review" aria-live="polite">
        <h3>{{preview.title}} · {{preview.changes.length ? preview.changes.length+" 项改动" : "与当前配置相同"}}</h3>
        <div class="change" v-for="item in preview.changes" :key="item.key">
          <strong>{{item.label}}</strong><span>{{pretty(item.before)}}</span><span class="final-value">改为 {{pretty(item.after)}}</span>
        </div>
        <p v-for="note in preview.notes" :key="note" class="muted">{{note}}</p>
        <button v-if="preview.changes.length" type="button" class="btn btn-primary" :disabled="busy" @click="commit()">应用这份设置</button>
      </div>
      <div class="actions" v-if="info.previous">
        <span class="muted">上次应用「{{info.previous.title}}」 {{new Date(info.previous.at*1000).toLocaleString("zh-CN")}}</span>
        <button class="btn btn-sm" type="button" :disabled="busy" @click="commit(true)"><AppIcon name="undo"/>撤销上次设置</button>
      </div>
      <details class="more" :open="!info.platforms.length">
        <summary>平台与输入支持（{{info.platforms.length}}）</summary>
        <p class="muted">按适配器声明显示。文件类型、权限和开关会影响实际接收。这里没有发送测试消息。</p>
        <p v-if="!info.platforms.length">未检测到平台实例，请先在 AstrBot 连接机器人。</p>
        <div class="platform" v-for="p in info.platforms" :key="p.id">
          <div><strong>{{p.label}}</strong><small>{{p.id}}</small></div>
          <span>{{p.running?"运行中":p.status==="unknown"?"状态未知":p.status}}</span>
          <span>{{formats(p.capabilities)}}</span>
        </div>
      </details>
      <details v-if="info.tools" class="more">
        <summary>可用工具与权限（{{info.tools.filter(t=>t.active).length}} / {{info.tools.length}}）</summary>
        <p class="muted">这里只展示已识别的能力。每次对话还会核对当前成员的授权。</p>
        <div v-for="tool in info.tools" :key="tool.source + tool.name" class="cap">
          <code>{{tool.name}}</code><span>{{tool.source}}</span><span>{{access[tool.access] || tool.access}} · {{tool.egress==="external"?"外部服务":"本地"}}</span>
          <span>成本{{costs[tool.cost] || tool.cost}}</span><span>{{!tool.active?"未加载":tool.requires_authorization?"调用前核验授权":"可用"}}</span>
        </div>
      </details>
      <LocalProfiles :api-prefix="apiPrefix" :providers="[...info.pools.chat,...info.pools.decision]" />
    </template>
  </section>
</template>

<style scoped>
.launch{min-width:0;line-height:1.6}
.launch h2,.launch h3,.launch p{margin:0}
.launch h2{font-size:1.2rem}
.launch-top,.actions,.counts,.counts span,.check{display:flex;align-items:center;flex-wrap:wrap;gap:10px}
.launch-top{justify-content:space-between}
.counts{gap:14px 26px;color:var(--ds-muted)}
.counts span{gap:6px}
.counts i{height:8px;width:8px;border-radius:50%;border:1px solid currentColor}
.found i{background:var(--ds-accent);border-color:var(--ds-accent)}
.found b,.final-value{color:var(--ds-accent)}
.alerts{border-inline-start:3px solid var(--ds-warning);padding:9px 15px;background:var(--ds-warning-soft);color:var(--ds-text-secondary)}
.connect{display:grid;grid-template-columns:minmax(265px, 2fr) minmax(0,3fr);border:1px solid var(--ds-border);border-radius:var(--ds-radius-md);background:var(--ds-surface);overflow:hidden}
.modes{padding:10px;background:var(--ds-surface-subtle);display:grid;align-content:start;gap:5px}
.modes button{display:flex;align-items:flex-start;text-align:left;line-height:1.5;color:var(--ds-text);border:1px solid transparent;padding:13px;gap:11px;border-radius:9px;background:transparent;cursor:pointer;font:inherit}
.modes button[aria-pressed=true]{background:var(--ds-surface);border-color:var(--ds-strong);box-shadow:var(--ds-shadow-xs);color:var(--ds-accent)}
.modes button:hover{border-color:var(--ds-accent)}
.modes svg{flex:none;margin-top:2px}
small{display:block;color:var(--ds-muted);font-size:.8rem;font-weight:400;margin-top:3px;line-height:1.5}
em{font-size:12px;font-weight:500;margin-left:10px;color:var(--ds-accent);font-style:normal}
.need{color:var(--ds-warning)}
.selection{padding:clamp(15px,3vw,32px);min-width:0}
fieldset{min-width:0;margin:0;padding:0;border:0;display:grid;gap:15px}
legend{font-size:1rem;font-weight:700;padding:0;margin-bottom:14px}
label{display:block;min-width:0;font-weight:500}
.check{font-weight:400}
.input,.select{display:block;width:100%;max-width:100%;min-width:0;margin-top:5px}
.change,.platform,.cap{display:grid;align-items:center;grid-template-columns:1fr 1.2fr 1.4fr;padding:10px 0;gap:10px;border-bottom:1px solid var(--ds-border);overflow-wrap:anywhere}
.cap{grid-template-columns:2fr .8fr 1.2fr .8fr 1fr}
.review{display:grid;gap:9px}
.review button{justify-self:start}
.more{border-top:1px solid var(--ds-border);padding:12px 0}
.more summary{cursor:pointer;font-weight:600}
.more p{margin-top:9px}
:focus-visible{outline:2px solid var(--ds-accent);outline-offset:2px}
button:disabled{cursor:default}
@media(max-width:780px){
  .connect{grid-template-columns:minmax(0,1fr)}
  .modes{grid-template-columns:1fr 1fr}.modes button{display:block;padding:10px}.modes svg{display:none}
  .change,.platform,.cap{grid-template-columns:repeat(2,minmax(0,1fr));font-size:.85rem}
  .change strong,.platform div,.cap code{grid-column:1/-1}
  .platform span:last-child{grid-column:1/-1}
}
</style>
