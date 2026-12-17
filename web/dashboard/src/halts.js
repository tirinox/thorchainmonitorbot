import {isDark} from './theme.js'

// What a halt mimir stops. The order and the colors are a colorblind-safe set: keep neighbours as they are.
export const HALT_KINDS = [
    {kind: 'trading', label: 'Trading', light: '#257de0', dark: '#338ced'},
    {kind: 'signing', label: 'Signing', light: '#f47230', dark: '#e76624'},
    {kind: 'chain', label: 'Chain', light: '#00b894', dark: '#00a888'},
    {kind: 'solvency', label: 'Solvency', light: '#f2a600', dark: '#d28e05'},
    {kind: 'lp', label: 'LP', light: '#ee7fac', dark: '#e24d8b'},
]

const BY_KIND = Object.fromEntries(HALT_KINDS.map(k => [k.kind, k]))

export const kindLabel = (kind) => BY_KIND[kind]?.label || kind
export const kindColor = (kind) => BY_KIND[kind]?.[isDark.value ? 'dark' : 'light']

/** Who changed a mimir: the last characters of the node address, as node operators call their nodes. */
export function whoLabel(who) {
    if (!who) return 'unknown'
    return who === 'auto' ? 'network' : `…${who.slice(-4)}`
}
