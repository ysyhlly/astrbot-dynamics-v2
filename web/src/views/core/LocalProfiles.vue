<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";
import { confirmAction } from "@/composables/useConfirm";
import { registerDirtyGuard, unregisterDirtyGuard } from "@/composables/useSafety";
import { localDraft, checkProfiles, type LocalModels, type Profile, type Provider } from "./launch";

const props = defineProps<{apiPrefix:string; providers:Provider[]}>();
const emit = defineEmits<{saved:[]}>();
const labels: Record<string,string> = {text:"本地回复",structured:"结构化任务",vision:"视觉",closure:"收尾判断",jev:"原生抉择"};
const data = ref<LocalModels>();
const profiles = ref<Profile[]>([]);
const loading = ref(false);
const warning = ref("");
const key = "core-local-models";
const dirty = computed(() => data.value && JSON.stringify(profiles.value)!==JSON.stringify(data.value.profiles));
registerDirtyGuard(key, () => !!dirty.value);
let disposed = false;
onBeforeUnmount(() => {disposed=true;unregisterDirtyGuard(key);});
function reset(result:LocalModels) {
  if(!result?.revision || !Array.isArray(result.profiles)) throw Error("未读到本地模型档案，请检查核心版本。");
  data.value = result;
  profiles.value = JSON.parse(JSON.stringify(result.profiles));
}
const discovered = computed(() => props.providers.filter(p=>p.candidate && !profiles.value.some(row=>row.provider_id===p.id)));
function addCandidate(entry:Provider) {
  if (!entry.candidate || loading.value) return;
  profiles.value.push({...entry.candidate, capabilities:[...entry.candidate.capabilities]});
}
function add(){
  const row = localDraft();
  const local = props.providers.filter(p => p.local && !profiles.value.some(r=>r.provider_id===p.id)
    && p.id!=="localhost/gemma-4-12b-it-qat");
  if (local.length===1) {row.provider_id=local[0]!.id; updateModel(row);}
  profiles.value.push(row);
}
function updateModel(p: Profile){
  const entry = props.providers.find(item => item.id === p.provider_id);
  if (entry) p.model = entry.model;
  if (entry?.candidate) {
    p.port = entry.candidate.port;
    p.provider_source_id = entry.candidate.provider_source_id;
  }
}
async function refresh(save=false){
  if (loading.value) return;
  loading.value=true;
  warning.value="";
  try {
    const path = props.apiPrefix+"/local-models";
    if (!save) {reset(await apiGet<LocalModels>(path));return;}
    const payload={profiles:checkProfiles(profiles.value), revision:data.value?.revision,confirm:true};
    if (!await confirmAction({
      title:"保存本地模型档案？", message:"只登记本机服务的身份与能力。不会切换现有回复模型，也不会建立远程连接。",
      warning:"删除档案会停止相应本机优化，请检查关联的模型选择。", target:profiles.value.length+" 份自定义档案",confirmLabel:"保存档案"
    }) || disposed) return;
    reset(await apiPost<LocalModels>(path,payload));
    emit("saved");
    pushToast("本地模型档案已保存","success");
  } catch(e){warning.value=e instanceof Error ? e.message : String(e);}
  finally{loading.value=false;}
}
onMounted(()=>refresh());
</script>

<template>
  <details class="profiles">
    <summary>本地模型能力档案（{{ profiles.length }} 份自定义）</summary>
    <p class="muted">适用于本机或 Docker 宿主机的兼容服务。沿用内置模型的用户无需添加。运行时会核对实际模型、身份、端口和代理设置。</p>
    <div v-if="warning" class="alert alert-warn" role="alert">{{warning}}</div>
    <button v-if="!data" type="button" class="btn" :disabled="loading" @click="refresh()">重新读取档案</button>
    <form v-else @submit.prevent="refresh(true)">
      <div class="profile-tools" v-if="discovered.length">
        <span class="muted">自动识别了以下本机服务。请确认它们确实在本机推理，再选择支持的能力。</span>
        <button type="button" class="btn btn-sm" v-for="p in discovered" :key="p.id" :disabled="loading" @click="addCandidate(p)">
          填入 {{p.model}} · {{p.candidate?.port}}
        </button>
      </div>
      <datalist id="local-model-candidates">
        <option v-for="p in providers.filter(x=>x.local)" :key="p.id" :value="p.id">{{p.model}}</option>
      </datalist>
      <fieldset :disabled="loading" v-for="(row,i) in profiles" :key="i">
        <legend>模型 {{i+1}}</legend>
        <div class="profile-row">
          <label>服务标识<input class="input" v-model="row.provider_id" list="local-model-candidates" @change="updateModel(row)" required /></label>
          <label>实际模型名<input class="input" v-model="row.model" required /></label>
          <label>来源标识<input class="input" v-model="row.provider_source_id" required /></label>
          <label>端口<input class="input" v-model.number="row.port" required type="number" min="1" max="65535" /></label>
          <label>后端<select class="select" v-model="row.backend"><option>llama.cpp</option><option value="strata">Strata</option></select></label>
        </div>
        <div class="profile-tools">
          <label v-for="(label,id) in labels" :key="id"><input type="checkbox" v-model="row.capabilities" :value="id" /> {{label}}</label>
          <button type="button" class="btn btn-sm" @click="profiles.splice(i,1)">移除此档案</button>
        </div>
      </fieldset>
      <div class="profile-tools">
        <button type="button" class="btn" :disabled="loading" @click="add">添加本机模型</button>
        <button type="submit" class="btn btn-primary" :disabled="loading || !dirty">保存档案</button>
        <button type="button" class="btn btn-ghost" v-if="dirty" :disabled="loading" @click="reset(data)">放弃修改</button>
      </div>
    </form>
  </details>
</template>

<style scoped>
.profiles{border-top:1px solid var(--ds-border);padding-block:12px}
summary{cursor:pointer;font-weight:600}
.profile-row{display:grid;gap:12px;grid-template-columns:2fr 1.7fr 1.1fr minmax(105px,.7fr) minmax(115px,1fr)}
.profile-tools,.profile-tools label{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
.profile-tools{margin-top:12px;gap:16px}
label,fieldset{min-width:0}
fieldset{padding:15px;border:1px solid var(--ds-border);border-radius:var(--ds-radius-sm);margin:12px 0}
input:not([type=checkbox]),select{display:block;margin-top:5px;width:100%;min-width:0}
@media(max-width:920px){.profile-row{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:560px){.profile-row{grid-template-columns:1fr}}
</style>
