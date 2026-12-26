import { useEffect, useRef, useCallback, useState } from 'react'

interface UseInfiniteScrollOptions {
  hasNextPage: boolean
  isFetching: boolean
  /** Resolving to false waits for the user to scroll before trying again */
  onLoadMore: () => Promise<boolean>
  rootMargin?: string
}

export function useInfiniteScroll({
  hasNextPage,
  isFetching,
  onLoadMore,
  rootMargin = '1000px',
}: UseInfiniteScrollOptions) {
  const sentinelRef = useRef<HTMLDivElement>(null)
  // Whether a load is under way or has failed, for the list that onLoadMore
  // loads: another list starts afresh
  const listRef = useRef({ load: onLoadMore, busy: false, failed: false })
  // A page can be drawn before its promise resolves, when the observer's first
  // report is still ignored: observe afresh after each load
  const [loads, setLoads] = useState(0)

  const handleIntersect = useCallback(
    async (entries: IntersectionObserverEntry[]) => {
      // A busy page is told of several changes at once: the last one holds
      const entry = entries[entries.length - 1]
      if (listRef.current.load !== onLoadMore) {
        listRef.current = { load: onLoadMore, busy: false, failed: false }
      }
      // Kept, so that a late answer only marks the list it was for
      const list = listRef.current
      if (
        entry.isIntersecting &&
        !list.busy &&
        !list.failed &&
        hasNextPage &&
        !isFetching
      ) {
        list.busy = true
        try {
          if (!(await onLoadMore())) {
            list.failed = true
            // A sentinel still in view reports nothing new by itself
            const events = ['scroll', 'wheel', 'touchmove']
            const retry = () => {
              events.forEach((e) => removeEventListener(e, retry, true))
              list.failed = false
              setLoads((n) => n + 1)
            }
            events.forEach((e) => addEventListener(e, retry, true))
          }
        } finally {
          list.busy = false
          setLoads((n) => n + 1)
        }
      }
    },
    [hasNextPage, isFetching, onLoadMore]
  )

  useEffect(() => {
    const sentinel = sentinelRef.current
    if (!sentinel) return

    const observer = new IntersectionObserver(handleIntersect, {
      rootMargin,
      threshold: 0,
    })

    observer.observe(sentinel)
    return () => observer.disconnect()
  }, [handleIntersect, rootMargin, loads])

  return sentinelRef
}
