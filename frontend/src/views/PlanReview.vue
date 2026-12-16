<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { request } from '../api'

type Review = {
  id: number; label: string; name: string; sell?: string; target: number; until?: string
  status: string; message: string; editable: boolean; filled?: number; pending?: number
  prior_only?: boolean; sale_date?: string
  uncovered?: number; net?: number; cash?: number; satisfied?: boolean
  price?: string; quantity?: number; fee?: number; cost?: number; usable?: number
}
type Plan = {
  as_of: string; headline: string; caption: string; waiting: Review[]
  ready: { label: string; text: string }[]
}
const props = defineProps<{ planId: string }>()
const query = new URLSearchParams(window.location.search)
const selected = ref(Number(query.get('item')))
const skipping = ref(query.get('skip') === '1')
const editing = ref(false)
const busy = ref(false)
const message = ref('')
const plan = ref<Plan>()
const current = computed(() => plan.value?.waiting.find(item => item.id === selected.value))
const fields = reactive({ filled: '', pending: '', sale_status: 'unknown', net: '', cash: '', buy_status: 'unknown', valid: '' })
const endpoint = '/api/plans/' + encodeURIComponent(props.planId) + '/review'
const money = (v?: number) => v == null ? '待核' : v.toLocaleString('zh-CN', { maximumFractionDigits: 2 }) + ' 元'
const shares = (v?: number) => v == null ? '待核' : v + ' 股'
const num = (v: string) => v === '' ? null : Number(v)
let timer = 0
let expires = 0
let sequence = 0

async function load(action?: 'save' | 'skip') {
  if (busy.value) return
  const ticket = ++sequence
  busy.value = true
  const item = current.value
  try {
    const body = action === 'save' ? JSON.stringify({
      ...fields, filled: num(fields.filled), pending: num(fields.pending), cash: num(fields.cash),
      net: num(fields.net), valid: fields.valid === '' ? null : fields.valid === 'yes'
    }) : undefined
    const path = action && item ? '/' + item.id + (action === 'skip' ? '/skip' : '') : ''
    const result = await request<{ data: Plan }>(endpoint + path, {method: action ? 'POST' : 'GET', body, cache: 'no-store'})
    if (ticket !== sequence) return
    plan.value = result.data
    if (action) editing.value = skipping.value = false
    message.value = action === 'skip' ? '已跳过今天的提醒，不会撤销委托。' : action ? '已更新核对记录，未下单。' : ''
    window.clearTimeout(expires)
    const stamp = result.data.as_of
    const cutoff = current.value?.until || '15:00'
    const left = Date.parse(stamp.slice(0,10) + 'T' + cutoff + ':00+08:00') - Date.parse(stamp.replace(' ', 'T') + '+08:00')
    if (left > 0) expires = window.setTimeout(() => { plan.value = undefined; void load() }, left)
    return result.data
  } catch (error) {
    plan.value = undefined
    message.value = error instanceof Error ? error.message : '无法核对，请刷新最新计划'
  } finally { busy.value = false }
}

function choose(item?: Review) {
  editing.value = skipping.value = false
  selected.value = item?.id || 0
  message.value = ''
  void load()
}
function startEdit() {
  const w = current.value
  if (!w) return
  Object.assign(fields, { filled: w.filled ?? '', pending: w.prior_only ? 0 : w.pending ?? '', net: w.net ?? '', cash: w.cash ?? '',
    sale_status: 'unknown', buy_status: 'unknown', valid: '' })
  editing.value = true
}
async function output(copy: boolean) {
  const fresh = await load()
  if (!fresh?.ready.length) return
  const text = fresh.ready.map(r => r.label + ' · ' + r.text).join('\n')
  if (copy) {
    try { await navigator.clipboard.writeText(text); message.value = '已复制 ' + fresh.ready.length + ' 笔可挂计划' }
    catch { message.value = '当前浏览器不支持复制，请导出清单。' }
  } else {
    const link = document.createElement('a')
    link.href = URL.createObjectURL(new Blob(['\uFEFF' + text], {type:'text/plain;charset=utf-8'}))
    link.download = fresh.as_of.slice(0,10) + '-可挂计划.txt'
    link.click()
    setTimeout(() => URL.revokeObjectURL(link.href), 1000)
  }
}
function refresh() { if (!document.hidden) void load() }
onMounted(() => {
  void load()
  document.addEventListener('visibilitychange', refresh)
  window.addEventListener('pageshow', refresh)
  timer = window.setInterval(refresh, 30000)
})
onUnmounted(() => {
  ++sequence
  window.clearInterval(timer)
  window.clearTimeout(expires)
  document.removeEventListener('visibilitychange', refresh)
  window.removeEventListener('pageshow', refresh)
})
</script>

<template>
  <main class="review">
    <header><strong>史璟轩 <em>/ {{ current?.satisfied ? '条件复核' : current?.prior_only ? '核对旧账' : current ? '核对卖出' : '当日计划' }}</em></strong>
      <button v-if="current" @click="choose()">全部计划</button><a v-else href="/">返回工作台</a></header>
    <p v-if="message" aria-live="polite">{{ message }}</p>
    <template v-if="plan && current">
      <section class="hero">
        <strong>{{ plan.as_of.slice(11,16) }}　 {{ current.label }} · {{ current.sell }}</strong>
        <p v-if="current.prior_only">{{ current.sale_date }} 原单已到期，仅核对历史记录</p>
        <h1>{{ current.status }}</h1><p>{{ current.message }}</p>
        <div v-if="current.satisfied" class="grid"><div>指定净款<b>{{ money(current.net) }}</b></div>
          <div>同户可用<b>{{ money(current.cash) }}</b></div><div>含费需用<b>{{ money(current.cost) }}</b></div></div>
        <div v-else-if="!current.prior_only" class="grid"><div>计划卖出<b>{{ shares(current.target) }}</b></div>
          <div>已成交<b>{{ shares(current.filled) }}</b></div><div>仍在挂<b>{{ shares(current.pending) }}</b></div></div>
      </section>
      <template v-if="current.satisfied">
        <h2>原计划 <small>仅本人可见</small></h2>
        <section>
          <div class="row"><strong>{{ current.label }} · {{ current.name }}</strong><em>{{ current.until }} 前有效</em></div>
          <div class="row">原计划 <b>限价 {{ current.price }} 元 × {{ current.quantity }} 股</b></div>
          <div class="row">含费需用 <b>{{ money(Number(current.price) * Number(current.quantity)) }} + {{ money(current.fee) }} = {{ money(current.cost) }}</b></div>
          <div class="row">本笔可计入 <b class="mint">{{ money(current.usable) }}</b></div>
          <div class="row">已有买单 <b class="mint">已核对，无重复</b></div>
          <p>本人决定是否在券商端操作。已有买单请勿重复。</p>
        </section>
      </template>
      <section v-else-if="current.prior_only" class="wait">
        <strong>{{ current.label }} · {{ current.name }}</strong>
        <div class="row">原卖单数量 <b>{{ shares(current.target) }}</b></div>
        <div class="row">原单累计成交 <b>{{ shares(current.filled) }}</b></div>
        <p>只核对这笔历史卖出对当前买入的影响，不会续挂原单。</p>
      </section>
      <template v-else-if="current.target">
        <h2>核对原卖单 <small>分笔累计，重复回报只算一次</small></h2>
        <section>
          <div class="row">原卖出目标 <b>{{ shares(current.target) }}</b></div>
          <div class="row">已成交 + 仍在挂 <b>{{ current.uncovered == null ? '待核' : current.filled + ' + ' + current.pending + ' = ' + shares((current.filled || 0) + (current.pending || 0)) }}</b></div>
          <div class="row">未覆盖数量 <b class="mint">{{ shares(current.uncovered) }}</b></div>
        </section>
        <h2>{{ current.label }} · {{ current.name }} <small v-if="current.until">{{ current.until }} 截止</small></h2>
        <section class="wait" v-if="current.status === '卖单不用补挂，买单继续等'"><strong>这笔买入继续等</strong>
          <p>委托已覆盖卖出目标，实际只成交了 {{ current.filled }} 股。</p>
          <p>若余单已撤或被拒，请核对原单。卖足后还需核对净回款和买单状态。</p></section>
        <section class="wait" v-else><strong>{{ current.status }}</strong><p>{{ current.message }}</p></section>
      </template>
      <section v-if="current.editable" class="manual">
        <strong>本人核对记录</strong><p>对照同一账户的券商记录填累计数。只更新本页，不会修改持仓或下单。</p>
        <template v-if="skipping">
          <p>确认跳过这笔买入今天的提醒？已报委托不会撤销。</p>
          <div class="buttons"><button :disabled="busy" @click="load('skip')">确认今天跳过</button><button @click="skipping=false">返回</button></div>
        </template>
        <form v-else-if="editing" @submit.prevent="load('save')">
          <label>累计成交（股）<input v-model="fields.filled" type="number" min="0" :max="current.target" placeholder="待核"></label>
          <label v-if="!current.prior_only">仍在挂（股）<input v-model="fields.pending" type="number" min="0" :max="current.target" placeholder="待核"></label>
          <label>指定卖单状态<select v-model="fields.sale_status"><option value="unknown">待核</option><option v-if="!current.prior_only" value="open">仍在挂</option><option value="filled">全部成交</option><option value="cancelled">已撤</option><option value="rejected">已拒</option></select></label>
          <label>扣费后净款（元）<input v-model="fields.net" type="number" min="0" step="0.01" placeholder="待核"></label>
          <label>同户可用（元）<input v-model="fields.cash" type="number" min="0" step="0.01" placeholder="待核"></label>
          <label>这笔买单<select v-model="fields.buy_status"><option value="unknown">待核</option><option value="none">确认没挂过</option><option value="placed">已经挂过</option></select></label>
          <label>原条件仍有效<select v-model="fields.valid"><option value="">待核</option><option value="yes">已确认有效</option><option value="no">已失效</option></select></label>
          <div class="buttons"><button :disabled="busy">更新核对结果</button><button type="button" @click="editing=false">返回</button></div>
        </form>
        <div v-else class="buttons"><button @click="startEdit">{{ current.prior_only ? '核对旧账' : '核对卖出' }}</button><button @click="skipping=true">今天跳过</button></div>
      </section>
    </template>
    <template v-else-if="plan">
      <section class="hero"><strong>{{ plan.as_of }}</strong><h1>{{ plan.headline }}</h1><p>{{ plan.caption }}</p></section>
      <section v-if="plan.ready.length">
        <p v-for="(r,i) in plan.ready" :key="i">{{ r.label }} · {{ r.text }}</p>
        <div class="buttons"><button :disabled="busy" @click="output(true)">复制可挂清单</button><button :disabled="busy" @click="output(false)">导出可挂清单</button></div>
      </section>
      <section v-for="w in plan.waiting" :key="w.id" class="wait">
        <strong>{{ w.label }} · {{ w.name }}</strong><p>{{ w.status }} · {{ w.message }}</p>
        <button v-if="w.editable" @click="choose(w)">{{ w.satisfied ? '本人复核' : w.prior_only ? '核对旧账' : '核对卖出' }}</button>
      </section>
    </template>
    <button v-else :disabled="busy" @click="load()">{{ busy ? '正在核对…' : '重新核对' }}</button>
    <footer>仅核对记录 · 行情到价不代表成交 · 系统不下单</footer>
  </main>
</template>

<style scoped>
.review{position:fixed;inset:0;overflow:auto;background:#090a0c;color:#f2f3f6;line-height:1.65;padding:16px max(14px,calc(50% - 230px)) 48px;font-size:14px;font-variant-numeric:tabular-nums}
.review *{box-sizing:border-box}
header,h2,.row,label,.buttons{display:flex;align-items:center;justify-content:space-between;gap:9px}
header strong{font-size:18px}em,.hero strong,.wait strong,a{color:#ffdfa0;font-style:normal}
header a,header button,small,p,footer,.row,label{color:#b7bbc4;font-size:13px;font-weight:400}
h2{font-size:17px;margin:20px 0 0}small{font-size:11px}
section{background:#16181c;border:1px solid #2b2d33;border-radius:15px;padding:14px;margin-top:12px}
.hero,.wait{background:#231e18;border-color:#665338}
.hero{background:radial-gradient(circle at 92% 22%,#eab56135 0 20px,transparent 21px 31px,#dfb45a66 32px,transparent 33px 41px,#dfb45a44 42px,transparent 43px),linear-gradient(115deg,#241e16,#161514)}
h1{font-size:clamp(21px,6.4vw,30px);color:#ffdfa3;line-height:1.4;margin:13px 0 5px}
p{margin:6px 0}.hero p,.wait p{color:#f4f3ef;font-size:14px}
.grid{display:grid;grid-template-columns:repeat(3,1fr);text-align:center;color:#b7bbc4;font-size:13px;border-top:1px solid #463c2d;margin-top:14px;padding-top:12px}
.grid div+div{border-left:1px solid #443c32}.grid b{display:block;font-size:clamp(14px,4.1vw,19px)}
.grid div:last-child b{color:#ffdfa3}.mint,.grid div:nth-child(2) b{color:#72deca}
.row,label{padding:9px 0}.row+.row{border-top:1px solid #2b2d33}b,.row strong{color:#f4f3ef;font-size:14px}
input,select,button{font:inherit;border:1px solid #4e483e;border-radius:9px;padding:9px;background:#111317;color:#fff;min-height:42px}
input,select{width:48%;min-width:0;font-size:16px}
button{color:#ffdfa3;cursor:pointer;font-weight:600}.buttons{margin-top:14px}.buttons button{flex:1}.buttons button:first-child{background:#ffdfa3;color:#17140d}
footer{text-align:center;margin:24px auto;font-size:11px}button:disabled{opacity:.5}
</style>
