import { useCallback, useLayoutEffect, useRef } from 'react'

/** A function which never changes identity but runs the latest `fn`. */
export function useStableCallback<A extends unknown[], R>(fn: (...args: A) => R) {
  const latest = useRef(fn)
  useLayoutEffect(() => {
    latest.current = fn
  })
  return useCallback((...args: A) => latest.current(...args), [])
}
