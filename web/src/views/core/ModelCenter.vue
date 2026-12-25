<script setup lang="ts">
import { computed, ref } from "vue";
import AppIcon from "@/components/AppIcon.vue";
import LocalProfiles from "./LocalProfiles.vue";
import { approach, blank, choices, countLinked, hints, isText, modelLabel, primary, providerLabel,
         roles, selected, templates, type Role } from "./modelCenter";
import { useModelCenter } from "./useModelCenter";

const props = defineProps<{apiPrefix:string}>();
const emit = defineEmits<{saved:[]}>();
const {info, form, report, changes, errorBox, error, busy, dirty, named, title, selectedName, acknowledge,
       patterns, choosePattern, refresh, loadForm, loadOriginal, invalidate, preview, apply, save} = useModelCenter(props.apiPrefix, () => emit("saved"));
const editing = ref(false);
const current = computed(() => info.value?.tasks.find(t => t.key === primary)?.before);
const vision = computed(() => info.value ? choices(info.value,"vision") : []);
function placeholder(key: Role) {
  if (key === "main") return info.value?.pools.chat.length ? "选择主聊天模型" : "请在 AstrBot 中先启用聊天模型";
  if (key === "background") return "跟随主聊天模型";
  const ids = [...new Set((info.value?.tasks ?? []).filter(t => t.role===key).map(t=>t.native).filter(Boolean))];
  const value = ids.length === 1 ? modelLabel(info.value!,ids[0]!) : ids.length>1?"分别设置":"默认";
  return "沿用原设置 · " + value;
}
function capability(key: Role) {
  const snapshot=info.value!, draft=form.value!;
  const id = draft[key] || (key === "background" ? draft.main : "");
  const row = choices(snapshot,key).find(m=>m.id===id);
  if (!row) return hints[key];
  const msg = [approach(row)];
  if (isText(key)) {
    msg.push(row.structured === true ? "支持结构化" : row.structured === false ? "无结构化" : "结构化未声明");
    msg.push(row.tools === true ? "支持工具" : row.tools === false ? "无工具" : "工具能力未知");
  } else if (key==="vision") msg.push("支持图片输入");
  return msg.join(" · ");
}
const linked = computed(() => form.value && info.value ? countLinked(info.value.tasks,form.value) : 0);
const protectedCount = computed(() => info.value?.tasks.filter(t=>t.key!==primary &&
    ((form.value?.links[t.key] ?? "native")==="native" || (!isText(t.role) && !form.value?.[t.role]))).length ?? 0);
const sections = computed(() => [...new Set(info.value?.tasks.map(t=>t.group) ?? [])]);
const previousTitle = computed(() => info.value?.previous ?? "");
const savedNames = computed(() => Object.keys(info.value?.presets ?? {}));
const tips = computed(() => info.value?.warnings ?? []);
const opts = computed(() => info.value?.options ?? {});
const hasIndex = computed(() => Object.values(opts.value).some(o=>o.indexed));
const short = (id:string) => modelLabel(info.value!, id);
</script>

<template>
  <section class="model-center stack" aria-label="统一模型管理" :aria-busy="busy">
    <header class="row-between heading">
      <div>
        <h2>模型中心</h2>
        <p v-if="info">当前使用「{{ info.title }}」<span v-if="current"> · {{ short(current) }}</span></p>
      </div>
      <div class="actions">
        <button class="btn btn-sm" type="button" :disabled="busy" @click="refresh()">
          <AppIcon name="refresh" :size="15" />重新检测
        </button>
        <button v-if="previousTitle" class="btn btn-sm" type="button" :disabled="busy" @click="preview('undo')">
          <AppIcon name="undo" :size="15" />撤销上次切换
        </button>
      </div>
    </header>
    <div v-if="error" ref="errorBox" tabindex="-1" role="alert" class="alert alert-warn">{{ error }}</div>
    <div v-if="!info && busy" class="muted" role="status">正在读取本机与宿主模型…</div>
    <template v-if="info && form">
      <fieldset class="selection" :disabled="busy">
        <div class="patterns" aria-label="内置方案">
          <button v-for="item in patterns" :key="item.id" type="button" :aria-pressed="title===item.id" :disabled="!!item.missing.length"
                  @click="choosePattern(item.id)">
            <span><AppIcon :name="item.id==='quality'?'brain':item.id==='local'?'shield':'zap'" :size="17"/>
              {{item.title}}</span>
            <small>{{item.missing[0] || templates[item.id]}}</small>
          </button>
        </div>
        <div v-if="savedNames.length" class="saved">
          <label for="choose-saved">我的方案</label>
          <select id="choose-saved" class="select" :value="selectedName"
            @change="e => {const name = (e.target as HTMLSelectElement).value; if (name) loadForm(info!.presets[name]!, '', name); else loadOriginal();}">
            <option value="">当前设置</option>
            <option v-for="name in savedNames" :key="name" :value="name">{{name}}</option>
          </select>
          <button class="btn btn-sm" type="button" v-if="selectedName" @click="named=selectedName;save('delete')">移除方案</button>
        </div>
        <div class="routes">
          <label v-for="role in roles" :key="role" :class="{special: !isText(role)}">
            <span>{{info.roles[role]}}<span v-if="role==='embedding' && hasIndex" class="lock">已有索引</span></span>
            <select class="select" :aria-label="info.roles[role]" v-model="form[role]" :title="form[role] || placeholder(role)">
              <option value="" :disabled="role==='main'">{{placeholder(role)}}</option>
              <option v-if="form[role] && !choices(info,role).some(p=>p.id===form![role])" :value="form[role]" disabled>
                不可用 · {{form[role]}}
              </option>
              <option v-for="m in choices(info,role)" :value="m.id" :key="m.id">{{providerLabel(m)}}</option>
            </select>
            <small>{{capability(role)}}</small>
          </label>
        </div>
        <div class="quick">
          <label class="toggle"><input v-model="form.local_text" type="checkbox" />仅允许已登记的本地文本模型</label>
          <span v-if="info.protected" class="muted">核心已限制群聊文本使用本机服务</span>
        </div>
        <div class="bar">
          <div class="status">
            <strong>{{info.active && !dirty ? "已关联" : "将关联"}} {{linked}} 项文本任务</strong>
            <small>{{protectedCount}} 项保留原设置。{{dirty?"修改尚未生效。":info.active?"后续请求使用当前方案。":"应用前可逐项核对。"}}</small>
          </div>
          <div class="actions">
            <button v-if="dirty" type="button" class="btn btn-ghost btn-sm" @click="loadOriginal()">重置选择</button>
            <button type="button" class="btn btn-sm" @click="editing=!editing">另存方案</button>
            <button type="button" class="btn btn-primary" :disabled="!form.main" @click="preview()">预览切换</button>
          </div>
        </div>
        <form v-if="editing" class="saved" @submit.prevent="save('save')">
          <label for="save-model-name">方案名称</label>
          <input class="input" id="save-model-name" v-model.trim="named" maxlength="24" placeholder="例如，周末联机" required/>
          <button type="submit" class="btn btn-sm" :disabled="!named || !form.main">保存方案</button>
          <span class="muted">保存不会切换模型。</span>
        </form>
      </fieldset>

      <section v-if="report" class="model-preview" ref="changes" tabindex="-1" aria-label="模型切换预览">
        <header class="row-between">
          <h3>{{report.action==="undo"?"回滚到":report.action==="release"?"恢复":"切换到"}}「{{report.title}}」</h3>
          <span>{{ report.changes.length }} 项任务变化 · 全局生效</span>
        </header>
        <p v-for="reason in report.blocked" class="warn" role="alert" :key="reason">{{reason}}</p>
        <div v-if="report.changes.length" class="diff">
          <div v-for="row in report.changes" :key="row.key">
            <b>{{row.group}} · {{row.label}}</b>
            <span :title="row.before">{{short(row.before)}}<small v-if="row.before!==row.after && short(row.before)===short(row.after)">{{row.before}}</small></span>
            <span aria-hidden="true">→</span>
            <strong :title="row.after">{{short(row.after)}}<small v-if="row.before!==row.after && short(row.before)===short(row.after)">{{row.after}}</small><small v-if="row.before===row.after">{{row.managed?"开始跟随":"恢复原设置"}}</small></strong>
          </div>
        </div>
        <ul v-if="report.notes.length"><li v-for="msg in report.notes" :key="msg">{{msg}}</li></ul>
        <label class="toggle" v-if="report.embedding_change && !report.blocked.length">
          <input v-model="acknowledge" type="checkbox"/>已核对向量模型和现有索引的兼容性
        </label>
        <div class="actions">
          <button type="button" class="btn btn-primary" v-if="!report.blocked.length"
              :disabled="busy || (report.embedding_change && !acknowledge)" @click="apply">
            {{report.action==="undo"?"确认回滚":report.action==="release"?"确认恢复":"确认切换"}}
          </button>
          <button class="btn" type="button" :disabled="busy" @click="invalidate()">取消预览</button>
        </div>
      </section>
      <div v-if="tips.length" class="notice">
        <strong>当前设置需要检查</strong>
        <p v-for="msg in tips" :key="msg">{{msg}}</p>
        <button v-if="vision.length===1 && !form.vision" class="btn btn-sm" type="button"
                :disabled="busy" @click="form.vision=vision[0]!.id">选用本地识图 · {{ vision[0]!.model }}</button>
      </div>
      <details class="advanced">
        <summary>按任务单独设置 <span>{{info.tasks.length}} 项</span></summary>
        <p>选择跟随方式或固定模型。保留原设置的任务继续使用原插件的配置与默认规则。</p>
        <div class="actions">
          <button class="btn btn-sm" type="button" :disabled="busy" @click="form.links={...info.suggested.links}">识别重复配置并跟随</button>
          <button class="btn btn-sm" type="button" :disabled="busy" @click="form.links=Object.fromEntries(Object.keys(form.links).map(k=>[k,'native']))">仅切换主聊天</button>
          <span v-if="info.repeated>1" class="muted">原配置中有 {{info.repeated}} 项文本任务使用同一模型。</span>
        </div>
        <section v-for="section in sections" :key="section" class="group">
          <h4>{{section}}</h4>
          <div v-for="row in info.tasks.filter(t=>t.group===section)" :key="row.key" class="task">
            <label :for="row.key">{{row.label}}<small :title="row.before">当前 · {{short(row.before)}}</small></label>
            <select :id="row.key" v-if="row.key!==primary" class="select" v-model="form.links[row.key]" :disabled="busy">
              <option value="native">{{blank}}</option>
              <option value="follow">跟随{{info.roles[row.role]}}</option>
              <template v-if="isText(row.role)">
                <option v-if="row.role!=='main'" value="main">跟随主聊天</option>
                <option v-if="row.role!=='background'" value="background">跟随后台分析</option>
                <option v-if="form.links[row.key]?.startsWith('fixed:') && !info.pools.chat.some(m=>'fixed:'+m.id===form!.links[row.key])"
                        :value="form.links[row.key]" disabled>固定模型不可用</option>
                <option v-for="m in choices(info,row.role)" :key="m.id" :value="'fixed:'+m.id">固定 · {{providerLabel(m)}}</option>
              </template>
            </select>
            <span v-else>主聊天</span>
            <strong :title="selected(row,form)">{{short(selected(row,form))}}</strong>
          </div>
        </section>
      </details>
      <LocalProfiles :api-prefix="apiPrefix" :providers="[...info.pools.chat,...info.pools.decision]" @saved="refresh(true)"/>
      <footer class="row-between">
        <p>检测只读取服务声明，不调用模型。切换仅影响后续请求，不改变群范围、生图、联网工具或价格设置。</p>
        <button v-if="info.active" class="btn btn-sm" :disabled="busy" type="button" @click="preview('release')">恢复各插件原配置</button>
      </footer>
    </template>
  </section>
</template>

<style scoped>
.model-center {min-width:0;line-height:1.55;overflow-wrap:anywhere}
.model-center h2,.model-center h3,.model-center h4,.model-center p{margin:0}
h2{font-size:1.2rem;line-height:1.5}h3{font-size:1rem}
header,footer,.actions,.saved,.bar,.quick,.toggle,.patterns span{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
header,footer,.bar,.quick{justify-content:space-between}
.heading p,small,footer p,.advanced p,.model-preview ul{color:var(--ds-muted);font-size:13px}
small{display:block;font-weight:400;margin-top:3px;line-height:1.45}
fieldset,.model-preview{border:1px solid var(--ds-border);border-radius:var(--ds-radius-md);background:var(--ds-surface);min-width:0;margin:0;padding:0}
.patterns,.routes{display:grid;grid-template-columns:repeat(3,minmax(0,1fr))}
.patterns{padding:6px;gap:4px;background:var(--ds-surface-subtle);border-radius:var(--ds-radius-md) var(--ds-radius-md) 0 0}
.patterns button{min-width:0;cursor:pointer;color:var(--ds-text);font:inherit;text-align:left;background:none;border:1px solid transparent;border-radius:var(--ds-radius-sm);padding:12px}
.patterns button[aria-pressed=true]{color:var(--ds-accent);border-color:var(--ds-accent);background:var(--ds-surface)}
.patterns button:disabled{opacity:.7;cursor:not-allowed}
.patterns button:hover:not(:disabled){border-color:var(--ds-strong)}
.patterns span,.routes label>span{font-weight:650}
.routes,.bar,.model-preview{padding:clamp(14px,2vw,22px)}
.routes{gap:18px 24px}
.routes label,.status,.task>*{min-width:0}
.model-center .select,.model-center .input{min-width:0;max-width:100%;width:100%}
.routes .select{margin-top:6px;text-overflow:ellipsis}
.quick,.saved{padding:0 clamp(14px,2vw,22px) 16px}
.saved{padding-block:14px;border-top:1px solid var(--ds-border)}
.saved .select,.saved .input{max-width:18rem;flex:1 1 10rem}
.lock,summary span{margin-left:8px;font-size:12px;color:var(--ds-muted);font-weight:400}
.toggle{font-size:13px;color:var(--ds-text-secondary);gap:6px}
.bar{border-top:1px solid var(--ds-border);padding-block:14px}
.status strong,.task strong,.diff strong{color:var(--ds-accent)}
.notice,.warn{border-inline-start:3px solid var(--ds-warning);padding:10px 16px;background:var(--ds-warning-soft)}
.notice p,.notice button{margin-top:5px}
.model-preview{display:grid;gap:12px;scroll-margin-top:86px;border-color:var(--ds-accent)}
.model-preview:focus{outline:2px solid var(--ds-accent-soft)}
.diff{max-height:320px;overflow:auto}
.diff>div,.task{display:grid;align-items:center;gap:14px;padding:11px 0;border-bottom:1px solid var(--ds-border);font-size:13px}
.diff>div{grid-template-columns:1fr 1fr auto 1fr}
.diff span{color:var(--ds-muted)}
.model-preview ul{margin:0;padding-left:20px}
summary{cursor:pointer;font-weight:650}
.advanced{padding:5px 0}
.advanced[open] summary,.advanced p{margin-bottom:12px}
.group{margin-top:20px}.group h4{font-size:.92rem}
.task{grid-template-columns:1fr 1.25fr 1fr}
footer p{flex:1 1 360px}
@media(max-width:1000px){.routes{grid-template-columns:repeat(2,minmax(0,1fr))}.patterns button{padding:8px}}
@media(max-width:720px){.patterns,.routes,.task{grid-template-columns:1fr}.task,.routes{gap:9px}.task{padding:14px 0}
  .patterns small{margin-left:27px}.diff>div{grid-template-columns:1fr auto 1fr;gap:5px}
  .diff b{grid-column:1/-1}.bar .actions,.bar .btn-primary{flex:1 1 auto}.saved .input,.saved .select{max-width:none}
  .patterns span{font-size:14px}.routes{gap:16px}.status{width:100%}.quick{align-items:flex-start}.toggle{flex-wrap:nowrap}
}
</style>
