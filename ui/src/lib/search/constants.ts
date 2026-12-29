import {
  MapPin,
  Tag,
  User,
  Palette,
  Sparkles,
  Calendar,
  Camera,
  Aperture,
  Timer,
  Film,
  Focus,
  Star,
  Zap,
  Gauge,
  Layers,
  Crosshair,
  type LucideIcon,
} from 'lucide-react'
import type { FilterType } from './types'

export const FILTER_TYPE_ICONS: Record<FilterType, LucideIcon> = {
  Locations: MapPin,
  Objects: Tag,
  People: User,
  Colors: Palette,
  Styles: Sparkles,
  Events: Calendar,
  Cameras: Camera,
  Lenses: Camera,
  'Generic Tags': Tag,
  Aperture: Aperture,
  Exposure: Timer,
  'ISO Speed': Film,
  'Focal Length': Focus,
  Rating: Star,
  Flash: Zap,
  'Metering Mode': Gauge,
  'Drive Mode': Layers,
  'Shooting Mode': Crosshair,
}

// Limits on what a search holds. The address carries it, and is only read back
// within these, so the app must not exceed them either.
export const MAX_FILTERS = 100
export const MAX_TEXT = 2000
// Long, as an exposure range lists every value in it
export const MAX_FILTER_ID = 10_000

// Keyboard key names (using modern key values)
export const KEYS = {
  BACKSPACE: 'Backspace',
  TAB: 'Tab',
  ENTER: 'Enter',
  ESCAPE: 'Escape',
  ARROW_UP: 'ArrowUp',
  ARROW_DOWN: 'ArrowDown',
} as const
