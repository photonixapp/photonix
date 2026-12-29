import { useCallback, useMemo, useState } from 'react'
import { useApolloClient, useQuery } from '@apollo/client/react'
import { X } from 'lucide-react'
import { Thumbnail } from '../thumbnails/Thumbnail'
import { useKeyboardSelection } from '../thumbnails/hooks/useKeyboardSelection'
import { useInfiniteScroll } from '../thumbnails/hooks/useInfiniteScroll'
import { Button } from '../ui/app-button'
import { useLibrariesStore } from '../../lib/libraries'
import { useStableCallback } from '../../lib/use-stable-callback'
import { useScrollRestoration } from '../../lib/scroll-restoration'
import { GET_TRASHED_PHOTOS, PHOTOS_PER_PAGE } from '../../lib/photos/graphql'
import { restorePhotos } from '../../lib/photos/deletion'
import { loadPage } from '../../lib/photos/list-queue'

/** The active library's deleted photos. Every click selects, for Restore. */
export function TrashGrid() {
  const { activeLibraryId } = useLibrariesStore()
  const client = useApolloClient()
  const [grid, setGrid] = useState<HTMLUListElement | null>(null)
  const [selectedIds, setSelectedIds] = useState<string[]>([])
  const [lastSelectedId, setLastSelectedId] = useState<string | null>(null)
  const [restoring, setRestoring] = useState(false)

  const { data, loading, error } = useQuery(GET_TRASHED_PHOTOS, {
    variables: { libraryId: activeLibraryId!, first: PHOTOS_PER_PAGE },
    skip: !activeLibraryId,
    // So that a refetch after a restore replaces a request already in flight
    context: { queryDeduplication: false },
  })

  const photos = useMemo(
    () =>
      (data?.trashedPhotos.edges ?? []).map(({ node }) => ({
        ...node,
        thumbnailUrl: `/thumbnailer/photo/256x256_cover_q50/${node.id}/`,
      })),
    [data]
  )

  const clearSelection = useCallback(() => {
    setSelectedIds([])
    setLastSelectedId(null)
  }, [])
  const selectAll = useCallback(() => {
    setSelectedIds(photos.map((p) => p.id))
  }, [photos])
  useKeyboardSelection({
    onSelectAll: selectAll,
    onClearSelection: clearSelection,
  })

  // Shift+click selects from the last clicked photo to this one
  const select = useStableCallback((id: string, e: React.MouseEvent) => {
    const ids = photos.map((p) => p.id)
    const from = lastSelectedId ? ids.indexOf(lastSelectedId) : -1
    const to = ids.indexOf(id)
    setSelectedIds((prev) => {
      if (e.shiftKey && from !== -1) {
        const between = ids.slice(Math.min(from, to), Math.max(from, to) + 1)
        return [...new Set([...prev, ...between])]
      }
      return prev.includes(id)
        ? prev.filter((s) => s !== id)
        : [...prev, id]
    })
    setLastSelectedId(id)
  })

  const restore = async () => {
    setRestoring(true)
    if (await restorePhotos(client, selectedIds)) clearSelection()
    setRestoring(false)
  }

  const hasNextPage = data?.trashedPhotos.pageInfo.hasNextPage ?? false

  const loadMore = useCallback(
    () =>
      loadPage(client, 'trashedPhotos', {
        libraryId: activeLibraryId!,
        first: PHOTOS_PER_PAGE,
      }),
    [client, activeLibraryId]
  )

  const sentinelRef = useInfiniteScroll({
    hasNextPage,
    isFetching: loading,
    onLoadMore: loadMore,
  })

  useScrollRestoration(grid, {
    count: photos.length,
    settled: !!data && !loading,
    hasNextPage,
  })

  if (!activeLibraryId) {
    return (
      <div className="p-10 text-neutral-400">Select a library to view Trash.</div>
    )
  }

  if (error) {
    return (
      <div className="p-10 text-neutral-400">
        Couldn’t load Trash: {error.message}
      </div>
    )
  }

  // All those loaded can be restored with more still to page in
  if (data && photos.length === 0 && !hasNextPage) {
    return (
      <div className="p-10 text-neutral-400 max-sm:p-5" data-testid="trash-empty">
        Trash is empty. Photos you delete appear here.
      </div>
    )
  }

  return (
    <>
      <ul
        ref={setGrid}
        className="m-0 p-10 grid grid-cols-[repeat(auto-fill,minmax(110px,1fr))] gap-5 max-md:p-5 max-md:grid-cols-[repeat(auto-fill,minmax(100px,1fr))] max-sm:p-2.5 max-sm:grid-cols-[repeat(auto-fill,minmax(90px,1fr))] max-sm:gap-2.5"
        data-testid="trash-grid"
      >
        {photos.map((photo) => (
          <Thumbnail
            key={photo.id}
            photo={photo}
            isSelected={selectedIds.includes(photo.id)}
            isSelectable
            onMouseDown={select}
          />
        ))}

        <div ref={sentinelRef} className="h-px" aria-hidden="true" />
      </ul>

      {selectedIds.length > 0 && (
        <div className="fixed bottom-24 right-6 z-20 flex items-center gap-2">
          <span className="rounded-full bg-black/60 px-3 py-1 text-sm text-white">
            {selectedIds.length} selected
          </span>
          <button
            onClick={clearSelection}
            className="flex h-10 w-10 items-center justify-center rounded-full bg-neutral-800 text-white shadow-lg hover:bg-neutral-700"
            aria-label="Clear selection"
          >
            <X className="h-5 w-5" />
          </button>
          <Button
            onClick={restore}
            isLoading={restoring}
            className="h-12 rounded-full px-6 shadow-lg"
            data-testid="trash-restore"
          >
            Restore
          </Button>
        </div>
      )}
    </>
  )
}
