import { useState, useCallback } from 'react'
import { Star } from 'lucide-react'

interface StarRatingProps {
  rating: number
  onRatingChange?: (rating: number) => void
  size?: 'sm' | 'lg'
  alwaysShow?: boolean
}

export function StarRating({
  rating,
  onRatingChange,
  size = 'sm',
  alwaysShow = false,
}: StarRatingProps) {
  const [hoveredRating, setHoveredRating] = useState<number | null>(null)
  const [isHovering, setIsHovering] = useState(false)

  const displayRating = hoveredRating ?? rating
  const starSize = size === 'sm' ? 'w-3.5 h-3.5' : 'w-5 h-5'
  const isVisible = alwaysShow || rating > 0 || isHovering

  const handleMouseEnter = useCallback(
    (index: number) => {
      if (onRatingChange) {
        setHoveredRating(index)
        setIsHovering(true)
      }
    },
    [onRatingChange]
  )

  const handleMouseLeave = useCallback(() => {
    setHoveredRating(null)
    setIsHovering(false)
  }, [])

  const handleClick = useCallback(
    (index: number, e: React.MouseEvent) => {
      e.stopPropagation()
      e.preventDefault()
      if (onRatingChange) {
        // Drop the hover preview so the stars show the new rating at once
        // (touch gets no mouseleave after a tap)
        setHoveredRating(null)
        onRatingChange(rating === index ? 0 : index)
      }
    },
    [rating, onRatingChange]
  )

  // The rating action fires on mousedown; the browser still emits a click
  // afterwards which would bubble to the thumbnail and open the photo, so
  // swallow it here
  const swallowClick = useCallback((e: React.MouseEvent) => {
    if (onRatingChange) {
      e.stopPropagation()
      e.preventDefault()
    }
  }, [onRatingChange])

  // Always render so hover area exists, but control visibility via opacity
  return (
    <div
      data-testid="star-rating"
      className={`flex gap-0.5 cursor-pointer transition-opacity duration-150 drop-shadow-[1px_1px_0px_black] ${
        isVisible ? 'opacity-100' : 'opacity-0'
      }`}
      onMouseLeave={handleMouseLeave}
    >
      {[1, 2, 3, 4, 5].map((i) => {
        const star = (
          <Star
            key={i}
            className={`${starSize} ${
              displayRating >= i
                ? 'fill-white text-white'
                : 'fill-transparent text-white/70'
            }`}
          />
        )
        // Read-only stars must let presses reach the thumbnail underneath
        // (disabled buttons would swallow them)
        if (!onRatingChange) return star
        return (
          <button
            key={i}
            type="button"
            className="flex cursor-pointer rounded-sm"
            aria-label={`Rate ${i} star${i === 1 ? '' : 's'}`}
            aria-pressed={rating === i}
            // Thumbnails would otherwise add five tab stops per photo
            tabIndex={alwaysShow ? 0 : -1}
            onMouseEnter={() => handleMouseEnter(i)}
            onMouseDown={(e) => handleClick(i, e)}
            onClick={(e) => {
              // detail is 0 when the click comes from Enter or Space
              if (e.detail === 0) handleClick(i, e)
              else swallowClick(e)
            }}
          >
            {star}
          </button>
        )
      })}
    </div>
  )
}
