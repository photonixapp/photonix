import { useEffect } from 'react'
import { useQuery } from '@apollo/client/react'
import { TileLayer, useMap } from 'react-leaflet'
import { ENVIRONMENT } from '../../lib/auth/graphql'
import { sanitizeAttribution } from './attribution'

const DEFAULT_STYLE_URL = 'https://tiles.openfreemap.org/styles/dark'
const DEFAULT_STYLE_ATTRIBUTION =
  '<a href="https://openfreemap.org">OpenFreeMap</a> <a href="https://www.openmaptiles.org/">&copy; OpenMapTiles</a> Data from <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
const DEFAULT_RASTER_ATTRIBUTION =
  '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'

function hasWebGL2(): boolean {
  const gl = document.createElement('canvas').getContext('webgl2')
  gl?.getExtension('WEBGL_lose_context')?.loseContext()
  return !!gl
}

// A MapLibre style drawn inside the Leaflet map. MapLibre is large, so it is
// only downloaded once a map needs it.
function VectorLayer({ url, attribution }: { url: string; attribution: string }) {
  const map = useMap()

  useEffect(() => {
    // MapLibre needs WebGL2. Without it the markers sit on a plain background.
    if (!hasWebGL2()) return

    let cancelled = false
    let remove: (() => void) | undefined
    // The map can be destroyed before this effect is cleaned up.
    const cancel = () => {
      cancelled = true
    }
    map.on('unload', cancel)

    import('./vectorLayer')
      .then(({ addVectorLayer }) => {
        if (!cancelled) remove = addVectorLayer(map, url, attribution)
      })
      .catch((error) => console.warn('Map background unavailable', error))

    return () => {
      cancel()
      map.off('unload', cancel)
      remove?.()
    }
  }, [map, url, attribution])

  return null
}

// The map background: OpenFreeMap unless the operator has set MAP_TILES_URL.
export function BaseLayer({ compactAttribution }: { compactAttribution: boolean }) {
  const map = useMap()
  const { data } = useQuery(ENVIRONMENT)

  useEffect(() => {
    if (compactAttribution) map.attributionControl?.setPrefix(false)
  }, [map, compactAttribution])

  // Wait, so an operator's override never causes requests to the default.
  if (!data) return null

  const url = data.environment?.mapTilesUrl || DEFAULT_STYLE_URL
  const attribution = data.environment?.mapTilesAttribution || ''

  if (url.includes('{z}')) {
    // Leaflet throws while rendering if it can't fill a placeholder.
    const unknown = url.match(/\{(?!(?:s|z|x|y|-y|r)\})[^}]*\}/)
    if (unknown) {
      console.warn(`Map background unavailable: MAP_TILES_URL contains ${unknown[0]}`)
      return null
    }
    return (
      <TileLayer
        key={url}
        url={url}
        attribution={sanitizeAttribution(attribution || DEFAULT_RASTER_ATTRIBUTION)}
      />
    )
  }

  return (
    <VectorLayer
      url={url}
      attribution={
        attribution || (url === DEFAULT_STYLE_URL ? DEFAULT_STYLE_ATTRIBUTION : '')
      }
    />
  )
}
