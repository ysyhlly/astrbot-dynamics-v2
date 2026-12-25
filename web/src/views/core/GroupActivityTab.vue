<script setup lang="ts">
import { defineComponent, h, nextTick, onBeforeUnmount, ref, watch } from "vue";
import { apiGet, apiPost, offlineMockMode } from "@/api/client";
import {
  checkReview, type ReviewMode, type ReviewPage, type Snapshot,
  availableGroups, dueLabel, guides, memberCommands, reviewCommands, scopedWork,
  type GroupScope, type GroupWork,
} from "./activity";

const props = defineProps<{ apiPrefix: string }>();
const groups = ref<GroupScope[]>([]);
const selected = ref("");
const work = ref<GroupWork>();
const loading = ref("");
const error = ref("");
let request = 0;
let reviewTicket = 0;
const reviewRegion = ref<HTMLElement>();
const snapshots = ref<ReviewPage>();
const detail = ref<Snapshot>();
const reviewMessage = ref("");

function closeReview() {
  reviewTicket++;
  snapshots.value = undefined;
  detail.value = undefined;
  reviewMessage.value = "";
}

async function inspectBook(mode: ReviewMode, page = 1, target?: Pick<Snapshot, "id" | "version">) {
  const scope = work.value;
  closeReview();
  if (!scope || offlineMockMode.value) return;
  const ticket = reviewTicket;
  reviewMessage.value = "正在核对会话和权限…";
  try {
    const data = await apiPost<ReviewPage>(`${props.apiPrefix}/handbook/review`, {
      umo: scope.umo, persona_id: scope.persona_id, mode, page,
      id: target?.id, version: target?.version,
    });
    if (ticket !== reviewTicket || work.value !== scope) return;
    snapshots.value = checkReview(scope, data, mode, page, target);
    if (target) detail.value = data.items[0];
    reviewMessage.value = "";
    await nextTick();
    if (ticket === reviewTicket) reviewRegion.value?.focus();
  } catch {
    if (ticket === reviewTicket) reviewMessage.value = "无法审阅。请检查后台权限、群接管状态和资料版本后刷新。";
  }
}

async function load(refreshMatrix: boolean) {
  closeReview();
  const ticket = ++request;
  const prefix = props.apiPrefix;
  work.value = undefined;
  error.value = "";
  loading.value = refreshMatrix ? "正在读取群会话…" : "正在读取群资料与事务…";
  let readingMatrix = refreshMatrix;
  try {
    if (refreshMatrix) {
      const result = await apiGet<{ items: GroupScope[] }>(`${prefix}/matrix`);
      if (ticket !== request) return;
      groups.value = availableGroups(result.items);
      readingMatrix = false;
      if (!selected.value) selected.value = groups.value[0]?.umo ?? "";
    }
    const group = groups.value.find(row => row.umo === selected.value);
    if (!group) {
      selected.value = "";
      return;
    }
    loading.value = "正在读取群资料与事务…";
    const result = await apiGet<GroupWork>(`${prefix}/group-work`, { umo: group.umo });
    if (ticket === request) work.value = scopedWork(group, result);
  } catch {
    if (ticket !== request) return;
    if (readingMatrix) {
      groups.value = [];
      error.value = "无法读取群会话。请检查后台连接和访问权限后刷新。";
    } else {
      error.value = "无法读取本群摘要。请刷新并检查群接管状态和当前人格。";
    }
  } finally {
    if (ticket === request) loading.value = "";
  }
}

watch([() => props.apiPrefix, offlineMockMode], () => {
  groups.value = [];
  selected.value = "";
  void load(true);
}, { immediate: true });
onBeforeUnmount(() => { request++; closeReview(); });

const CopyCommand = defineComponent({
  props: { text: { type: String, required: true } },
  setup(input: { text: string }) {
    const message = ref("");
    let timeout: ReturnType<typeof setTimeout>;
    onBeforeUnmount(() => clearTimeout(timeout));
    async function copy() {
      clearTimeout(timeout);
      try {
        await navigator.clipboard.writeText(input.text);
        message.value = "已复制";
        timeout = setTimeout(() => { message.value = ""; }, 2400);
      } catch {
        message.value = "浏览器未允许复制，请手动复制";
      }
    }
    return () => h("span", { class: "copy-wrap" }, [
      h("button", {
        type: "button", class: "command", onClick: copy,
        "aria-label": "复制 " + input.text,
      }, [h("span", input.text), h("b", message.value === "已复制" ? message.value : "复制")]),
      h("span", { role: "status", class: message.value === "已复制" ? "feedback" : "" }, message.value),
      message.value && message.value !== "已复制" && h("input", {
        value: input.text, readonly: true, "aria-label": "手动复制指令",
        onFocus: (event: FocusEvent) => (event.target as HTMLInputElement).select(),
      }),
    ]);
  },
});
</script>

<template>
  <section class="activity" aria-label="群资料与事务">
    <header class="toolbar">
      <h2>群资料与事务</h2>
      <strong v-if="offlineMockMode" class="warning">演示数据</strong>
      <select v-if="groups.length" v-model="selected" aria-label="选择群会话"
        class="select" @change="load(false)">
        <option v-if="!selected" value="" disabled>请选择群会话</option>
        <option v-for="row in groups" :key="row.umo" :value="row.umo">
          {{ row.umo }}（{{ row.live ? "活跃会话" : "历史会话" }}）
        </option>
      </select>
      <button type="button" class="btn" @click="load(true)">刷新</button>
    </header>
    <p v-if="loading" role="status" class="notice">{{ loading }}</p>
    <p v-else-if="error" role="alert" class="notice">{{ error }}</p>
    <p v-else-if="!groups.length" class="notice">
      暂无可用群会话。请在会话管理中核对群接管设置，关闭观察模式后在群内发言，再刷新此页。私聊不显示。
    </p>
    <p v-else-if="!work" class="notice">原会话已不可用，请重新选择群会话。</p>
    <template v-else>
      <p class="context">
        <strong>群 {{ work.group_id }}</strong>　人格 {{ work.persona_id }}　北京时间
        <br>此页只读。点击指令复制，在对应群中以单行纯文本发送，请勿引用或转发。
      </p>

      <div class="columns">
        <section class="sheet">
          <header class="heading">
            <h3>群事务</h3>
            <span>显示 {{ work.affairs.items.length }} / {{ work.affairs.total }} 条</span>
          </header>
          <CopyCommand text="/群事务 列表" />
          <p v-if="work.affairs.total > work.affairs.items.length">在群内发送列表指令，按提示翻页查看其余事务。</p>
          <p v-if="!work.affairs.total" class="empty">还没有事务。用下方的创建指令发起活动或投票。</p>
          <article v-for="item in work.affairs.items" :key="item.id">
            <div class="heading">
              <span>#{{ item.id }}　{{ item.kind }}</span>
              <strong :class="{ current: item.status === '进行中' }">{{ item.status }}</strong>
            </div>
            <h4>{{ item.title }}</h4>
            <p>{{ dueLabel(item.due) }}</p>
            <template v-if="item.capacity">
              <div class="heading">
                <strong>已报 {{ item.count }} / {{ item.capacity }} 人</strong>
                <span :class="{ warning: item.waiting }">候补 {{ item.waiting }} 人</span>
              </div>
              <progress :value="item.count" :max="item.capacity" aria-label="报名名额使用情况" />
            </template>
            <template v-else-if="item.kind === '投票'">
              <strong>共 {{ item.count }} 票</strong>
              <div v-for="(votes, index) in item.votes" :key="index" class="vote">
                <span>{{ index + 1 }}. {{ item.options?.[index] || "未提供选项名" }}</span>
                <progress aria-hidden="true" :value="votes" :max="item.count || 1" />
                {{ votes }} 票
              </div>
              <p>投票示例选择第 1 项，每人一票。</p>
            </template>
            <p v-else>{{ item.count }} 人参与</p>
            <div class="commands">
              <CopyCommand v-for="cmd in memberCommands(item)" :key="cmd" :text="cmd" />
            </div>
          </article>
        </section>

        <section class="sheet">
          <header class="heading">
            <h3>已审核资料</h3>
            <strong class="current">有效 {{ work.handbook.active }} 条</strong>
          </header>
          <div class="review">
            <strong>待审核 {{ work.handbook.pending }} 条</strong>
            <span>待审及历史原文仅供后台管理员核对，请勿转发到群内。</span>
          </div>
          <div v-if="!offlineMockMode" class="commands">
            <button class="btn" type="button" @click="inspectBook('active')">全部有效资料</button>
            <button class="btn" type="button" @click="inspectBook('pending')">审阅投稿</button>
            <button class="btn" type="button" @click="inspectBook('history')">版本历史</button>
          </div>
          <p v-if="reviewMessage" role="status">{{ reviewMessage }}</p>
          <section v-if="snapshots" ref="reviewRegion" tabindex="-1" class="sheet" aria-label="资料审阅">
            <header class="heading">
              <strong>{{ snapshots.mode === 'active' ? '有效资料' : snapshots.mode === 'pending' ? '待审核投稿' : '历史快照 · 非现行依据' }}</strong>
              <button type="button" class="btn" @click="closeReview">关闭审阅</button>
            </header>
            <p v-if="!snapshots.items.length">本页暂无记录。</p>
            <article v-for="row in snapshots.items" :key="row.id + '-' + row.version">
              <p>#{{ row.id }} v{{ row.version }} · {{ row.kind }} · {{ row.action }} · {{ row.status }}</p>
              <h4>{{ row.title }}</h4>
              <p>{{ row.stamp }}　有效至 {{ row.expires_on }}</p>
              <template v-if="detail">
                <p>出处　{{ detail.source }}</p>
                <div class="body">{{ detail.body }}</div>
                <template v-if="snapshots.mode === 'pending'">
                  <p>请核实内容和出处。通过后全群可查。审核指令仅限当前会话与人格，10 分钟内有效，请完整发送。</p>
                  <p v-if="!reviewCommands(detail).length" class="warning">未取得审核范围确认码，请刷新后重新审阅。</p>
                  <CopyCommand v-for="cmd in reviewCommands(detail)" :key="cmd" :text="cmd" />
                </template>
              </template>
              <button v-else class="btn" type="button" @click="inspectBook(snapshots.mode, snapshots.page, row)">查看正文和出处</button>
            </article>
            <div class="commands">
              <button v-if="detail" class="btn" type="button" @click="inspectBook(snapshots.mode, snapshots.page)">返回列表</button>
              <template v-else>
                <button v-if="snapshots.page > 1" class="btn" type="button" @click="inspectBook(snapshots.mode, snapshots.page - 1)">上一页</button>
                第 {{ snapshots.page }} 页
                <button v-if="snapshots.more" class="btn" type="button" @click="inspectBook(snapshots.mode, snapshots.page + 1)">下一页</button>
              </template>
            </div>
          </section>
          <p>共 {{ work.handbook.total }} 条，已过期 {{ work.handbook.expired }} 条，已撤回
            {{ work.handbook.withdrawn }} 条，已驳回 {{ work.handbook.rejected }} 条。</p>
          <p>下方列出最近 20 条有效资料，有效期含当天。</p>
          <p v-if="!work.handbook.items.length" class="empty">尚无已审核的公开资料。成员可投稿，由管理员审核。</p>
          <article v-for="entry in work.handbook.items.filter(row => row.status === '已确认')" :key="entry.id">
            <div class="heading">
              <span>#{{ entry.id }}　{{ entry.kind }}　v{{ entry.version }}</span>
              <strong :class="{ current: entry.status === '已确认' }">{{ entry.status }}</strong>
            </div>
            <h4>{{ entry.title }}</h4>
            <p>有效期　{{ entry.expires_on }}</p>
            <div class="commands">
              <button v-if="!offlineMockMode" class="btn" type="button" @click="inspectBook('active', 1, entry)">查看详情和出处</button>
              <CopyCommand :text="'/群资料 查询 #' + entry.id" />
            </div>
          </article>
        </section>
      </div>
    </template>
    <section class="sheet guide">
      <h3>群内指令示例</h3>
      <p>复制后请替换示例内容、编号和版本。权限由群内指令处理程序核验。</p>
      <div class="roles">
        <section v-for="guide in guides" :key="guide.role">
          <h4>{{ guide.role }}</h4>
          <p>{{ guide.hint }}</p>
          <CopyCommand v-for="cmd in guide.commands" :key="cmd" :text="cmd" />
        </section>
      </div>
    </section>
  </section>
</template>

<style scoped>
.activity {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 16px;
  color: var(--ds-text);
  font: 14px/1.6 var(--ds-font);
  overflow-wrap: anywhere;
  font-variant-numeric: tabular-nums;
}
.activity :is(h2,h3,h4,p) { margin: 0; }
.activity h2 { font-size: 20px; margin-right: auto; }
.activity h3 { font-size: 17px; }
.activity h4 { font-size: 16px; }
.activity p, .heading { color: var(--ds-muted); }
.toolbar, .heading, .commands, .review {
  display: flex;
  align-items: center;
  gap: 8px 12px;
  flex-wrap: wrap;
}
.toolbar select { flex: 0 1 340px; min-width: 0; max-width: 100%; text-overflow: ellipsis; }
.toolbar :is(button,select) { min-height: 42px; }
.heading { justify-content: space-between; }
.heading h3, .context strong { color: var(--ds-text); }
.current { color: var(--ds-accent); }
.warning, .review { color: var(--ds-warning); }
.review { padding: 12px; border-radius: var(--ds-radius-sm); background: var(--ds-warning-soft); }
.review span { flex: 1 1 12em; }
.columns, .roles {
  display: grid;
  gap: 16px;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 360px), 1fr));
  align-items: start;
}
.roles { grid-template-columns: repeat(auto-fit, minmax(min(100%, 250px), 1fr)); }
.sheet, .notice {
  background: var(--ds-surface);
  border: 1px solid var(--ds-border);
  border-radius: var(--ds-radius-md);
  padding: clamp(14px, 2vw, 24px);
}
.sheet, .roles section, article {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 9px;
}
article, .roles section, .empty { margin-top: 6px; border-top: 1px solid var(--ds-border); padding-top: 16px; }
article h4 { line-height: 1.4; }
.body { white-space: pre-wrap; user-select: text; }
.vote { display: grid; grid-template-columns: minmax(0, 1fr) minmax(40px, 1fr) auto; gap: 12px; align-items: center; }
progress { width: 100%; min-width: 0; height: 10px; accent-color: var(--ds-accent); }
.activity :deep(.copy-wrap) { display: grid; min-width: 0; justify-items: start; }
.activity :deep(.command) {
  display: flex;
  align-items: center;
  gap: 12px;
  background: var(--ds-accent-soft);
  color: var(--ds-accent);
  border: 1px solid transparent;
  border-radius: var(--ds-radius-sm);
  padding: 7px 10px;
  font: 13px/1.55 var(--ds-font);
  min-height: 40px;
  max-width: 100%;
  text-align: left;
  white-space: normal;
  overflow-wrap: anywhere;
  cursor: pointer;
}
.activity :deep(.command b) { white-space: nowrap; }
.activity :deep(.command:hover) { border-color: currentColor; }
.activity :deep(.feedback) { position: absolute; clip-path: inset(50%); }
.activity :deep(input) { width: 100%; min-width: 0; }
.activity :deep(:focus-visible) { outline: 2px solid var(--ds-accent); outline-offset: 2px; }
@media (max-width: 540px) {
  .toolbar select { order: 3; flex-basis: 100%; }
  .activity :deep(.command) { min-height: 44px; }
}
</style>
