import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import vm from 'node:vm'
import ts from 'typescript'
import { computed, ref } from 'vue'

async function setup(view, expose, { api, dashboard } = {}) {
  const source = await readFile(new URL(`../src/views/${view}.vue`, import.meta.url), 'utf8')
  const script = source.match(/<script setup lang="ts">([\s\S]*?)<\/script>/)[1]
    .replace(/^import [\s\S]*? from '[^']+'\s*$/gm, '')
  const js = ts.transpileModule(script + '\n;globalThis.result = {' + expose + '}', {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
  }).outputText
  const noop = () => {}
  const ctx = { computed, ref, api, defineProps: () => ({ dashboard }), defineEmits: noop,
    onMounted: noop, onUnmounted: noop, onBeforeUnmount: noop, watch: noop }
  vm.runInNewContext(js, ctx)
  return ctx.result
}

test('workbench loads the published report on demand and ignores a late or mismatched detail', async () => {
  let finish
  const api = { reportDetail: () => new Promise(resolve => { finish = resolve }) }
  const page = await setup('WorkbenchView', 'openReport, closeReport, reportBody, reportError, reportLoading, selectedReport', { api })
  const summary = { report_id: 'noon', conclusion: '摘'.repeat(2000) }
  const full = summary.conclusion + '\n\n结尾的对账说明'
  const late = page.openReport({ report_id: 'early' })
  assert.equal(page.reportLoading.value, true)
  api.reportDetail = async id => ({ report_id: id, content: full })
  await page.openReport(summary)
  finish({ report_id: 'early', content: '另一份报告' })
  await late
  assert.equal(page.reportBody.value, full)
  assert.equal(page.selectedReport.value.report_id, 'noon')
  assert.equal(page.reportLoading.value, false)
  api.reportDetail = async () => ({ report_id: 'other', content: '其他正文' })
  await page.openReport(summary)
  assert.equal(page.reportBody.value, '')
  assert.ok(page.reportError.value)
  api.reportDetail = async () => ({ report_id: 'noon', content: '   ' })
  await page.openReport(summary)
  assert.equal(page.reportBody.value, '')
  assert.ok(page.reportError.value)
  page.closeReport()
  assert.equal(page.selectedReport.value, null)
})

test('an unavailable report is explicitly marked, retryable and cleared on close', async () => {
  let finish
  const api = { reportDetail: async () => { throw new Error('offline') } }
  const page = await setup('WorkbenchView', 'openReport, closeReport, reportBody, reportError, reportLoading', { api })
  const summary = { report_id: 'noon', conclusion: '摘要' }
  await page.openReport(summary)
  assert.equal(page.reportBody.value, '')
  assert.ok(page.reportError.value)
  api.reportDetail = () => new Promise(resolve => { finish = resolve })
  const pending = page.openReport(summary)
  assert.equal(page.reportError.value, '')
  page.closeReport()
  finish({ report_id: 'noon', content: '已关闭' })
  await pending
  assert.equal(page.reportBody.value, '')
  assert.equal(page.reportLoading.value, false)
})

test('knowledge totals never flash zero and the current unfiltered page wins over delayed stats', async () => {
  let finish
  const api = {
    knowledgeDocuments: async ({ keyword }) => ({ total: keyword ? 5 : 626589, items: [] }),
    knowledgeStats: () => new Promise(resolve => { finish = resolve }),
  }
  const page = await setup('KnowledgeBaseView', 'typeChips, total, loadDocuments, loadStats, keyword, statsError', { api })
  const all = () => page.typeChips.value[0].count
  const delayed = page.loadStats()
  assert.equal(all(), '统计中…')
  await page.loadDocuments()
  assert.equal(all(), 626589)
  finish({ documents: 626590, by_type: { news: 626590 } })
  await delayed
  assert.equal(all(), page.total.value)
  page.keyword.value = '资料'
  await page.loadDocuments()
  assert.equal(page.total.value, 5)
  assert.equal(all(), 626590)
  api.knowledgeStats = async () => { throw new Error('offline') }
  await page.loadStats()
  assert.ok(page.statsError.value)
  assert.equal(all(), '待核')
})

test('workbench groups by symbol without assuming a missing amount or hiding a higher risk', async () => {
  const position = { symbol: '600000.SH', market_value: 100, latest_price: 5, day_pnl: 1, risk_state: { level: 'low' } }
  const dashboard = {
    positions: [position, { ...position, risk_state: { level: 'high' }, day_pnl: null }],
    risk_summary: { checked: false, high: 0 },
  }
  const page = await setup('WorkbenchView', 'stocks, expanded, toggleStock, riskNote', { dashboard })
  assert.equal(page.stocks.value.length, 1)
  const group = page.stocks.value[0]
  assert.equal(group.position.market_value, 200)
  assert.equal(group.position.day_pnl, null)
  assert.equal(group.position.risk_state.level, 'high')
  assert.match(page.riskNote.value, /无正式检查记录/)
  page.toggleStock(position.symbol)
  assert.ok(page.expanded.value.has(position.symbol))
  page.toggleStock(position.symbol)
  assert.equal(page.expanded.value.size, 0)
})
