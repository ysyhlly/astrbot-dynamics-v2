import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { confirmAction } from "@/composables/useConfirm";
import { pushToast } from "@/composables/useDynamics";
import { confirmDiscardDirty, registerDirtyGuard, unregisterDirtyGuard } from "@/composables/useSafety";
import { choices, copyForm, roles, sameForm, type Template, type Snapshot, type Preview, type ModelForm, type Action } from "./modelCenter";

export function draftTemplates(info: Snapshot, draft: ModelForm): Template[] {
  const chat = choices(info, "main");
  const localChoice = (id: string, fallback: string) =>
    chat.some(m => m.id === id && m.registered && m.structured) ? id : fallback;
  return info.templates.map(item => {
    const form = copyForm(draft);
    form.local_text = item.id === "local";
    if (form.local_text) form.main = localChoice(draft.main, item.form.main);
    else if (draft.local_text && sameForm(draft, info.form)) form.main = item.form.main;
    form.background = item.id === "economy" ? localChoice(draft.background || draft.main, item.form.background) : "";
    const missing = [];
    if ((form.local_text && !form.main) || (item.id === "economy" && !form.background))
      missing.push("请选择已登记的本机结构化模型");
    if (!chat.some(m => m.id === form.main)) missing.push("请选择主聊天模型");
    return { ...item, form, missing };
  });
}

export function useModelCenter(prefix: string, onSaved: () => void) {
  const url = prefix + "/model-center";
  const info = ref<Snapshot>();
  const form = ref<ModelForm>();
  const report = ref<Preview>();
  const changes = ref<HTMLElement>();
  const errorBox = ref<HTMLElement>();
  const busy = ref(false);
  const error = ref("");
  const named = ref("");
  const selectedName = ref("");
  const title = ref("");
  const templateBase = ref<ModelForm>();
  const patterns = computed(() => info.value && form.value ? draftTemplates(info.value, form.value) : []);
  const pending = ref<Record<string, unknown>>();
  const acknowledge = ref(false);
  const dirty = computed(() => !!form.value && !!info.value && !sameForm(form.value, info.value.form));
  const key = "core-model-selection";
  registerDirtyGuard(key, () => dirty.value, () => {
    const saved = info.value!.form, draft = form.value!;
    const fields = roles.filter(role => saved[role] !== draft[role]).map(role => info.value!.roles[role]);
    if (saved.local_text !== draft.local_text) fields.push("本地文本限制");
    if (JSON.stringify(saved.links) !== JSON.stringify(draft.links)) fields.push("任务跟随关系");
    return "模型中心 · " + fields.join("、");
  });
  let disposed = false;
  onBeforeUnmount(() => {disposed = true; unregisterDirtyGuard(key);});
  function invalidate() {
    report.value = undefined;
    pending.value = undefined;
    acknowledge.value = false;
    error.value = "";
  }
  watch(form, () => {
    invalidate();
    title.value = "";
    templateBase.value = undefined;
    if (selectedName.value && (!info.value?.presets[selectedName.value] ||
      !sameForm(info.value.presets[selectedName.value]!, form.value!))) selectedName.value = "";
  }, {deep:true, flush:"sync"});
  function reset(snapshot: Snapshot) {
    if (!snapshot?.revision || !snapshot?.pools || !Array.isArray(snapshot.tasks)) throw Error("模型清单不完整，请检查核心版本。");
    title.value = selectedName.value = "";
    info.value = snapshot;
    form.value = copyForm(snapshot.form);
    named.value = "";
    invalidate();
  }
  async function guard(fn: () => Promise<void>) {
    if (busy.value || disposed) return;
    busy.value = true;
    error.value = "";
    try { await fn(); }
    catch (e) {
      if (disposed) return;
      invalidate();
      error.value = e instanceof Error ? e.message : "连接失败，请重新读取配置。";
      await nextTick();
      errorBox.value?.focus();
    } finally {busy.value = false;}
  }
  async function refresh(preserveDraft = false) {
    if (!preserveDraft && dirty.value && !await confirmDiscardDirty("重新获取模型")) return;
    await guard(async () => {
      const snapshot = await apiGet<Snapshot>(url);
      if (disposed) return;
      const draft = preserveDraft && dirty.value && form.value ? copyForm(form.value) : undefined;
      const previous = info.value;
      if (draft && previous && (!sameForm(snapshot.form, previous.form) || previous.active !== snapshot.active)) {
        throw Error("模型方案已在别处更改，请刷新后重新选择。");
      }
      reset(snapshot);
      if (draft) form.value = draft;
    });
  }
  function loadForm(value: ModelForm, template="", name="") {
    if (busy.value) return;
    form.value = copyForm(value);
    title.value = template;
    named.value = selectedName.value = name;
  }
  async function choosePattern(id: string) {
    const item = patterns.value.find(row => row.id === id);
    if (!item || item.missing.length || !form.value || busy.value) return;
    const base = copyForm(form.value);
    const next = item.form;
    const changes = (["main", "background"] as const)
      .filter(role => base[role] && base[role] !== next[role])
      .map(role => info.value!.roles[role] + " · " + base[role] + " → " + (next[role] || "跟随主聊天 " + next.main));
    if (base.local_text && !next.local_text) changes.push("取消仅允许本地文本模型的限制");
    if (changes.length && !await confirmAction({
      title: "用「" + item.title + "」修改当前草稿？", message: changes.join("\n"),
      warning: "仅修改表单，预览确认后才生效。", confirmLabel: "修改草稿", cancelLabel: "保留选择",
    })) return;
    if (disposed || busy.value || !sameForm(base, form.value) || !patterns.value.includes(item)) return;
    loadForm(next, id);
    templateBase.value = base;
  }
  async function preview(action: Action = "switch") {
    if (!info.value || !form.value) return;
    if (action !== "switch" && dirty.value && !await confirmDiscardDirty("查看恢复方案")) return;
    await guard(async () => {
      if (action !== "switch") loadOriginal();
      invalidate();
      const input = {action, form: copyForm(form.value!), template:title.value,
        ...(title.value && templateBase.value ? {template_base: copyForm(templateBase.value)} : {}), name:selectedName.value, revision:info.value!.revision};
      const data = await apiPost<Preview>(url+"/preview",input);
      if (disposed || info.value?.revision !== input.revision || !sameForm(form.value!, input.form)) return;
      if (!data.ticket) throw Error("没有收到可核对的预览，请重新检测。");
      report.value = data;
      pending.value = {...input, ticket:data.ticket};
      await nextTick();
      changes.value?.focus();
    });
  }
  function loadOriginal() {if (info.value) reset(info.value);}
  async function apply() {
    if (!pending.value || !report.value || report.value.blocked.length) return;
    if (report.value.embedding_change && !acknowledge.value) return;
    await guard(async () => {
      const data = await apiPost<Snapshot>(url+"/apply",{...pending.value, confirm:true, confirm_embedding:acknowledge.value});
      if (disposed) return;
      reset(data);
      pushToast("当前模型方案已更新，后续请求生效","success");
      onSaved();
    });
  }
  async function save(action: "save" | "delete") {
    if (!info.value || !form.value || !named.value.trim()) return;
    const name = named.value.trim();
    const remove = action === "delete";
    const existing = Object.prototype.hasOwnProperty.call(info.value.presets, name);
    const draft = copyForm(form.value);
    if (!await confirmAction({title:remove?"移除自定义方案？":existing?"更新同名方案？":"保存自定义方案？",target:name,
        message: "只更新方案列表，当前生效的模型保持不变。",danger:remove||existing,confirmLabel:remove?"确认移除":"确认保存"})) return;
    await guard(async () => {
      const data = await apiPost<Snapshot>(url+"/presets",{name,action,confirm:true,revision:info.value!.revision,form:draft});
      if (disposed) return;
      reset(data);
      form.value = draft;
      if (!remove) named.value = selectedName.value = name;
      pushToast(remove?"已移除方案":"已保存方案","success");
    });
  }
  onMounted(()=>refresh());
  return { info,form,report,changes,errorBox,busy,error,named,selectedName,title,acknowledge,dirty,
           patterns,choosePattern,loadForm,loadOriginal,refresh,preview,invalidate,apply,save };
}
