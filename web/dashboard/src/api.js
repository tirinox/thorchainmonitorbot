// All requests go to <base>/api/... so the app works under /dashboard/ behind nginx and in `vite dev`.
const API_BASE = `${import.meta.env.BASE_URL}api`

export class ApiError extends Error {
    constructor(message, status, detail) {
        super(message)
        this.status = status
        this.detail = detail
    }
}

function describeDetail(detail) {
    if (!detail) return ''
    if (typeof detail === 'string') return detail
    if (Array.isArray(detail)) {
        // FastAPI / pydantic validation errors
        return detail.map(e => {
            const loc = (e.loc || []).filter(p => p !== 'body').join('.')
            return loc ? `${loc}: ${e.msg}` : e.msg
        }).join('; ')
    }
    return JSON.stringify(detail)
}

async function request(method, path, {body, query} = {}) {
    let url = `${API_BASE}${path}`
    if (query) {
        const params = new URLSearchParams()
        for (const [k, v] of Object.entries(query)) {
            if (v !== undefined && v !== null && v !== '') params.set(k, v)
        }
        const qs = params.toString()
        if (qs) url += `?${qs}`
    }

    const headers = {Accept: 'application/json'}
    if (method !== 'GET') {
        headers['X-Dashboard-Request'] = '1'  // required by the server's CSRF guard
    }
    if (body !== undefined) {
        headers['Content-Type'] = 'application/json'
    }

    const response = await fetch(url, {
        method,
        headers,
        body: body !== undefined ? JSON.stringify(body) : undefined,
    })

    let payload = null
    const text = await response.text()
    if (text) {
        try {
            payload = JSON.parse(text)
        } catch {
            payload = text
        }
    }

    if (!response.ok) {
        const detail = payload && typeof payload === 'object' ? payload.detail : payload
        const message = describeDetail(detail) || `${response.status} ${response.statusText}`
        throw new ApiError(message, response.status, detail)
    }
    return payload
}

const enc = encodeURIComponent

export const api = {
    overview: (section) => request('GET', `/overview/${section}`),

    // tz: the viewer's timezone, to get local equivalents of fixed cron times
    jobs: (tz) => request('GET', '/jobs', {query: {tz}}),
    previewSchedule: (schedule) => request('POST', '/schedule/preview', {body: schedule}),
    upcoming: (days) => request('GET', '/schedule/upcoming', {query: {days}}),
    createJob: (job) => request('POST', '/jobs', {body: job}),
    updateJob: (id, job) => request('PUT', `/jobs/${enc(id)}`, {body: job}),
    deleteJob: (id) => request('DELETE', `/jobs/${enc(id)}`),
    restoreJob: (config) => request('POST', '/jobs/restore', {body: {config}}),
    setJobEnabled: (id, enabled) => request('POST', `/jobs/${enc(id)}/enabled`, {body: {enabled}}),
    // both return a run record at once (202); progress arrives as `run` events
    // mode: 'normal' (a real post), 'preview' (build messages only), 'test' (send to the test channels)
    runJob: (id, mode = 'normal', timeout) => request('POST', `/jobs/${enc(id)}/run`, {body: {mode, ...(timeout ? {timeout} : {})}}),
    runFunction: (func, args, timeout, mode = 'normal') => request('POST', '/run-now', {body: {func, args, timeout, mode}}),
    preview: (runId) => request('GET', `/previews/${enc(runId)}`),
    previewImageUrl: (runId, index) => `${API_BASE}/previews/${enc(runId)}/images/${index}`,
    runs: () => request('GET', '/runs'),
    reloadScheduler: () => request('POST', '/scheduler/reload'),

    achievements: () => request('GET', '/achievements'),
    // {key, specialization, mode: 'next' | 'last' | 'value', value}; answers with a preview (see `preview`) at once
    previewAchievement: (body) => request('POST', '/achievements/preview', {body}),
    // stale: true => its next milestone is saved without a post; false => it is posted
    setAchievementStale: (key, specialization, stale) =>
        request('POST', '/achievements/stale', {body: {key, specialization, stale}}),

    thresholds: () => request('GET', '/thresholds'),
    // direction: 'BTC.BTC>ETH.ETH'; null drops the bars of all directions
    resetThresholds: (direction) => request('POST', '/thresholds/reset', {body: {direction: direction || null}}),

    // the halt mimirs of THORChain; `syncing`: the history is still being loaded from the node
    halts: (days) => request('GET', '/halts', {query: {days}}),

    logs: (filters) => request('GET', '/logs', {query: filters}),

    summary: () => request('GET', '/summary'),
    audit: (filters) => request('GET', '/audit', {query: filters}),
    whoami: () => request('GET', '/whoami'),

    flags: () => request('GET', '/flags'),
    setFlag: (path, value) => request('PUT', '/flags', {body: {path, value}}),
    deleteFlag: (path) => request('DELETE', '/flags', {query: {path}}),
}
