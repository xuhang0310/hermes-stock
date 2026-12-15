<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { api } from '../api'
import DataTable from './DataTable.vue'
import PositionSyncWizard from './PositionSyncWizard.vue'
import type {
  BrokerPreset,
  PositionAccount,
  PositionItem,
  PositionSummary,
  PositionSymbolValidation,
  PositionTrade
} from '../types'
import { beijingFromDb } from '../utils/datetime'

const props = defineProps<{ positions: PositionItem[] }>()
const emit = defineEmits<{
  refresh: []
  refreshPositions: []
  positionCorrected: [position: PositionItem]
  openAgent: [accountId: number | null]
  openChart: [position: PositionItem]
}>()

const accounts = ref<PositionAccount[]>([])
const brokers = ref<BrokerPreset[]>([])
const summary = ref<PositionSummary | null>(null)
const selectedAccountId = ref<number | null>(null)
const message = ref('')
const activeTab = ref<'positions' | 'trades'>('positions')
const trades = ref<PositionTrade[]>([])
const tradesLoading = ref(false)
const priceSyncing = ref(false)

const accountModalOpen = ref(false)
const fundModalOpen = ref(false)
const tradeModalOpen = ref(false)
const tradeSaving = ref(false)
const correctionModalOpen = ref(false)
const correctionSaving = ref(false)
const correctionPositionId = ref<number | null>(null)
const correctionValidation = ref<PositionSymbolValidation | null>(null)
const syncWizardOpen = ref(false)
// 交易记录默认只列真实成交；截图导入时顺带生成的记录要勾选才显示
const showImportTrades = ref(false)
const correctionOriginal = ref<{
  symbol: string
  name: string
  position_quantity: number
  cost_price: number
} | null>(null)
const editingAccountId = ref<number | null>(null)
const accountForm = reactive({ broker_code: 'manual', account_name: '', account_no_masked: '', is_default: false })
const fundForm = reactive({ account_id: 0, account_label: '', available_cash: null as number | null, holding_market_value: 0 })
const tradeForm = reactive({
  receipt: false,
  original: null as PositionTrade | null,
  symbol: '',
  name: '',
  action: 'buy' as 'buy' | 'sell',
  mode: 'row' as 'row' | 'add',
  quantity: null as number | null,
  price: null as number | null,
  fees: null as number | null,
  executed_at: '',
  account_id: null as number | null,
  latest_price: 0,
  current_quantity: 0
})
const correctionForm = reactive({
  symbol: '',
  name: '',
  position_quantity: 0,
  cost_price: 0
})
const tradeTitle = computed(() => {
  if (tradeForm.receipt) return tradeForm.original ? '更正成交回报' : '补录成交回报'
  const act = tradeForm.action === 'buy' ? '买入' : '卖出'
  const subj = tradeForm.name || tradeForm.symbol
  return subj ? `${act} · ${subj}` : act
})
const tradeEstimate = computed(() => {
  const qty = tradeForm.quantity || 0
  const p = tradeForm.price || tradeForm.latest_price || 0
  return qty * p + (tradeForm.action === 'buy' ? 1 : -1) * (tradeForm.fees || 0)
})

const selectedAccount = computed(() => accounts.value.find((a) => a.id === selectedAccountId.value) || null)
// “全部账户”标签固定显示所有账户合计；summary 跟随当前选中的账户，不能拿来当合计
const allAccountsTotal = computed(() =>
  accounts.value.reduce((sum, a) => sum + Number(a.total_asset ?? a.holding_market_value ?? 0), 0)
)
const tradeAccountCash = computed(() => accounts.value.find((a) => a.id === tradeForm.account_id)?.available_cash ?? null)
const searchQuery = ref('')
const filteredPositions = computed(() => {
  const base =
    selectedAccountId.value === null ? props.positions : props.positions.filter((p) => p.account_id === selectedAccountId.value)
  const needle = searchQuery.value.trim().toLowerCase()
  if (!needle) return base
  return base.filter((p) =>
    [p.symbol, p.name, p.broker_name, p.account_name].some((v) => String(v || '').toLowerCase().includes(needle))
  )
})
const searchEmpty = computed(() => Boolean(searchQuery.value.trim()) && displayedPositions.value.length === 0)
type PositionSortKey = 'market_value' | 'position_quantity' | 'floating_pnl' | 'floating_pnl_pct'
type PositionSortDirection = 'asc' | 'desc'

const positionSortKey = ref<PositionSortKey | null>(null)
const positionSortDirection = ref<PositionSortDirection>('desc')
const positionSortOptions: Array<{ key: PositionSortKey; label: string }> = [
  { key: 'market_value', label: '市值' },
  { key: 'position_quantity', label: '持仓' },
  { key: 'floating_pnl', label: '浮盈' },
  { key: 'floating_pnl_pct', label: '盈亏率' }
]

function positionSortValue(position: PositionItem, key: PositionSortKey) {
  const value = key === 'position_quantity'
    ? position.position_quantity ?? position.quantity
    : position[key]
  if (value === null || value === undefined || Number.isNaN(Number(value))) return null
  return Number(value)
}

function togglePositionSort(key: PositionSortKey) {
  if (positionSortKey.value === key) {
    positionSortDirection.value = positionSortDirection.value === 'desc' ? 'asc' : 'desc'
    return
  }
  positionSortKey.value = key
  positionSortDirection.value = 'desc'
}

const displayedPositions = computed(() => {
  const key = positionSortKey.value
  if (!key) return filteredPositions.value
  const direction = positionSortDirection.value === 'desc' ? -1 : 1
  return filteredPositions.value
    .map((position, originalIndex) => ({ position, originalIndex }))
    .sort((left, right) => {
      const leftValue = positionSortValue(left.position, key)
      const rightValue = positionSortValue(right.position, key)
      if (leftValue === null && rightValue === null) return left.originalIndex - right.originalIndex
      if (leftValue === null) return 1
      if (rightValue === null) return -1
      const result = (leftValue - rightValue) * direction
      return result || left.originalIndex - right.originalIndex
    })
    .map((item) => item.position)
})

type PositionColumnKey =
  | 'broker_name'
  | 'symbol'
  | 'name'
  | 'position_quantity'
  | 'available_quantity'
  | 'cost_price'
  | 'latest_price'
  | 'market_value'
  | 'floating_pnl'
  | 'floating_pnl_pct'
  | 'stop_price'
  | 'status'

type PositionTableColumn = {
  key: PositionColumnKey
  label: string
}

const allPositionColumnDefaults: PositionColumnKey[] = [
  'broker_name',
  'symbol',
  'name',
  'position_quantity',
  'latest_price',
  'cost_price',
  'market_value',
  'floating_pnl',
  'floating_pnl_pct',
  'status'
]
const accountPositionColumnDefaults: PositionColumnKey[] = [
  'symbol',
  'name',
  'position_quantity',
  'available_quantity',
  'latest_price',
  'cost_price',
  'market_value',
  'floating_pnl',
  'floating_pnl_pct',
  'stop_price'
]
const positionColumnLabels: Record<PositionColumnKey, string> = {
  broker_name: '账户',
  symbol: '标的',
  name: '名称',
  position_quantity: '持仓',
  available_quantity: '可用',
  latest_price: '现价',
  cost_price: '成本',
  market_value: '市值',
  floating_pnl: '浮盈',
  floating_pnl_pct: '盈亏率',
  stop_price: '止损',
  status: '状态'
}
const positionColumnStorageKey = 'sixrabbits:positions:column-order:v1'

function normalizePositionColumnOrder(value: unknown, defaults: PositionColumnKey[]) {
  const allowed = new Set(defaults)
  const stored = Array.isArray(value)
    ? value.filter((item): item is PositionColumnKey => typeof item === 'string' && allowed.has(item as PositionColumnKey))
    : []
  return [...new Set(stored), ...defaults.filter((item) => !stored.includes(item))]
}

function loadPositionColumnOrders() {
  try {
    const stored = JSON.parse(window.localStorage.getItem(positionColumnStorageKey) || '{}') as {
      all?: PositionColumnKey[]
      account?: PositionColumnKey[]
    }
    return {
      all: normalizePositionColumnOrder(stored.all, allPositionColumnDefaults),
      account: normalizePositionColumnOrder(stored.account, accountPositionColumnDefaults)
    }
  } catch {
    return {
      all: [...allPositionColumnDefaults],
      account: [...accountPositionColumnDefaults]
    }
  }
}

const initialPositionColumnOrders = loadPositionColumnOrders()
const allPositionColumnOrder = ref<PositionColumnKey[]>(initialPositionColumnOrders.all)
const accountPositionColumnOrder = ref<PositionColumnKey[]>(initialPositionColumnOrders.account)

watch(
  [allPositionColumnOrder, accountPositionColumnOrder],
  () => {
    try {
      window.localStorage.setItem(
        positionColumnStorageKey,
        JSON.stringify({
          all: allPositionColumnOrder.value,
          account: accountPositionColumnOrder.value
        })
      )
    } catch {
      // Column order remains active in memory when browser storage is unavailable.
    }
  },
  { deep: true }
)

// 金额、价格、盈亏率一律固定两位小数（¥1,152,708.00 而不是 ¥1,152,708）；股数用 digits=0
function fmtMoney(v: number | null | undefined) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—'
  return `¥${fmtNum(v, 2)}`
}
function fmtNum(v: number | null | undefined, digits = 0) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '-'
  return Number(v).toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })
}
function fmtPct(v: number | null | undefined) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '-'
  return `${fmtNum(v, 2)}%`
}
function pnlClass(v: number | null | undefined) {
  if (v === null || v === undefined) return ''
  return v > 0 ? 'pnl-up' : v < 0 ? 'pnl-down' : ''
}
function pnlSpan(v: number | null | undefined, text: string) {
  const cls = pnlClass(v)
  return cls ? `<span class="${cls}">${text}</span>` : text
}

const fundCards = computed(() => {
  const a = selectedAccount.value
  const s = summary.value
  const src = a
    ? {
        total_asset: a.total_asset,
        available_cash: a.available_cash,
        holding_market_value: a.holding_market_value,
        total_pnl: a.total_pnl,
        day_pnl: a.day_pnl,
        day_pnl_estimated: a.day_pnl_estimated,
        holding_count: a.holding_count
      }
    : s
  if (!src) return []
  return [
    { label: '总资产', value: fmtMoney(src.total_asset), cls: '' },
    { label: '可用资金', value: fmtMoney(src.available_cash), cls: '' },
    { label: '持仓市值', value: fmtMoney(src.holding_market_value), cls: '' },
    { label: '累计浮盈', value: fmtMoney(src.total_pnl), cls: pnlClass(src.total_pnl) },
    { label: src.day_pnl_estimated ? '当日盈亏（估算）' : '当日盈亏', value: fmtMoney(src.day_pnl), cls: pnlClass(src.day_pnl) },
    { label: '持仓数', value: fmtNum(src.holding_count), cls: '' }
  ]
})

const tableColumnDefinitions = computed<PositionTableColumn[]>(() => {
  const order = selectedAccountId.value === null
    ? allPositionColumnOrder.value
    : accountPositionColumnOrder.value
  return order.map((key) => ({ key, label: positionColumnLabels[key] }))
})

const tableColumns = computed(() => [
  ...tableColumnDefinitions.value.map((column) => column.label),
  '操作'
])

function escapeTableText(text: string) {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;')
}

function xueqiuAnchor(position: PositionItem, text: string, kind: 'symbol' | 'name') {
  const [code, exch] = position.symbol.split('.')
  const safeText = escapeTableText(text)
  if (!code || !exch) return safeText
  return `<a class="wb-symbol-link wb-symbol-link--${kind}" href="https://xueqiu.com/S/${exch}${code}" target="_blank" rel="noopener" title="进入雪球社区核对价格">${safeText}</a>`
}

function positionColumnValue(position: PositionItem, key: PositionColumnKey) {
  if (key === 'broker_name') return position.broker_name
    ? `<span class="wb-broker-label">${escapeTableText(position.broker_name)}</span>`
    : '—'
  if (key === 'symbol') return xueqiuAnchor(position, position.symbol, 'symbol')
  if (key === 'name') return position.name ? xueqiuAnchor(position, position.name, 'name') : '—'
  if (key === 'position_quantity') return fmtNum(position.position_quantity ?? position.quantity)
  if (key === 'available_quantity') return fmtNum(position.available_quantity)
  if (key === 'latest_price') return fmtNum(position.latest_price, 2)
  if (key === 'cost_price') return fmtNum(position.cost_price, 2)
  if (key === 'market_value') return fmtNum(position.market_value, 2)
  if (key === 'floating_pnl') return pnlSpan(position.floating_pnl, fmtNum(position.floating_pnl, 2))
  if (key === 'floating_pnl_pct') return pnlSpan(position.floating_pnl_pct, fmtPct(position.floating_pnl_pct))
  if (key === 'stop_price') return fmtNum(position.stop_price, 2)
  return position.status === 'open' ? '持有' : position.status === 'closed' ? '已清仓' : position.status
}

function reorderPositionColumns(fromIndex: number, toIndex: number) {
  const target = selectedAccountId.value === null
    ? allPositionColumnOrder
    : accountPositionColumnOrder
  if (fromIndex < 0 || toIndex < 0 || fromIndex >= target.value.length || toIndex >= target.value.length) {
    return
  }
  const next = [...target.value]
  const [moved] = next.splice(fromIndex, 1)
  next.splice(toIndex, 0, moved)
  target.value = next
}

const tableRows = computed(() =>
  displayedPositions.value.map((position) => {
    const actions = `<button class="wb-trade-btn chart" data-action="chart">K线</button><button class="wb-trade-btn edit" data-action="edit">编辑</button><button class="wb-trade-btn buy" data-action="buy">买入</button><button class="wb-trade-btn sell" data-action="sell">卖出</button><button class="wb-trade-btn delete" data-action="delete">删除</button>`
    return [
      ...tableColumnDefinitions.value.map((column) => positionColumnValue(position, column.key)),
      actions
    ]
  })
)

function tradeActionText(action: PositionTrade['action']) {
  if (action === 'buy' || action === 'add') return '买入'
  if (action === 'sell' || action === 'reduce') return '卖出'
  return '平仓'
}
function tradeActionLabel(action: PositionTrade['action']) {
  if (action === 'buy' || action === 'add') return '<span class="trade-dir buy">买入</span>'
  if (action === 'sell' || action === 'reduce') return '<span class="trade-dir sell">卖出</span>'
  return '<span class="trade-dir close">平仓</span>'
}
const TRADE_SOURCE_LABELS: Record<string, string> = {
  manual: '手动记录',
  screenshot_sync: '持仓同步时补记',
  screenshot_import: '截图导入（非成交）',
  ai_ocr: 'Agent 录入'
}
function tradeSourceLabel(source: string | null) {
  if (source === 'manual_receipt') return '补录回报'
  return source ? TRADE_SOURCE_LABELS[source] || source : '-'
}
const tradeColumns = ['成交时间', '标的', '名称', '方向', '数量', '价格', '金额', '费用', '来源', '操作']
const tradeRows = computed(() =>
  trades.value.map((t) => [
    beijingFromDb(t.executed_at || t.created_at),
    t.symbol,
    t.name || '-',
    tradeActionLabel(t.action),
    fmtNum(t.quantity),
    fmtNum(t.price, 2),
    fmtNum(t.amount, 2),
    t.fees == null ? '待核' : fmtNum(t.fees, 2),
    tradeSourceLabel(t.source_type),
    (t.source_type === 'screenshot_import' ? '' : '<button class="wb-trade-btn" data-action="edit-receipt">更正</button>') +
      '<button class="wb-trade-btn delete" data-action="delete-trade">删除</button>'
  ])
)

async function loadAccounts() {
  accounts.value = await api.positionAccounts()
  summary.value = await api.positionsSummary(selectedAccountId.value)
}
function selectAccount(id: number | null) {
  selectedAccountId.value = id
  void api.positionsSummary(id).then((s) => (summary.value = s))
  if (activeTab.value === 'trades') void loadTrades()
}

async function syncPositionPrices() {
  if (priceSyncing.value) return
  priceSyncing.value = true
  message.value = ''
  try {
    const result = await api.syncPositionPrices()
    message.value = result.message
    if (result.skipped) {
      // 已有同步在跑，结果几秒后落库，延迟刷新一次即可
      window.setTimeout(() => {
        emit('refreshPositions')
        void loadAccounts()
      }, 3000)
    } else {
      emit('refreshPositions')
      await loadAccounts()
    }
  } catch (error) {
    message.value = `价格更新失败：${error instanceof Error ? error.message : String(error)}`
  } finally {
    priceSyncing.value = false
  }
}

async function onPositionsSynced() {
  await loadAccounts()
  emit('refreshPositions')
  if (activeTab.value === 'trades') await loadTrades()
}

function openNewAccount() {
  editingAccountId.value = null
  Object.assign(accountForm, { broker_code: brokers.value[0]?.code || 'manual', account_name: '', account_no_masked: '', is_default: false })
  message.value = ''
  accountModalOpen.value = true
}
function editAccount(a: PositionAccount) {
  editingAccountId.value = a.id
  Object.assign(accountForm, {
    broker_code: a.broker_code || 'manual',
    account_name: a.account_name || '',
    account_no_masked: a.account_no_masked || '',
    is_default: a.is_default
  })
  message.value = ''
  accountModalOpen.value = true
}
async function saveAccount() {
  message.value = ''
  try {
    if (editingAccountId.value) {
      await api.updatePositionAccount(editingAccountId.value, {
        account_name: accountForm.account_name || null,
        account_no_masked: accountForm.account_no_masked || null,
        is_default: accountForm.is_default
      })
    } else {
      const broker = brokers.value.find((b) => b.code === accountForm.broker_code)
      await api.createPositionAccount({
        broker_code: accountForm.broker_code,
        broker_name: broker?.name,
        account_name: accountForm.account_name || null,
        account_no_masked: accountForm.account_no_masked || null,
        is_default: accountForm.is_default
      })
    }
    accountModalOpen.value = false
    await loadAccounts()
  } catch (error) {
    message.value = `保存失败：${error instanceof Error ? error.message : String(error)}`
  }
}
async function archiveAccount(a: PositionAccount) {
  await api.updatePositionAccount(a.id, { status: 'archived' })
  if (selectedAccountId.value === a.id) selectedAccountId.value = null
  await loadAccounts()
}
async function setDefault(a: PositionAccount) {
  await api.updatePositionAccount(a.id, { is_default: true })
  await loadAccounts()
}

function openFund(a: PositionAccount) {
  fundForm.account_id = a.id
  fundForm.account_label = a.broker_name + (a.account_name ? ` · ${a.account_name}` : '')
  fundForm.available_cash = a.available_cash
  fundForm.holding_market_value = a.holding_market_value || 0
  message.value = ''
  fundModalOpen.value = true
}
// 预览总资产 = 可用现金 + 持仓市值（可用现金是用户维护的输入，总资产系统算）
const previewTotal = computed(() =>
  fundForm.available_cash === null ? null : Number(fundForm.available_cash) + fundForm.holding_market_value
)
async function saveFund() {
  message.value = ''
  try {
    await api.updateAccountFunds(fundForm.account_id, fundForm.available_cash)
    fundModalOpen.value = false
    await loadAccounts()
    emit('refreshPositions')
  } catch (error) {
    message.value = `保存失败：${error instanceof Error ? error.message : String(error)}`
  }
}

function onCellClick(rowIndex: number, cellIndex: number, target: HTMLElement) {
  const actionCol = tableColumns.value.length - 1
  if (cellIndex !== actionCol) return
  const pos = displayedPositions.value[rowIndex]
  if (!pos) return
  const action = target.getAttribute('data-action')
  if (action === 'chart') {
    emit('openChart', pos)
  } else if (action === 'edit') {
    openCorrectionModal(pos)
  } else if (action === 'buy') {
    openTradeModal(pos, 'buy')
  } else if (action === 'sell') {
    openTradeModal(pos, 'sell')
  } else if (action === 'delete') {
    void confirmDelete(pos)
  }
}

function openCorrectionModal(pos: PositionItem) {
  correctionPositionId.value = pos.id
  const original = {
    symbol: pos.symbol,
    name: pos.name || '',
    position_quantity: Number(pos.position_quantity ?? pos.quantity ?? 0),
    cost_price: Number(pos.cost_price ?? 0)
  }
  Object.assign(correctionForm, original)
  correctionOriginal.value = original
  correctionValidation.value = null
  message.value = ''
  correctionModalOpen.value = true
}

function markCorrectionSymbolEdited() {
  correctionValidation.value = null
}

async function validateCorrectionSymbol(applyCanonicalName = true) {
  if (!correctionForm.symbol.trim()) {
    message.value = '请输入股票代码'
    return false
  }
  message.value = ''
  try {
    const validation = await api.validatePositionAgentSymbol({
      symbol: correctionForm.symbol.trim(),
      name: correctionForm.name.trim() || null
    })
    correctionValidation.value = validation
    if (validation.valid) {
      correctionForm.symbol = validation.normalized_symbol
      if (applyCanonicalName && validation.canonical_name) {
        correctionForm.name = validation.canonical_name
      }
    }
    return validation.valid
  } catch (error) {
    message.value = `校验失败：${error instanceof Error ? error.message : String(error)}`
    return false
  }
}

async function savePositionCorrection() {
  if (!correctionPositionId.value) return
  if (!correctionForm.name.trim()) {
    message.value = '请输入股票名称'
    return
  }
  if (!Number.isFinite(correctionForm.position_quantity) || correctionForm.position_quantity < 0) {
    message.value = '持仓数量必须大于等于 0'
    return
  }
  if (!Number.isFinite(correctionForm.cost_price) || correctionForm.cost_price < 0) {
    message.value = '成本价必须大于等于 0'
    return
  }
  correctionSaving.value = true
  message.value = ''
  try {
    const validation = await api.validatePositionAgentSymbol({
      symbol: correctionForm.symbol.trim(),
      name: correctionForm.name.trim()
    })
    correctionValidation.value = validation
    const sameExistingSymbol =
      validation.normalized_symbol === correctionOriginal.value?.symbol &&
      validation.status === 'catalog_unavailable'
    if (!validation.valid && !sameExistingSymbol) {
      message.value = validation.message || '股票代码校验失败'
      return
    }

    const normalizedSymbol = validation.normalized_symbol || correctionForm.symbol.trim().toUpperCase()
    correctionForm.symbol = normalizedSymbol
    const original = correctionOriginal.value
    const unchanged =
      original &&
      normalizedSymbol === original.symbol &&
      correctionForm.name.trim() === original.name &&
      Number(correctionForm.position_quantity) === original.position_quantity &&
      Number(correctionForm.cost_price) === original.cost_price
    if (unchanged) {
      message.value = '没有检测到修改，请先更改需要纠正的内容'
      return
    }

    const corrected = await api.correctPosition(correctionPositionId.value, {
      symbol: normalizedSymbol,
      name: correctionForm.name.trim(),
      position_quantity: correctionForm.position_quantity,
      cost_price: correctionForm.cost_price
    })
    emit('positionCorrected', corrected)
    correctionModalOpen.value = false
    await loadAccounts()
    emit('refreshPositions')
  } catch (error) {
    message.value = `纠正失败：${error instanceof Error ? error.message : String(error)}`
  } finally {
    correctionSaving.value = false
  }
}

async function confirmDelete(pos: PositionItem) {
  const label = `${pos.name || pos.symbol}（${pos.symbol}）`
  if (!window.confirm(`确定物理删除 ${label} 的持仓记录及全部历史快照吗？\n此操作不可逆，卖出请用"卖出"按钮。`)) {
    return
  }
  message.value = ''
  try {
    await api.deletePosition(pos.symbol, pos.account_id)
    await loadAccounts()
    emit('refreshPositions')
  } catch (error) {
    message.value = `删除失败：${error instanceof Error ? error.message : String(error)}`
  }
}

async function loadTrades() {
  tradesLoading.value = true
  try {
    trades.value = await api.positionTrades({
      account_id: selectedAccountId.value,
      limit: 200,
      include_imports: showImportTrades.value
    })
  } catch {
    trades.value = []
  } finally {
    tradesLoading.value = false
  }
}
function switchTab(tab: 'positions' | 'trades') {
  activeTab.value = tab
  if (tab === 'trades') void loadTrades()
}
async function confirmDeleteTrade(trade: PositionTrade) {
  if (!window.confirm(`确定删除该笔交易流水吗？\n${trade.symbol} ${tradeActionText(trade.action)} ${fmtNum(trade.quantity)}股\n（仅删流水，不影响持仓和可用资金）`)) {
    return
  }
  message.value = ''
  try {
    await api.deletePositionTrade(trade.id)
    await loadTrades()
    emit('refreshPositions')
  } catch (error) {
    message.value = `删除失败：${error instanceof Error ? error.message : String(error)}`
  }
}
function onTradeCellClick(rowIndex: number, cellIndex: number, target: HTMLElement) {
  const actionCol = tradeColumns.length - 1
  if (cellIndex !== actionCol) return
  const action = target.getAttribute('data-action')
  if (action === 'edit-receipt' && trades.value[rowIndex]) openReceipt(trades.value[rowIndex])
  if (action === 'delete-trade') {
    const trade = trades.value[rowIndex]
    if (trade) void confirmDeleteTrade(trade)
  }
}

function openTradeModal(pos: PositionItem | null, action: 'buy' | 'sell', mode: 'row' | 'add' = 'row') {
  tradeForm.receipt = false
  tradeForm.original = null
  tradeForm.mode = mode
  tradeForm.action = action
  tradeForm.quantity = null
  tradeForm.fees = null
  tradeForm.executed_at = ''
  // 行内买卖：回显该持仓归属的账户；"全部持仓"页或未挂账户时回退当前选中的账户 tab
  tradeForm.account_id = pos?.account_id ?? selectedAccountId.value
  message.value = ''
  if (mode === 'add') {
    // 总买入入口：symbol/name 留空由用户填，价格不强预填
    tradeForm.symbol = ''
    tradeForm.name = ''
    tradeForm.price = null
    tradeForm.latest_price = 0
    tradeForm.current_quantity = 0
  } else {
    tradeForm.symbol = pos!.symbol
    tradeForm.name = pos!.name || pos!.symbol
    tradeForm.price = pos!.latest_price ?? pos!.cost_price ?? null
    tradeForm.latest_price = pos!.latest_price ?? 0
    tradeForm.current_quantity = pos!.position_quantity ?? pos!.quantity ?? 0
  }
  tradeModalOpen.value = true
}

function openReceipt(original?: PositionTrade) {
  openTradeModal(null, 'buy', 'add')
  tradeForm.receipt = true
  if (!original) return
  tradeForm.original = original
  tradeForm.account_id = original.account_id
  tradeForm.symbol = original.symbol
  tradeForm.action = ['buy', 'add'].includes(original.action) ? 'buy' : 'sell'
  tradeForm.quantity = original.quantity
  tradeForm.price = original.price
  tradeForm.fees = original.fees ?? null
  const at = new Date(original.executed_at || original.created_at)
  if (Number.isFinite(at.getTime())) {
    tradeForm.executed_at = new Date(at.getTime() + 8 * 3600000).toISOString().slice(0, 19)
  }
}

async function submitTrade() {
  if (tradeForm.mode === 'add' && !tradeForm.symbol.trim()) {
    message.value = '请输入股票代码'
    return
  }
  if (!tradeForm.quantity || tradeForm.quantity <= 0) {
    message.value = '请输入数量'
    return
  }
  if (!tradeForm.receipt && tradeForm.action === 'sell' && tradeForm.quantity > tradeForm.current_quantity) {
    message.value = `卖出数量不能超过当前持仓 ${fmtNum(tradeForm.current_quantity)} 股`
    return
  }
  // add 模式（总买入入口）价格必填；行内加仓价格可选（不填走最新价兜底）
  if (tradeForm.mode === 'add' && (!tradeForm.price || tradeForm.price <= 0)) {
    message.value = '请输入成交价格'
    return
  }
  if (!tradeForm.account_id) {
    message.value = '请选择证券账户'
    return
  }
  if (tradeForm.receipt && !tradeForm.executed_at) {
    message.value = '补录或更正时请填写实际成交时间'
    return
  }
  tradeSaving.value = true
  message.value = ''
  try {
    const price = tradeForm.price || undefined
    if (tradeForm.receipt && price) {
      const prior = tradeForm.original
      const result = await api.recordPositionReceipt({
        trade_id: prior?.id,
        symbol: tradeForm.symbol.trim().toUpperCase(),
        account_id: tradeForm.account_id,
        action: prior && (['buy', 'add'].includes(prior.action) === (tradeForm.action === 'buy'))
          ? prior.action : tradeForm.action,
        quantity: tradeForm.quantity, price,
        fees: typeof tradeForm.fees === 'number' ? tradeForm.fees : undefined,
        executed_at: tradeForm.executed_at
      })
      message.value = result.already_recorded ? '已有相同回报，未重复登记' : '已保存回报，持仓和现金未变动'
    } else await api.addPosition({
      symbol: tradeForm.symbol.trim().toUpperCase(),
      name: tradeForm.name || undefined,
      position_quantity: tradeForm.quantity,
      // 买入价同时是新增部分的成本；卖出价只是成交价（回款按它算），不能写进成本
      cost_price: tradeForm.action === 'buy' ? price : undefined,
      execution_price: price,
      fees: typeof tradeForm.fees === 'number' ? tradeForm.fees : undefined,
      executed_at: tradeForm.executed_at || undefined,
      action: tradeForm.action,
      account_id: tradeForm.account_id
    })
    tradeModalOpen.value = false
    await loadAccounts()
    emit('refreshPositions')
    if (activeTab.value === 'trades') await loadTrades()
  } catch (error) {
    message.value = `操作失败：${error instanceof Error ? error.message : String(error)}`
  } finally {
    tradeSaving.value = false
  }
}

onMounted(async () => {
  brokers.value = await api.positionBrokers()
  await loadAccounts()
  await loadTrades()
})

</script>

<template>
  <section class="positions-workbench">
    <div class="account-tabs">
      <button type="button" :class="{ active: selectedAccountId === null }" @click="selectAccount(null)">
        <span class="acct-name">全部账户</span>
        <span class="acct-sub">{{ accounts.length ? fmtMoney(allAccountsTotal) : '' }}</span>
      </button>
      <button
        v-for="a in accounts"
        :key="a.id"
        type="button"
        :class="{ active: selectedAccountId === a.id }"
        @click="selectAccount(a.id)"
      >
        <span class="acct-name">{{ a.broker_name }}<em v-if="a.is_default">默认</em></span>
        <span class="acct-sub">{{ fmtMoney(a.total_asset) }}<template v-if="a.account_no_masked"> · {{ a.account_no_masked }}</template></span>
      </button>
      <button type="button" class="acct-add" @click="openNewAccount">＋ 添加账户</button>
    </div>

    <div class="fund-grid">
      <div v-for="card in fundCards" :key="card.label" class="fund-card">
        <span class="fund-label">{{ card.label }}</span>
        <strong :class="card.cls">{{ card.value }}</strong>
      </div>
    </div>

    <section class="page-section">
      <header class="section-header">
        <div>
          <h2>{{ selectedAccount ? selectedAccount.broker_name + ' 持仓' : '全部持仓' }}</h2>
          <p>点击标的代码或名称可跳转雪球社区核对价格；点击操作列”K线”查看 K 线图表；录入有误时可使用”编辑”纠正。</p>
        </div>
        <div class="wb-actions">
          <button v-if="selectedAccount" type="button" @click="openFund(selectedAccount)">维护资金</button>
          <button v-if="selectedAccount" type="button" @click="editAccount(selectedAccount)">账户设置</button>
          <button
            type="button"
            :disabled="priceSyncing"
            title="拉取实时行情，刷新全部持仓的最新价/市值/浮盈并重算账户资金"
            @click="syncPositionPrices"
          >
            {{ priceSyncing ? '更新中…' : '更新价格' }}
          </button>
          <button type="button" class="primary" @click="openTradeModal(null, 'buy', 'add')">买入</button>
          <button type="button" class="ocr-action" title="上传券商持仓截图，核对变化后一次同步" @click="syncWizardOpen = true">同步持仓</button>
          <button type="button" @click="emit('openAgent', selectedAccountId)">Agent 录入</button>
        </div>
      </header>
      <p v-if="message && !accountModalOpen && !fundModalOpen && !tradeModalOpen && !correctionModalOpen" class="form-message positions-message">
        {{ message }}
      </p>
      <div class="wb-tabs">
        <button type="button" :class="{ active: activeTab === 'positions' }" @click="switchTab('positions')">持仓</button>
        <button type="button" :class="{ active: activeTab === 'trades' }" @click="switchTab('trades')">交易记录</button>
        <button v-if="activeTab === 'trades'" type="button" @click="openReceipt()">补录成交回报</button>
        <label v-if="activeTab === 'trades'" class="trade-import-toggle">
          <input v-model="showImportTrades" type="checkbox" @change="loadTrades" />
          显示截图导入记录（不是真实成交）
        </label>
      </div>
      <div v-if="activeTab === 'positions'" class="position-sort-toolbar" aria-label="持仓排序与搜索">
        <span>排序</span>
        <button
          v-for="option in positionSortOptions"
          :key="option.key"
          type="button"
          :class="{ active: positionSortKey === option.key }"
          :aria-pressed="positionSortKey === option.key"
          :title="`按${option.label}${positionSortKey === option.key && positionSortDirection === 'asc' ? '升序' : '降序'}排列`"
          @click="togglePositionSort(option.key)"
        >
          {{ option.label }}
          <span v-if="positionSortKey === option.key" aria-hidden="true">
            {{ positionSortDirection === 'desc' ? '↓' : '↑' }}
          </span>
        </button>
        <input
          v-model.trim="searchQuery"
          type="search"
          class="position-search"
          placeholder="搜索代码 / 名称 / 账户"
          aria-label="搜索持仓"
        />
        <span v-if="searchEmpty" class="position-search-empty">无匹配持仓</span>
      </div>
      <DataTable
        v-if="activeTab === 'positions'"
        :columns="tableColumns"
        :rows="tableRows"
        :fixed-column-indexes="[tableColumns.length - 1]"
        reorderable
        @column-reorder="reorderPositionColumns"
        @cell-click="onCellClick"
      />
      <div v-else-if="tradesLoading" class="trade-empty">加载中…</div>
      <DataTable v-else :columns="tradeColumns" :rows="tradeRows" @cell-click="onTradeCellClick" />
    </section>

    <PositionSyncWizard
      v-if="syncWizardOpen"
      :accounts="accounts"
      :default-account-id="selectedAccountId"
      @close="syncWizardOpen = false"
      @synced="onPositionsSynced"
    />

    <div v-if="accountModalOpen" class="wb-modal-backdrop" @click.self="accountModalOpen = false">
      <div class="wb-modal">
        <h3>{{ editingAccountId ? '账户设置' : '添加券商账户' }}</h3>
        <label v-if="!editingAccountId">
          <span>券商</span>
          <select v-model="accountForm.broker_code">
            <option v-for="b in brokers" :key="b.code" :value="b.code">{{ b.name }}</option>
          </select>
        </label>
        <label>
          <span>账户别名（可选）</span>
          <input v-model="accountForm.account_name" placeholder="如 主账户 / 两融" />
        </label>
        <label>
          <span>脱敏账号（可选）</span>
          <input v-model="accountForm.account_no_masked" placeholder="如 ****1234" />
        </label>
        <label class="wb-checkbox">
          <input v-model="accountForm.is_default" type="checkbox" />
          <span>设为默认账户</span>
        </label>
        <p v-if="message" class="form-message">{{ message }}</p>
        <div class="wb-modal-actions">
          <button
            v-if="editingAccountId && accounts.length > 1"
            type="button"
            class="danger"
            @click="editingAccountId && archiveAccount(accounts.find((x) => x.id === editingAccountId)!)"
          >
            删除账户
          </button>
          <button
            v-if="editingAccountId && !accounts.find((x) => x.id === editingAccountId)?.is_default"
            type="button"
            @click="editingAccountId && setDefault(accounts.find((x) => x.id === editingAccountId)!)"
          >
            设为默认
          </button>
          <span class="wb-spacer"></span>
          <button type="button" @click="accountModalOpen = false">取消</button>
          <button type="button" class="primary" @click="saveAccount">保存</button>
        </div>
      </div>
    </div>

    <div v-if="correctionModalOpen" class="wb-modal-backdrop" @click.self="!correctionSaving && (correctionModalOpen = false)">
      <div class="wb-modal position-correction-modal">
        <h3>纠正持仓信息</h3>
        <p class="position-correction-hint">修改会同步当前持仓、历史快照身份和关联交易流水，并重新计算账户汇总。</p>
        <label>
          <span>股票代码 <em class="required">*</em></span>
          <div class="position-correction-symbol">
            <input v-model.trim="correctionForm.symbol" maxlength="16" placeholder="如 600519.SH" @input="markCorrectionSymbolEdited" @keyup.enter.prevent="validateCorrectionSymbol(true)" />
            <button type="button" :disabled="correctionSaving" @click="validateCorrectionSymbol(true)">校验代码</button>
          </div>
        </label>
        <div v-if="correctionValidation" class="position-correction-validation" :class="{ valid: correctionValidation.valid }">
          <strong>{{ correctionValidation.valid ? '代码校验通过' : '代码需要核对' }}</strong>
          <span>{{ correctionValidation.message }}</span>
        </div>
        <label>
          <span>股票名称 <em class="required">*</em></span>
          <input v-model.trim="correctionForm.name" maxlength="120" placeholder="校验代码后自动匹配证券名称" />
        </label>
        <label>
          <span>持仓数量 <em class="required">*</em></span>
          <input v-model.number="correctionForm.position_quantity" type="number" min="0" step="1" />
        </label>
        <label>
          <span>成本价 <em class="required">*</em></span>
          <input v-model.number="correctionForm.cost_price" type="number" min="0" step="0.0001" />
        </label>
        <p v-if="message" class="form-message">{{ message }}</p>
        <div class="wb-modal-actions">
          <span class="wb-spacer"></span>
          <button type="button" :disabled="correctionSaving" @click="correctionModalOpen = false">取消</button>
          <button type="button" class="primary" :disabled="correctionSaving" @click="savePositionCorrection">
            {{ correctionSaving ? '正在保存' : '确认纠正' }}
          </button>
        </div>
      </div>
    </div>

    <div v-if="fundModalOpen" class="wb-modal-backdrop" @click.self="fundModalOpen = false">
      <div class="wb-modal">
        <h3>维护资金 · {{ fundForm.account_label }}</h3>
        <label>
          <span>可用现金（券商 App 现金数）</span>
          <input v-model.number="fundForm.available_cash" type="number" min="0" step="0.01" placeholder="如 100000" />
        </label>
        <div class="fund-preview">
          <span>当前持仓市值 {{ fmtMoney(fundForm.holding_market_value) }}</span>
          <span>总资产（自动推算 = 可用现金 + 持仓市值）<strong>{{ fmtMoney(previewTotal) }}</strong></span>
        </div>
        <p class="fund-hint">维护"可用现金"后，总资产随持仓市值自动联动；累计浮盈/当日盈亏由持仓自动汇总。</p>
        <p v-if="message" class="form-message">{{ message }}</p>
        <div class="wb-modal-actions">
          <span class="wb-spacer"></span>
          <button type="button" @click="fundModalOpen = false">取消</button>
          <button type="button" class="primary" @click="saveFund">保存资金</button>
        </div>
      </div>
    </div>

    <!-- 买入/卖出弹窗 -->
    <div v-if="tradeModalOpen" class="wb-modal-backdrop" @click.self="tradeModalOpen = false">
      <div class="wb-modal">
        <h3>{{ tradeTitle }}</h3>
        <template v-if="tradeForm.receipt">
          <p class="trade-hint">仅用于持仓和现金已核对的成交，保存后只更新回报和盈亏。持仓数量、成本和现金请单独核实。</p>
          <label>实际方向
            <select v-model="tradeForm.action"><option value="buy">买入</option><option value="sell">卖出</option></select>
          </label>
        </template>
        <label v-if="tradeForm.mode === 'add'">
          <span>股票代码 <em class="required">*</em></span>
          <input v-model="tradeForm.symbol" :disabled="!!tradeForm.original" placeholder="如 600519.SH 或 600519" />
        </label>
        <label v-if="tradeForm.mode === 'add' && !tradeForm.receipt">
          <span>股票名称（选填）</span>
          <input v-model="tradeForm.name" placeholder="如 贵州茅台" />
        </label>
        <label>
          <span>证券账户 <em class="required">*</em></span>
          <select v-model.number="tradeForm.account_id" :disabled="!!tradeForm.original">
            <option :value="null" disabled>— 请选择 —</option>
            <option v-for="a in accounts" :key="a.id" :value="a.id">
              {{ a.broker_name }}{{ a.account_name ? ' · ' + a.account_name : '' }}
            </option>
          </select>
        </label>
        <label>
          <span>数量 <em class="required">*</em></span>
          <input v-model.number="tradeForm.quantity" type="number" min="0" step="1" placeholder="股数" />
        </label>
        <label>
          <span>{{ tradeForm.mode === 'add' ? '成交价格 *' : '价格（选填，不填用最新价）' }}</span>
          <input v-model.number="tradeForm.price" type="number" min="0" step="0.01" placeholder="元/股" />
        </label>
        <label>
          <span>费用合计（元）</span>
          <input v-model.number="tradeForm.fees" type="number" min="0" step="0.01" placeholder="留空为估算，无费用填 0" />
        </label>
        <label>
          <span>成交时间（北京时间{{ tradeForm.receipt ? '，必填' : '，留空按当前时间' }}）</span>
          <input v-model="tradeForm.executed_at" type="datetime-local" step="1" />
        </label>
        <div v-if="!tradeForm.receipt && tradeForm.action === 'sell'" class="trade-hint">
          当前持仓 {{ fmtNum(tradeForm.current_quantity) }} 股，
          填写的数量将从现有持仓中扣减，卖出回款计入该账户可用资金；全部卖出后自动关闭持仓。
        </div>
        <div v-else-if="!tradeForm.receipt && tradeAccountCash !== null" class="trade-hint">
          账户可用资金 {{ fmtMoney(tradeAccountCash) }}，买入金额将从中扣除<template v-if="tradeEstimate > tradeAccountCash">（不够这笔买入）</template>。
        </div>
        <div v-if="!tradeForm.receipt" class="trade-estimate">
          <span>{{ tradeForm.action === 'buy' ? '预计花费' : '预计收回' }}</span>
          <strong :class="pnlClass(tradeEstimate)">{{ fmtMoney(tradeEstimate) }}</strong>
        </div>
        <p v-if="message" class="form-message">{{ message }}</p>
        <div class="wb-modal-actions">
          <span class="wb-spacer"></span>
          <button type="button" :disabled="tradeSaving" @click="tradeModalOpen = false">取消</button>
          <button type="button" class="primary" :disabled="tradeSaving" @click="submitTrade">
            {{ tradeSaving ? '提交中' : tradeForm.receipt ? '仅保存回报' : '确认' + (tradeForm.action === 'buy' ? '买入' : '卖出') }}
          </button>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.positions-message {
  margin: 0 0 10px;
}
.wb-actions .ocr-action {
  border-color: rgba(37, 211, 180, 0.42);
  color: #7fe3cf;
}
.trade-import-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-left: auto;
  color: var(--muted-2);
  font-size: 12px;
}
.trade-import-toggle input {
  width: auto;
}
.wb-tabs {
  display: flex;
  gap: 4px;
  margin: 0 0 12px;
  border-bottom: 1px solid #e5e7eb;
}
.wb-tabs button {
  padding: 6px 16px;
  border: none;
  background: none;
  cursor: pointer;
  color: #6b7280;
  border-bottom: 2px solid transparent;
  font-size: 14px;
}
.wb-tabs button.active {
  color: #2563eb;
  border-bottom-color: #2563eb;
  font-weight: 600;
}
.trade-dir.buy { color: #dc2626; font-weight: 600; }
.trade-dir.sell { color: #16a34a; font-weight: 600; }
.trade-dir.close { color: #6b7280; font-weight: 600; }
.trade-empty { padding: 16px; color: #9ca3af; text-align: center; }
</style>
