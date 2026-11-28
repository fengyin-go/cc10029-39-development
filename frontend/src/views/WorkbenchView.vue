<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
          <th>详情</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button
              v-for="action in meta.actions"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="startAction(action, row)"
            >
              {{ action }}
            </button>
          </td>
          <td>
            <button
              class="link"
              type="button"
              :data-testid="`detail-${row.id}`"
              @click="openDetail(row)"
            >
              查看
            </button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 3" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table>

    <div v-if="preview" class="modal-backdrop" data-testid="detail-modal" @click.self="preview = null">
      <section class="modal detail-modal">
        <h3>{{ meta.entity }}详情</h3>
        <dl class="detail-grid">
          <template v-for="column in meta.fields" :key="column">
            <dt>{{ column }}</dt>
            <dd>{{ preview[column] ?? '—' }}</dd>
          </template>
          <dt>当前状态</dt>
          <dd>{{ preview.status }}</dd>
        </dl>
        <div class="page-actions">
          <button class="btn" type="button" @click="preview = null">关闭</button>
        </div>
      </section>
    </div>

    <div v-if="pendingAction" class="modal-backdrop" data-testid="action-modal" @click.self="pendingAction = null">
      <form class="modal" @submit.prevent="confirmAction">
        <h3>{{ pendingAction.action }}</h3>
        <p class="page-desc">为{{ meta.entity }} #{{ pendingAction.row.id }} 填写本次办理信息。</p>
        <label v-for="field in pendingAction.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="pendingAction.values[field]" :data-testid="`action-input-${field}`" :placeholder="`请填写${field}`" />
        </label>
        <div v-if="pendingAction.hint" class="action-hint">{{ pendingAction.hint }}</div>
        <div class="page-actions">
          <button class="btn" type="button" @click="pendingAction = null">取消</button>
          <button class="btn primary" data-testid="submit-action" type="submit" :disabled="acting">
            {{ acting ? '提交中…' : '确认执行' }}
          </button>
        </div>
      </form>
    </div>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in createFields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`" required />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  createEntry,
  downloadEntries,
  listEntries,
  loadEntry,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import type { EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = (meta.createFields ?? meta.fields).slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})
const preview = ref<EntryRow | null>(null)
const pendingAction = ref<{
  action: string
  row: EntryRow
  fields: string[]
  values: Record<string, string>
  hint: string
} | null>(null)
const acting = ref(false)

const TRANSFER_FIELDS = ['课程', '目标课程组', '订购学期', '接续人']
const createFields = computed(() => meta.createFields ?? meta.fields)
const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((row) => row.status === meta.statuses[1]).length },
  {
    label: meta.metrics[2],
    value: rows.value.filter((row) => row.status === meta.statuses[meta.statuses.length - 1]).length,
  },
])
const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)

function resetFilters() {
  filters.value = {}
  void reload()
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

function openCreate() {
  createValues.value = Object.fromEntries(createFields.value.map((field) => [field, '']))
  errorMessage.value = ''
  showCreate.value = true
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally {
    creating.value = false
  }
}

function startAction(action: string, row: EntryRow) {
  const fields = [...(meta.actionInputs?.[action] ?? [])]
  if (meta.key === 'course_group' && action === '课程调组') {
    fields.splice(0, fields.length, ...TRANSFER_FIELDS)
  }
  if (!fields.length) {
    void runAction(action, row)
    return
  }
  preview.value = null
  pendingAction.value = {
    action,
    row,
    fields,
    values: Object.fromEntries(fields.map((field) => [field, ''])),
    hint: actionHint(action),
  }
}

function actionHint(action: string): string {
  if (action === '课程调组') {
    return '调组后：已受理订单保持原编号，只转移跟单责任；尚未下单的课程由新组接续办理。'
  }
  if (action === '恢复批次') {
    return '恢复时已受理课程沿用原订单编号，未受理课程显示接续人与未完成原因。'
  }
  if (action === '发起整组订购') {
    return '尚在重选的课程不会产生订单，也不占用同组其他课程的办理资格。'
  }
  return ''
}

async function confirmAction() {
  if (!pendingAction.value) return
  acting.value = true
  errorMessage.value = ''
  try {
    const { action, row, values } = pendingAction.value
    const result = await applyAction(meta.key, Number(row.id), action, values)
    if (!result.ok) throw new Error(result.message)
    pendingAction.value = null
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  } finally {
    acting.value = false
  }
}

async function runAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  try {
    const result = await applyAction(meta.key, Number(row.id), action)
    if (!result.ok) throw new Error(result.message)
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  }
}

async function openDetail(row: EntryRow) {
  errorMessage.value = ''
  try {
    preview.value = await loadEntry(meta.key, Number(row.id))
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '详情读取失败'
  }
}

async function reload() {
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

onMounted(reload)
</script>
