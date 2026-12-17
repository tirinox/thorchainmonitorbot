<script setup>
import {computed, ref} from 'vue'
import {durationHuman, formatRunTime} from '../format.js'
import {kindColor, whoLabel} from '../halts.js'
import {displayTz, zonedParts} from '../timezone.js'

// One line per halt mimir, a bar for every time it was on.
const props = defineProps({
  rows: {type: Array, required: true},
  since: {type: Number, required: true},
  until: {type: Number, required: true},
})

const HIT_PX = 6  // most halts are 2 px wide, so the nearest one around the pointer is shown

const span = computed(() => props.until - props.since)
const percent = (ts) => 100 * (ts - props.since) / span.value

const lines = computed(() => props.rows.map(row => ({
  ...row,
  bars: row.intervals.map(i => {
    const left = Math.max(0, percent(i.start_ts))
    return {...i, left, width: percent(i.end_ts ?? props.until) - left}
  }),
})))

const ticks = computed(() => {
  const days = span.value / 86400
  const everyHours = days <= 1 ? 3 : days <= 3 ? 12 : 24
  const everyDays = days > 14 ? 3 : 1
  const result = []
  let midnights = 0
  // half an hour: there are time zones with such an offset
  for (let ts = Math.ceil(props.since / 1800) * 1800; ts < props.until; ts += 1800) {
    const {dayKey, hour, minute} = zonedParts(ts, displayTz.value)
    if (minute || hour % everyHours) continue
    if (hour === 0 && midnights++ % everyDays) continue
    const day = new Date(`${dayKey}T00:00:00Z`)
        .toLocaleDateString(undefined, {day: 'numeric', month: 'short', timeZone: 'UTC'})
    result.push({ts, left: percent(ts), label: hour ? `${String(hour).padStart(2, '0')}:00` : day})
  }
  return result
})

const hover = ref(null)

function onMove(event, line) {
  const box = event.currentTarget.getBoundingClientRect()
  const x = event.clientX - box.left
  const px = (p) => p * box.width / 100
  let best = null
  for (const bar of line.bars) {
    const distance = Math.max(px(bar.left) - x, x - px(bar.left + bar.width), 0)
    if (distance <= HIT_PX && (!best || distance < best.distance)) best = {bar, distance}
  }
  hover.value = best && {
    key: line.key,
    bar: best.bar,
    // the tip goes to the other side of the pointer near the right edge
    style: {
      top: `${event.clientY + 14}px`,
      ...(event.clientX > window.innerWidth - 300
          ? {right: `${window.innerWidth - event.clientX + 12}px`}
          : {left: `${event.clientX + 12}px`}),
    },
  }
}
</script>

<template>
  <div class="timeline" @pointerleave="hover = null">
    <div v-for="line in lines" :key="line.key" class="line">
      <div class="name mono" :title="line.key">
        <i class="dot" :style="{background: kindColor(line.kind)}"/>{{ line.key }}
      </div>
      <div class="track" @pointermove="onMove($event, line)" @pointerleave="hover = null">
        <i v-for="t in ticks" :key="t.ts" class="tick" :style="{left: `${t.left}%`}"/>
        <i v-for="bar in line.bars" :key="bar.start_ts" class="bar" :class="{hovered: hover?.bar === bar}"
           :style="{left: `${bar.left}%`, width: `${bar.width}%`, background: kindColor(line.kind)}"/>
      </div>
      <div class="count">{{ line.halts }}×</div>
    </div>
    <div class="line axis">
      <div/>
      <div class="track">
        <span v-for="t in ticks" :key="t.ts" class="tick-label" :style="{left: `${t.left}%`}">{{ t.label }}</span>
      </div>
      <div/>
    </div>

    <div v-if="hover" class="tip" :style="hover.style">
      <strong>{{ hover.bar.by ? '' : 'over ' }}{{ durationHuman((hover.bar.end_ts ?? until) - hover.bar.start_ts) }}</strong>
      <span v-if="!hover.bar.end_ts" class="warn"> · still on</span>
      <div class="mono">{{ hover.key }}</div>
      <div class="muted small">
        {{ hover.bar.by ? formatRunTime(hover.bar.start_ts) : 'before the history' }} →
        {{ hover.bar.end_ts ? formatRunTime(hover.bar.end_ts) : 'now' }}
      </div>
      <div v-if="hover.bar.by" class="muted small">turned on by {{ whoLabel(hover.bar.by) }}</div>
    </div>
  </div>
</template>

<style scoped>
.line {
  display: grid;
  grid-template-columns: 210px minmax(0, 1fr) 44px;
  gap: .75rem;
  align-items: center;
  height: 22px;
}

.name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  margin-right: .5rem;
}

.track {
  position: relative;
  height: 100%;
}

.tick {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 1px;
  background: var(--app-border);
}

.bar {
  position: absolute;
  top: 4px;
  bottom: 4px;
  min-width: 2px;
  border-radius: 1px;
}

.bar.hovered {
  top: 1px;
  bottom: 1px;
  z-index: 1;
}

.count {
  text-align: right;
  color: var(--app-muted);
  font-size: .8rem;
  font-variant-numeric: tabular-nums;
}

.tick-label {
  position: absolute;
  top: 2px;
  transform: translateX(-50%);
  white-space: nowrap;
  color: var(--app-muted);
  font-size: .75rem;
}

.tip {
  position: fixed;
  z-index: 20;
  max-width: 290px;
  padding: .6rem .75rem;
  background: var(--app-panel);
  border: 1px solid var(--app-border);
  border-radius: 8px;
  box-shadow: 0 4px 16px rgba(0, 0, 0, .18);
  pointer-events: none;
}

@media (max-width: 800px) {
  .line {
    grid-template-columns: 120px minmax(0, 1fr) 36px;
    gap: .4rem;
  }

  .tick-label:not(:nth-child(3n + 1)) {
    display: none;
  }
}
</style>
