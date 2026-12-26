import type { ApolloClient } from '@apollo/client/core'
import { GET_PHOTOS, GET_TRASHED_PHOTOS, PHOTOS_PER_PAGE } from './graphql'
import { addToast } from '../ui/store'
import { getAccessToken } from '../auth/auth-store'
import type { AllPhotosResponse } from './types'

/*
 * The network work of the photo lists: loading the next page, and reloading
 * after photos are restored. A list's cursors are offsets, so each list has one
 * request at a time, made from what the list holds when the request starts.
 */

const TIMEOUT_MS = 30_000

// Deletes and restores under way. An answer asked for before one began, or
// while one ran, may be from either side of it.
let changes = 0
let holds = 0
let idle = Promise.resolve()
let release = () => {}

/** Hold the queue while photos are deleted or restored. */
export function holdLists() {
  changes++
  if (holds++ === 0) idle = new Promise((resolve) => (release = resolve))
  return () => {
    changes++
    if (--holds === 0) release()
  }
}

const QUERIES = {
  allPhotos: GET_PHOTOS,
  trashedPhotos: GET_TRASHED_PHOTOS,
}

type Connection = AllPhotosResponse['allPhotos']
type Data = Partial<Record<keyof typeof QUERIES, Connection>>

interface List {
  field: keyof typeof QUERIES
  variables: Record<string, unknown>
  page: boolean
  reload: boolean
  restored: number
  reported: boolean
  running?: Promise<boolean>
}

const lists = new Map<string, List>()

/** Forget what is wanted of the lists, when the session ends. */
export const resetLists = () => lists.clear()

function listFor(field: List['field'], variables: List['variables']) {
  const key = field + JSON.stringify(variables)
  let list = lists.get(key)
  if (!list) {
    list = {
      field,
      variables,
      page: false,
      reload: false,
      restored: 0,
      reported: false,
    }
    lists.set(key, list)
  }
  return list
}

/** Load the next page of a list. Resolves to false if it couldn't. */
export function loadPage(
  client: ApolloClient,
  field: List['field'],
  variables: List['variables']
) {
  const list = listFor(field, variables)
  list.page = true
  return run(client, list)
}

/** Fetch a grid again, as deep as it is paged, with room for restored photos. */
export function reloadGrid(
  client: ApolloClient,
  variables: List['variables'],
  restored: number
) {
  const list = listFor('allPhotos', variables)
  list.reload = true
  list.restored += restored
  return run(client, list)
}

/** Try again the reloads that failed. */
export function retryReloads(client: ApolloClient) {
  for (const list of lists.values()) {
    if (list.reload) run(client, list)
  }
}

function run(client: ApolloClient, list: List) {
  list.running ??= work(client, list).finally(() => {
    list.running = undefined
  })
  return list.running
}

const read = (client: ApolloClient, list: List) =>
  (
    client.cache.readQuery({
      query: QUERIES[list.field],
      variables: list.variables as never,
    }) as unknown as Data | null
  )?.[list.field]

const write = (
  client: ApolloClient,
  list: List,
  value: Connection
) =>
  client.cache.writeQuery({
    query: QUERIES[list.field],
    variables: list.variables as never,
    data: { [list.field]: value } as never,
  })

async function fetchList(
  client: ApolloClient,
  list: List,
  variables: List['variables']
) {
  const abort = new AbortController()
  const timer = setTimeout(() => abort.abort(), TIMEOUT_MS)
  try {
    const { data } = await client.query({
      query: QUERIES[list.field],
      variables: variables as never,
      fetchPolicy: 'no-cache',
      context: {
        // A request already in flight may predate a change
        queryDeduplication: false,
        fetchOptions: { signal: abort.signal },
      },
    })
    return (data as unknown as Data)[list.field]!
  } finally {
    clearTimeout(timer)
  }
}

// A reload goes before a page, which would otherwise start from the wrong place
async function work(client: ApolloClient, list: List) {
  while (list.reload || list.page) {
    // A delete that never answers mustn't stop paging
    await Promise.race([
      idle,
      new Promise((resolve) => setTimeout(resolve, TIMEOUT_MS)),
    ])
    const started = changes
    const { reload } = list
    const shown = read(client, list)
    if (!shown || (!reload && !shown.pageInfo.hasNextPage)) {
      // Dropped from the cache, or nothing further to load
      list.page = list.reload = false
      list.restored = 0
      break
    }
    const variables = reload
      ? {
          ...list.variables,
          first: Math.max(
            shown.edges.length + list.restored,
            PHOTOS_PER_PAGE
          ),
        }
      : { ...list.variables, after: shown.pageInfo.endCursor }

    let answer
    try {
      answer = await fetchList(client, list, variables)
    } catch (error) {
      console.error(error)
      fail(client, list)
      return false
    }
    // Ask once more: only another change can make this repeat
    if (changes !== started) continue

    const now = read(client, list)
    if (reload) {
      list.reload = false
      list.restored = 0
      if (now) write(client, list, answer)
    } else {
      list.page = false
      // Replaced meanwhile, say by removing photos from an album
      if (now?.pageInfo.endCursor === shown.pageInfo.endCursor) {
        write(client, list, {
          ...answer,
          edges: [...now.edges, ...answer.edges],
        })
      }
    }
    list.reported = false
  }
  return true
}

// What is on screen stays. A reload stays wanted, for scrolling or the next
// change to try again.
function fail(client: ApolloClient, list: List) {
  // Signing out empties the cache, which rejects requests still in flight
  if (!getAccessToken()) return resetLists()
  list.page = false
  if (!list.reported) {
    list.reported = true
    addToast(
      list.reload ? "Couldn't refresh your photos" : "Couldn't load more photos"
    )
  }
  const shown = list.reload && read(client, list)
  // There are restored photos still to show, so scrolling has to reach here
  if (shown) {
    write(client, list, {
      ...shown,
      pageInfo: { ...shown.pageInfo, hasNextPage: true },
    })
  }
}
