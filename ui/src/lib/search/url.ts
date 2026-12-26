import {
  defaultParseSearch,
  defaultStringifySearch,
  type RouterHistory,
} from '@tanstack/react-router'
import {
  FILTER_TYPE_ICONS,
  MAX_FILTER_ID,
  MAX_FILTERS,
  MAX_TEXT,
} from './constants'
import { useSearchStore } from './store'
import type { FilterType, SearchState, SelectedFilter } from './types'

// Pages whose address carries the search state
const SEARCH_PATHS = ['/', '/map']

type UrlState = Pick<
  SearchState,
  'selectedFilters' | 'searchText' | 'mode' | 'semanticQuery'
>

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const NUMBER_RANGE = /^\d+(\.\d+)?-\d+(\.\d+)?$/
const INTEGER_RANGE = /^\d+-\d+$/
const MODE = /^[^:]{1,100}$/

const TAG_GROUPS: FilterType[] = [
  'Locations',
  'Objects',
  'People',
  'Colors',
  'Styles',
  'Events',
  'Generic Tags',
]

// What each `prefix:value` filter id may look like. The server fails on
// malformed values, so nothing else from the address may reach a query.
const FILTER_RULES: Record<string, [RegExp, FilterType[]]> = {
  tag: [UUID, TAG_GROUPS],
  camera: [UUID, ['Cameras']],
  lens: [UUID, ['Lenses']],
  aperture: [NUMBER_RANGE, ['Aperture']],
  exposure: [/^[\d./]+(-[\d./]+)*$/, ['Exposure']],
  isoSpeed: [INTEGER_RANGE, ['ISO Speed']],
  focalLength: [NUMBER_RANGE, ['Focal Length']],
  rating: [INTEGER_RANGE, ['Rating']],
  flash: [/^(on|off)$/, ['Flash']],
  meteringMode: [MODE, ['Metering Mode']],
  driveMode: [MODE, ['Drive Mode']],
  shootingMode: [MODE, ['Shooting Mode']],
}

/** Whether `id` is a `prefix:value` filter that is safe to send the server. */
export function isFilterId(id: string) {
  if (id.length > MAX_FILTER_ID) return false
  const [prefix, value, ...rest] = id.split(':')
  return (
    !rest.length &&
    value !== undefined &&
    Object.hasOwn(FILTER_RULES, prefix) &&
    FILTER_RULES[prefix][0].test(value)
  )
}

function readFilter(entry: unknown): SelectedFilter | null {
  if (!Array.isArray(entry)) return null
  const [id, name, group] = entry
  if (typeof id !== 'string' || !isFilterId(id)) return null
  if (typeof name !== 'string' || name.length > MAX_TEXT) return null
  const [, groups] = FILTER_RULES[id.split(':')[0]]
  if (!(group in FILTER_TYPE_ICONS) || !groups.includes(group)) return null
  return { id, name, group }
}

// A hand-written `q=2020` arrives from the search parser as a number
const readText = (value: unknown) =>
  typeof value === 'string' || typeof value === 'number'
    ? String(value).slice(0, MAX_TEXT)
    : ''

function fromSearch(search: string): UrlState {
  const params = defaultParseSearch(search) as Record<string, unknown>
  const filters = new Map<string, SelectedFilter>()
  for (const entry of Array.isArray(params.f) ? params.f.slice(0, MAX_FILTERS) : []) {
    const filter = readFilter(entry)
    if (filter) filters.set(filter.id, filter)
  }
  const semantic = params.mode === 'semantic'
  const semanticQuery = semantic ? readText(params.s) : ''
  return {
    selectedFilters: [...filters.values()],
    mode: semantic ? 'semantic' : 'filters',
    semanticQuery,
    searchText: semantic ? semanticQuery : readText(params.q),
  }
}

function toParams(state: UrlState) {
  const semantic = state.mode === 'semantic'
  const filters = state.selectedFilters.map((f) => [f.id, f.name, f.group])
  return {
    f: filters.length ? filters : undefined,
    // In semantic mode the input is only committed (as `s`) on Enter
    q: (!semantic && readText(state.searchText)) || undefined,
    mode: semantic ? state.mode : undefined,
    s: (semantic && readText(state.semanticQuery)) || undefined,
  }
}

let nextWrite: 'skip' | 'replace' | null = null

/**
 * Change the search store without the usual new history entry: `skip` leaves
 * the address alone, `replace` rewrites the current entry.
 */
export function withoutHistoryEntry(how: 'skip' | 'replace', change: () => void) {
  nextWrite = how
  try {
    change()
  } finally {
    nextWrite = null
  }
}

/** Forget the search, for the next person to sign in. */
export function resetSearch() {
  withoutHistoryEntry('skip', () =>
    useSearchStore.setState({
      searchText: '',
      selectedFilters: [],
      mode: 'filters',
      semanticQuery: '',
    })
  )
}

/**
 * Keep the search store and the address in step. The address wins on load and
 * on navigation; changes to the store are written back to it. Each direction
 * does nothing when the two already agree, so they can't loop.
 */
export function syncSearchWithUrl(history: RouterHistory) {
  const differs = (a: unknown, b: unknown) => JSON.stringify(a) !== JSON.stringify(b)

  // Albums are filtered by the store too, but a search made on the timeline
  // or map mustn't follow into them (e.g. on Forward)
  let fromSearchPage = false

  const read = () => {
    const { pathname, search } = history.location
    if (pathname.startsWith('/albums') && fromSearchPage) {
      fromSearchPage = false
      useSearchStore.getState().clearAll()
    }
    if (!SEARCH_PATHS.includes(pathname)) return
    fromSearchPage = true
    const state = fromSearch(search)
    if (differs(toParams(state), toParams(useSearchStore.getState()))) {
      useSearchStore.setState(state)
    }
  }

  // Subscribed before the router, so the store is up to date when pages render
  read()
  history.subscribe(read)

  useSearchStore.subscribe((state) => {
    const { pathname, search } = history.location
    // Chosen on the albums page, so it is meant for albums
    if (pathname.startsWith('/albums')) fromSearchPage = false
    if (nextWrite === 'skip' || !SEARCH_PATHS.includes(pathname)) return
    const current = toParams(fromSearch(search))
    const next = toParams(state)
    if (!differs(current, next)) return

    const href = pathname + defaultStringifySearch(next)
    // Typing (`q`) rewrites the entry; filters and submitted queries add one
    const push =
      nextWrite !== 'replace' &&
      (differs(current.f, next.f) || current.s !== next.s)
    if (push) history.push(href)
    else history.replace(href, history.location.state)
    // Otherwise a replace and a push in the same tick merge into one entry
    history.flush()
  })
}
