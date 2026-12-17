<script setup>
import {computed, reactive, watch} from 'vue'
import {useRoute, useRouter} from 'vue-router'
import {api} from '../api.js'
import {usePolling} from '../composables/usePolling.js'
import {durationHuman, formatPercent} from '../format.js'
import {HALT_KINDS, kindColor, kindLabel, whoLabel} from '../halts.js'
import {displayTz, zonedParts} from '../timezone.js'
import {isDark} from '../theme.js'
import HaltTimeline from '../components/HaltTimeline.vue'
import PollStatus from '../components/PollStatus.vue'
import RelTime from '../components/RelTime.vue'

const route = useRoute()
const router = useRouter()

const PERIODS = [{label: '24h', days: 1}, {label: '3d', days: 3}, {label: '7d', days: 7}, {label: '30d', days: 30}]
const GLOBAL = 'Global'
const chainOf = (row) => row.chain || GLOBAL

// mirrored in the URL, so a view can be shared
const filters = reactive({
  days: PERIODS.find(p => String(p.days) === route.query.days)?.days || 7,
  kinds: HALT_KINDS.map(k => k.kind).filter(k => !route.query.kinds || route.query.kinds.split(',').includes(k)),
  chain: route.query.chain || null,
})

const {data, error, loading, updatedAt, refresh} = usePolling(() => api.halts(filters.days), {interval: 30000})

// the first load of the history takes the server about half a minute: ask again as soon as it answers
watch(data, (d) => d?.syncing && setTimeout(refresh, 1000))

watch(filters, () => {
  router.replace({
    query: {
      days: filters.days,
      ...(filters.kinds.length < HALT_KINDS.length ? {kinds: filters.kinds.join(',')} : {}),
      ...(filters.chain ? {chain: filters.chain} : {}),
    },
  })
})
watch(() => filters.days, () => refresh())

const allRows = computed(() => data.value?.rows || [])
const chains = computed(() => [...new Set(allRows.value.map(chainOf))].sort())
const rows = computed(() => allRows.value.filter(r =>
    filters.kinds.includes(r.kind) && (!filters.chain || chainOf(r) === filters.chain)))

// on the timeline the keys of a chain go together, the most interrupted chain first
const timelineRows = computed(() => {
  const order = [...new Set(rows.value.map(chainOf))]  // rows come sorted by the number of halts
  const kinds = HALT_KINDS.map(k => k.kind)
  return [...rows.value].sort((a, b) =>
      order.indexOf(chainOf(a)) - order.indexOf(chainOf(b)) || kinds.indexOf(a.kind) - kinds.indexOf(b.kind))
})

const tiles = computed(() => {
  const list = rows.value
  if (!list.length) return []
  const durations = list.flatMap(r => r.intervals.map(i => (i.end_ts ?? data.value.until_ts) - i.start_ts))
      .sort((a, b) => a - b)
  const on = list.filter(r => r.active)
  const longest = list.reduce((a, b) => b.halted_sec > a.halted_sec ? b : a)
  return [
    {label: 'On now', value: on.length, cls: on.length ? 'warn' : 'ok', hint: on.map(r => r.key).join(', ') || 'nothing is halted'},
    {label: 'Halts', value: durations.length, hint: `of ${list.length} mimir keys`},
    {label: 'Median halt', value: durationHuman(durations[Math.floor(durations.length / 2)]), hint: `longest ${durationHuman(durations.at(-1))}`},
    {label: 'Most interrupted', value: `${list[0].halts}×`, hint: list[0].key},
    {label: 'Most time halted', value: formatPercent(longest.share * 100, undefined, 0), hint: `${longest.key}, ${durationHuman(longest.halted_sec)}`},
  ]
})

// ---- chart: halts by the time they began ----
const chartData = computed(() => {
  const hourly = filters.days <= 1
  const bucket = (ts) => {
    const {dayKey, hour} = zonedParts(ts, displayTz.value)
    return hourly ? `${dayKey} ${String(hour).padStart(2, '0')}:00` : dayKey
  }
  const {since_ts: since, until_ts: until} = data.value
  const labels = new Set()
  for (let ts = since; ts < until; ts += 1800) labels.add(bucket(ts))
  labels.add(bucket(until))

  return {
    labels: [...labels].map(l => l.slice(hourly ? 11 : 5)),
    datasets: HALT_KINDS.filter(k => filters.kinds.includes(k.kind)).map(({kind, label}) => {
      const counts = Object.fromEntries([...labels].map(l => [l, 0]))
      rows.value.filter(r => r.kind === kind).flatMap(r => r.intervals)
          .filter(i => i.start_ts >= since).forEach(i => counts[bucket(i.start_ts)]++)
      return {label, data: Object.values(counts), backgroundColor: kindColor(kind), maxBarThickness: 24, borderRadius: 2}
    }).filter(d => d.data.some(Boolean)),
  }
})

function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim()
}

const chartOptions = computed(() => {
  void isDark.value  // re-read theme colors when the theme changes
  const text = cssVar('--p-text-muted-color')
  return {
    maintainAspectRatio: false,
    animation: false,
    interaction: {mode: 'index', intersect: false},
    plugins: {legend: {labels: {color: text, boxWidth: 12, boxHeight: 12}}},
    scales: {
      x: {stacked: true, ticks: {color: text}, grid: {display: false}},
      y: {stacked: true, ticks: {color: text, precision: 0}, grid: {color: cssVar('--p-content-border-color')}},
    },
  }
})
</script>

<template>
  <div>
    <div class="page-header">
      <h1>Network halts</h1>
      <PollStatus :updated-at="updatedAt" :error="error" :loading="loading"/>
    </div>

    <div class="stack">
      <div class="row">
        <SelectButton v-model="filters.days" :options="PERIODS" option-label="label" option-value="days"
                      :allow-empty="false" size="small" aria-label="Period"/>
        <SelectButton v-model="filters.kinds" :options="HALT_KINDS" option-value="kind" data-key="kind" multiple
                      :allow-empty="false" size="small" aria-label="What is halted" class="kinds">
          <template #option="{option}">
            <i class="dot" :style="{background: kindColor(option.kind)}"/>{{ option.label }}
          </template>
        </SelectButton>
        <Select v-model="filters.chain" :options="chains" placeholder="All chains" show-clear size="small"/>
      </div>

      <Message v-if="data?.error" severity="warn" :closable="false">{{ data.error }}</Message>
      <Message v-if="data?.syncing && !data.since_ts" severity="info" icon="pi pi-spin pi-spinner" :closable="false">
        Loading a month of mimir changes from the node, this takes about half a minute…
      </Message>

      <div v-if="data?.since_ts && !rows.length" class="panel muted">No halts in this period.</div>

      <template v-if="rows.length">
        <div class="grid">
          <div v-for="t in tiles" :key="t.label" class="metric">
            <div class="label">{{ t.label }}</div>
            <div class="value" :class="t.cls">{{ t.value }}</div>
            <div class="hint break">{{ t.hint }}</div>
          </div>
        </div>

        <Panel header="When the halts were on">
          <HaltTimeline :rows="timelineRows" :since="data.since_ts" :until="data.until_ts"/>
        </Panel>

        <Panel :header="filters.days <= 1 ? 'Halts started per hour' : 'Halts started per day'">
          <div style="height: 200px">
            <Chart type="bar" :data="chartData" :options="chartOptions" style="height: 100%"/>
          </div>
        </Panel>

        <DataTable :value="rows" data-key="key" size="small" scrollable removable-sort>
          <Column field="key" header="Mimir key" sortable>
            <template #body="{data: r}"><span class="mono">{{ r.key }}</span></template>
          </Column>
          <Column field="kind" header="Halts" sortable>
            <template #body="{data: r}">
              <span class="nowrap"><i class="dot" :style="{background: kindColor(r.kind)}"/>{{ kindLabel(r.kind) }}</span>
            </template>
          </Column>
          <Column field="active" header="Now" sortable>
            <template #body="{data: r}">
              <Tag :severity="r.active ? 'warn' : 'success'" :value="r.active ? 'halted' : 'running'"/>
            </template>
          </Column>
          <Column field="halts" header="Times" sortable body-class="num" header-class="num-h"/>
          <Column field="halted_sec" header="Time halted" sortable body-class="num" header-class="num-h">
            <template #body="{data: r}">
              {{ durationHuman(r.halted_sec) }} <span class="muted">· {{ formatPercent(r.share * 100, undefined, 0) }}</span>
            </template>
          </Column>
          <Column field="median_sec" header="Median" sortable body-class="num" header-class="num-h">
            <template #body="{data: r}">{{ durationHuman(r.median_sec) }}</template>
          </Column>
          <Column field="max_sec" header="Longest" sortable body-class="num" header-class="num-h">
            <template #body="{data: r}">{{ durationHuman(r.max_sec) }}</template>
          </Column>
          <Column field="median_gap_sec" header="Runs between" sortable body-class="num" header-class="num-h">
            <template #body="{data: r}">{{ durationHuman(r.median_gap_sec) }}</template>
          </Column>
          <Column field="last_change_ts" header="Last change" sortable>
            <template #body="{data: r}"><span class="nowrap"><RelTime :ts="r.last_change_ts" mode="ago"/></span></template>
          </Column>
          <Column header="Changed by">
            <template #body="{data: r}">
              <span v-for="b in r.changed_by.slice(0, 3)" :key="b.who" class="who mono"
                    v-tooltip.left="b.who === 'auto' ? 'THORChain itself: the solvency checker or the slasher' : b.who">
                {{ whoLabel(b.who) }}<span class="muted"> ×{{ b.count }}</span>
              </span>
            </template>
          </Column>
        </DataTable>

        <p class="muted small" style="margin: 0">
          Times are exact to the block. A halt that began before the period is counted, with its full duration in
          Median and Longest. "Changed by" is the node whose vote tipped the result; others may hold the same vote.
        </p>
      </template>
    </div>
  </div>
</template>

<style scoped>
.kinds {
  flex-wrap: wrap;
}

.dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  margin-right: .4rem;
}

.who {
  display: inline-block;
  margin-right: .75rem;
  white-space: nowrap;
}
</style>
