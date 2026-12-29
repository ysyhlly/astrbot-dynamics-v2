<script setup lang="ts">
import { computed, ref } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { pushToast } from "@/composables/useDynamics";

interface Case {
  id:number; trigger:string; reply:string; grade:string; model:string; draft:string;
  exact:number|null; diagnosis:string; dimensions:Record<string,number>;
  reactions:string[]; lessons:number[]; cases:number[];
}
interface Run { options:string[]; provider:string; elapsed_ms:number; prompt:string; system:string }
const props=defineProps<{prefix:string; umo?:string}>();
const emit=defineEmits(["saved"]);
const url=props.prefix+"/feedback/";
const cursor = ref<string>();
const items=ref<Case[]>([]), current=computed(()=>items.value[0]);
const axes:Record<string,string>={timing:"时机",recipient:"对象",context:"语境",accuracy:"事实",persona:"人设",naturalness:"自然度",emotion:"情绪",relationship:"关系",engagement:"互动"};
const busy=ref(false), loaded=ref(false), reveal=ref(false), allow=ref(false);
const provider=ref(""), instruction=ref(""), rewrite=ref(""), relation=ref(""), note=ref("");
const selected=ref<string[]>([]), run=ref<Run>();
function next(){
  items.value.shift();
  run.value=undefined;
  selected.value=[];
  reveal.value=allow.value=false;
  rewrite.value=relation.value=note.value="";
}
async function act(mode:string){
  if(busy.value)return;
  busy.value=true;
  try{
    if (mode === "load" || mode === "more") {
      const data = await apiGet<{items: Case[]; cursor?: string}>(url + "queue", {
        umo: props.umo,
        cursor: mode === "more" ? cursor.value : undefined,
      });
      next();
      items.value = data.items;
      cursor.value = data.cursor;
      loaded.value=true;
      return;
    }
    const c=current.value;
    if(!c)return;
    if(mode==="replay"){
      run.value=await apiPost<Run>(url+"replay",{feedback_id:c.id,provider:provider.value,instruction:instruction.value});
      selected.value=[];
      reveal.value=false;
      return;
    }
    const good=mode==="original" || (mode==="choose" && !rewrite.value.trim() && selected.value.includes(c.reply));
    const ideal=mode==="choose" && !good ? rewrite.value.trim() || selected.value[0] : "";
    await apiPost(url+"cases/override",{feedback_id:c.id,manual_layer:mode==="silence"?"timing":mode==="reject"?"discard":"content",
      human_verdict:good?"positive":"negative",human_rewrite:ideal,human_note:note.value,
      relation:relation.value,selected:mode==="choose"?selected.value:[],provider:run.value?.provider,
      rl_excluded:!allow.value || mode==="reject"});
    next();
    emit("saved");
    pushToast("已保存审核","success");
  }catch(e){pushToast(String(e),"error")}finally{busy.value=false}
}
</script>
<template>
  <section class="review">
    <div class="actions">
      <strong>优先审核 · 群聊</strong>
      <button class="btn" :disabled="busy" @click="act('load')">{{ busy?'处理中…':loaded?'刷新队列':'打开队列' }}</button>
      <span v-if="loaded">本页 {{ items.length }} 条待审</span>
      <button v-if="cursor && !current" class="btn" :disabled="busy" @click="act('more')">继续查看待审记录</button>
    </div>
    <fieldset v-if="current" :disabled="busy">
      <p>#{{current.id}}　{{current.trigger || '未记录触发文本'}}</p>
      <details><summary>对照模型与提示词</summary>
        <input v-model="provider" placeholder="供应商 ID，留空用评估模型" />
        <input v-model="instruction" placeholder="本轮表达要求" maxlength="600"/>
      </details>
      <div class="actions">
        <button class="btn" @click="act('replay')">{{run?'重新生成':'四选盲测'}}</button>
        <button class="btn" @click="reveal=!reveal">{{reveal?'收起详情':'查看原回复与证据'}}</button>
        <button class="btn" @click="next">跳过</button>
      </div>
      <label v-for="(s,i) in run?.options" :key="s" class="option">
        <input v-model="selected" type="checkbox" :value="s"/> {{'ABCD'[i]}}　{{s}}
      </label>
      <div v-if="reveal">
        <p>{{current.model}} · {{current.grade}} 级　{{current.reply}}</p>
        <p v-if="current.draft && current.draft!==current.reply">发送前　{{current.draft}}</p>
        <p>精确引用 {{current.exact??'未知'}} · 注入经验 {{current.lessons.join(', ')||'无'}} · 案例 {{current.cases.join(', ')||'无'}}</p>
        <p v-for="(text,i) in current.reactions" :key="i">{{text}}</p>
        <div class="actions"><span v-for="(name,k) in axes" :key="k">{{name}} {{current.dimensions[k]??'未知'}}</span></div>
        <p>自动诊断　{{current.diagnosis}}</p>
        <details v-if="run"><summary>{{run.provider}} · {{run.elapsed_ms}} ms · 回放输入</summary>{{run.system}} {{run.prompt}}</details>
      </div>
      <input v-model="rewrite" placeholder="自定义理想回复（优先采用）"/>
      <input v-model="relation" placeholder="适用关系"/>
      <input v-model="note" placeholder="问题与长期建议"/>
      <label><input v-model="allow" type="checkbox"/> 允许用于训练</label>
      <div class="actions">
        <button class="btn" :disabled="!rewrite.trim()&&!selected.length" @click="act('choose')">保存偏好</button>
        <button v-if="reveal" class="btn" @click="act('original')">原回复合适</button>
        <button class="btn" @click="act('silence')">应该沉默</button>
        <button class="btn" @click="act('reject')">全部淘汰</button>
      </div>
    </fieldset>
  </section>
</template>
<style scoped>
.review{padding:12px 0;overflow-wrap:anywhere}
.actions{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
fieldset{display:grid;gap:10px;min-width:0;padding:12px 0;border:0;grid-template-columns:minmax(0,1fr)}
fieldset input:not([type=checkbox]){width:100%;min-width:0;box-sizing:border-box;padding:8px}
.option{display:block;padding:8px;cursor:pointer;border-left:3px solid var(--ds-accent)}
</style>
