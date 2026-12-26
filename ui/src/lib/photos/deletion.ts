import type { ApolloClient } from '@apollo/client/core'
import type { Reference } from '@apollo/client/utilities'
import { SET_PHOTOS_DELETED } from './batch-graphql'
import { GET_PHOTOS } from './graphql'
import { holdLists, reloadGrid, retryReloads } from './list-queue'
import { addToast } from '../ui/store'

/** Move photos to Trash, offering to undo it. */
export async function deletePhotos(client: ApolloClient, ids: string[]) {
  const release = holdLists()
  try {
    const ok = await setDeleted(client, ids, true)
    if (ok) {
      removeFromLists(client, new Set(ids))
      addToast(`${describe(ids)} deleted`, 'success', {
        label: 'Undo',
        onClick: () => restorePhotos(client, ids),
      })
      retryReloads(client)
    } else {
      addToast(`Couldn't delete ${describe(ids).toLowerCase()}`)
    }
    return ok
  } finally {
    release()
  }
}

export async function restorePhotos(client: ApolloClient, ids: string[]) {
  const release = holdLists()
  try {
    const ok = await setDeleted(client, ids, false)
    if (ok) {
      addToast(`${describe(ids)} restored`, 'success')
      returnToLists(client, new Set(ids))
    } else {
      addToast(`Couldn't restore ${describe(ids).toLowerCase()}`)
    }
    return ok
  } finally {
    release()
  }
}

const describe = (ids: string[]) =>
  ids.length === 1 ? 'Photo' : `${ids.length} photos`

async function setDeleted(
  client: ApolloClient,
  ids: string[],
  deleted: boolean
) {
  try {
    const result = await client.mutate({
      mutation: SET_PHOTOS_DELETED,
      variables: { photoIds: ids.join(','), deleted },
    })
    if (!result.data?.setPhotosDeleted.ok) return false
  } catch {
    return false
  }
  // Together, or each photo would redraw whatever is on screen
  client.cache.batch({
    update(cache) {
      for (const id of ids) {
        cache.modify({
          id: cache.identify({ __typename: 'PhotoNode', id }),
          fields: { deleted: () => deleted },
        })
      }
    },
  })
  return true
}

interface Edge {
  node: Reference
}

interface Connection {
  pageInfo?: { endCursor: string | null; hasNextPage: boolean }
  edges: readonly Edge[]
}

type ReadId = (edge: Edge) => string

// The server's cursors are offsets, so they move when a list changes length
const withEdges = (list: Connection, edges: Edge[]): Connection => ({
  ...list,
  edges,
  ...(list.pageInfo && {
    pageInfo: {
      ...list.pageInfo,
      endCursor: btoa(`arrayconnection:${edges.length - 1}`),
    },
  }),
})

function without(list: Connection, ids: Set<string>, readId: ReadId) {
  const edges = list.edges.filter((edge) => !ids.has(readId(edge)))
  return edges.length === list.edges.length ? list : withEdges(list, edges)
}

/** Take deleted photos out of the cached lists, without fetching anything. */
function removeFromLists(client: ApolloClient, ids: Set<string>) {
  client.cache.batch({
    update(cache) {
      cache.modify({
        fields: {
          allPhotos(existing, { readField }) {
            return without(
              existing as unknown as Connection,
              ids,
              (edge) => readField('id', edge.node)!
            ) as never
          },
          mapPhotos(existing, { readField }) {
            return without(
              existing as unknown as Connection,
              ids,
              (edge) => readField('id', edge.node)!
            ) as never
          },
          semanticSearchPhotos(existing, { readField }) {
            const results = existing as unknown as { photo: Reference }[]
            return results.filter(
              (r) => !ids.has(readField('id', r.photo)!)
            ) as never
          },
        },
      })
      for (const fieldName of ['trashedPhotos', 'albumList', 'photosAround']) {
        cache.evict({ fieldName })
      }
    },
  })
}

/**
 * Where restored photos belong is for the server to say: lists off screen are
 * dropped, and grids on screen are fetched again behind what they show.
 */
function returnToLists(client: ApolloClient, ids: Set<string>) {
  const onScreen = [...client.getObservableQueries('active')]
  const grids = onScreen
    .filter((query) => query.queryName === 'Photos')
    .map((query) => {
      const variables = query.variables as GridVariables
      return {
        variables,
        data: client.cache.readQuery({ query: GET_PHOTOS, variables }),
      }
    })

  client.cache.batch({
    update(cache) {
      cache.modify({
        fields: {
          allPhotos: (_existing, { DELETE }) => DELETE,
          trashedPhotos(existing, { readField }) {
            return without(
              existing as unknown as Connection,
              ids,
              (edge) => readField('id', edge.node)!
            ) as never
          },
        },
      })
      for (const fieldName of ['mapPhotos', 'albumList', 'photosAround']) {
        cache.evict({ fieldName })
      }
      for (const { variables, data } of grids) {
        if (data) cache.writeQuery({ query: GET_PHOTOS, variables, data })
      }
    },
  })

  for (const { variables, data } of grids) {
    if (data) reloadGrid(client, { ...variables }, ids.size)
  }
  for (const query of onScreen) {
    // A first page still on its way would list the restored photos as deleted
    const stale =
      (query.queryName === 'TrashedPhotos' || query.queryName === 'Photos') &&
      query.getCurrentResult().loading
    if (query.queryName === 'SemanticSearchPhotos' || stale) {
      query.refetch()?.catch(console.error)
    }
  }
}

interface GridVariables {
  filters: string
  first: number
}
