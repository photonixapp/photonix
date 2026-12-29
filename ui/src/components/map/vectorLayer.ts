// Loaded on demand by BaseLayer, to keep MapLibre out of the main bundle.
import type L from 'leaflet'
import { maplibreGL } from '@maplibre/maplibre-gl-leaflet'
import { setWorkerUrl } from 'maplibre-gl'
import workerUrl from 'maplibre-gl/dist/maplibre-gl-worker.mjs?worker&url'
import 'maplibre-gl/dist/maplibre-gl.css'
import { sanitizeAttribution } from './attribution'

setWorkerUrl(workerUrl)

// Adds a MapLibre style as a Leaflet layer and returns a function removing it.
// With a blank attribution, the credits declared by the style's sources show.
export function addVectorLayer(map: L.Map, style: string, attribution: string): () => void {
  // Attribution is handled here rather than by the binding, to sanitise it.
  const layer = maplibreGL({ style, attributionControl: false })
  try {
    layer.addTo(map)
  } catch (error) {
    // Half added: there is no MapLibre map for its normal teardown to remove.
    layer.onRemove = () => {
      layer.getContainer().remove()
      return layer
    }
    layer.remove()
    throw error
  }

  let credit = ''
  const showCredit = (html: string) => {
    credit = sanitizeAttribution(html)
    if (credit) map.attributionControl?.addAttribution(credit)
  }

  if (attribution) {
    showCredit(attribution)
  } else {
    const gl = layer.getMaplibreMap()
    gl.once('load', () => {
      const credits = Object.keys(gl.getStyle().sources).map((id) => {
        const source = gl.getSource(id) as { attribution?: string } | undefined
        return source?.attribution?.trim()
      })
      showCredit([...new Set(credits.filter(Boolean))].join(', '))
    })
  }

  return () => {
    if (credit) map.attributionControl?.removeAttribution(credit)
    layer.remove()
  }
}
