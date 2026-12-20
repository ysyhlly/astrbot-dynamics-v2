import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { apiGet, apiPost } from "@/api/client";
import { confirmAction } from "@/composables/useConfirm";
import { pushToast } from "@/composables/useDynamics";
import { confirmDiscardDirty, registerDirtyGuard, unregisterDirtyGuard } from "@/composables/useSafety";
import { copyForm, sameForm, type Snapshot, type Preview, type ModelForm, type Action } from "./modelCenter";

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
  const pending = ref<Record<string, unknown>>();
  const acknowledge = ref(false);
  const dirty = computed(() => !!form.value && !!info.value && !sameForm(form.value, info.value.form));
  const key = "core-model-selection";
  registerDirtyGuard(key, () => dirty.value);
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
    if (title.value && !sameForm(info.value!.templates.find(t => t.id === title.value)!.form, form.value!)) title.value = "";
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
  async function preview(action: Action = "switch") {
    if (!info.value || !form.value) return;
    if (action !== "switch" && dirty.value && !await confirmDiscardDirty("查看恢复方案")) return;
    await guard(async () => {
      if (action !== "switch") loadOriginal();
      invalidate();
      const input = {action, form: copyForm(form.value!), template:title.value, name:selectedName.value, revision:info.value!.revision};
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
           loadForm,loadOriginal,refresh,preview,invalidate,apply,save };
}
