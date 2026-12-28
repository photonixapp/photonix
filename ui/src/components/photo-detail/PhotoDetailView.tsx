import { useState, useCallback, useRef, useEffect } from 'react'
import { useMutation, useApolloClient } from '@apollo/client/react'
import { useNavigate } from '@tanstack/react-router'
import { PhotoToolbar } from './PhotoToolbar'
import { PhotoCarousel, useCarouselNavigation } from './PhotoCarousel'
import { NavigationArrows } from './NavigationArrows'
import { PhotoInfoSidebar } from './PhotoInfoSidebar'
import { FullscreenButton } from './FullscreenButton'
import { useKeyboardShortcuts } from './hooks/useKeyboardShortcuts'
import { useImageRotation } from './hooks/useImageRotation'
import { useCurrentPhotoData } from './hooks/useCurrentPhotoData'
import { useOptimalResolution } from './hooks/useOptimalResolution'
import { usePhotoListStore } from '../../lib/photos/photo-list-store'
import { UPDATE_PHOTO_RATING } from '../../lib/photos/graphql'
import { LOAD_ORIGINAL } from '../../lib/photos/detail-graphql'
import { downloadOriginal } from '../../lib/photos/download'
import { SET_PHOTOS_DELETED } from '../../lib/photos/batch-graphql'
import { addToast } from '../../lib/ui/store'
import type { PhotoDetail } from '../../lib/photos/detail-types'

const LOAD_ORIGINAL_POLL_MS = 1500
// About five minutes: a raw original can take a while to fetch and convert
const LOAD_ORIGINAL_MAX_POLLS = 200

interface PhotoDetailViewProps {
  photo: PhotoDetail
}

export function PhotoDetailView({ photo }: PhotoDetailViewProps) {
  const navigate = useNavigate()
  const carouselRef = useRef<HTMLDivElement>(null)
  const resolution = useOptimalResolution()


  const [showInfo, setShowInfo] = useState(false)
  const [showToolbar, setShowToolbar] = useState(true)
  const [showNavArrows, setShowNavArrows] = useState(false)
  const [showPeopleBoxes, setShowPeopleBoxes] = useState(() => {
    const stored = localStorage.getItem('showPeopleBoxes')
    return stored !== null ? stored === 'true' : true
  })
  const [showObjectBoxes, setShowObjectBoxes] = useState(() => {
    const stored = localStorage.getItem('showObjectBoxes')
    return stored !== null ? stored === 'true' : true
  })
  const [localRating, setLocalRating] = useState(photo.starRating)

  // Track current photo for carousel (may differ from URL during swipe)
  const [currentPhotoId, setCurrentPhotoId] = useState(photo.id)

  // Fetch metadata for the current carousel photo (for sidebar and bounding boxes)
  const { photo: currentPhoto, refetch: refetchCurrentPhoto } = useCurrentPhotoData(currentPhotoId, photo)

  // Update localRating when navigating to a different photo
  useEffect(() => {
    setLocalRating(currentPhoto.starRating)
  }, [currentPhoto.id, currentPhoto.starRating])

  // Refetch any mounted filter facets so the Rating range reflects the change.
  const [updateRating] = useMutation(UPDATE_PHOTO_RATING, {
    refetchQueries: ['FilterFacets'],
  })

  const { hasPrev, hasNext, rotationsByPhotoId, updateRotation } = usePhotoListStore()

  // Carousel navigation (smooth scrolling)
  const { scrollToPrev, scrollToNext } = useCarouselNavigation(carouselRef)

  // Callback to update rotation in the store when user rotates
  const handleRotationChange = useCallback((newRotation: number) => {
    updateRotation(photo.id, newRotation)
  }, [photo.id, updateRotation])

  const {
    totalRotation,
    rotateClockwise,
    rotateCounterClockwise,
  } = useImageRotation({
    photoFileId: photo.baseFileId,
    initialRotation: photo.rotation,
    initialUserRotation: photo.userRotation,
    onRotationChange: handleRotationChange,
  })

  const goToHome = useCallback(() => {
    navigate({ to: '/' })
  }, [navigate])

  // Soft-delete the current photo, then return to the grid. The grid's Photos
  // query is only refetchable once it's mounted again, so refetch after the
  // navigation completes.
  const [setPhotosDeleted] = useMutation(SET_PHOTOS_DELETED)
  const client = useApolloClient()
  const handleDelete = useCallback(async () => {
    if (!window.confirm('Delete this photo?')) return
    try {
      const result = await setPhotosDeleted({
        variables: { photoIds: currentPhoto.id },
      })
      if (result.data?.setPhotosDeleted.ok) {
        addToast('Photo deleted', 'success')
        await navigate({ to: '/' })
        void client.refetchQueries({ include: ['Photos'] })
      } else {
        addToast("Couldn't delete photo")
      }
    } catch {
      addToast("Couldn't delete photo")
    }
  }, [currentPhoto.id, setPhotosDeleted, navigate, client])

  // Deep zoom of a remote photo stops at its working copy until the original
  // is fetched. The server queues the fetch and answers at once, so ask again
  // until it says it is done.
  const [loadingOriginalId, setLoadingOriginalId] = useState<string | null>(null)
  const [tileVersions, setTileVersions] = useState<Record<string, number>>({})
  const mountedRef = useRef(true)
  // The photo on screen, read inside the polling loop so it stops on a swipe
  // (tracks the requested id: currentPhoto.id only changes once the new
  // photo's data has loaded)
  const currentIdRef = useRef(currentPhotoId)
  useEffect(() => {
    currentIdRef.current = currentPhotoId
  }, [currentPhotoId])
  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const fullDimension = Math.max(currentPhoto.width, currentPhoto.height)
  const tileCap =
    currentPhoto.tileMaxDimension != null && currentPhoto.tileMaxDimension < fullDimension
      ? currentPhoto.tileMaxDimension
      : undefined

  const handleLoadOriginal = useCallback(async () => {
    const photoId = currentPhoto.id
    setLoadingOriginalId(photoId)
    try {
      for (let attempt = 0; attempt < LOAD_ORIGINAL_MAX_POLLS; attempt++) {
        if (!mountedRef.current || currentIdRef.current !== photoId) return
        const result = await client.mutate({ mutation: LOAD_ORIGINAL, variables: { photoId } })
        const data = result.data?.loadOriginal
        if (!mountedRef.current || currentIdRef.current !== photoId) return
        if (!data?.ok) throw new Error('load failed')
        if (!data.pending) {
          setTileVersions((prev) => ({ ...prev, [photoId]: (prev[photoId] ?? 0) + 1 }))
          refetchCurrentPhoto()
          return
        }
        await new Promise((resolve) => setTimeout(resolve, LOAD_ORIGINAL_POLL_MS))
      }
      throw new Error('load timed out')
    } catch {
      if (mountedRef.current && currentIdRef.current === photoId) addToast("Couldn't load the original. Try again.")
    } finally {
      if (mountedRef.current) setLoadingOriginalId((id) => (id === photoId ? null : id))
    }
  }, [currentPhoto.id, client, refetchCurrentPhoto])

  // Ids of the photos whose download is being prepared. Swiping away doesn't
  // cancel a download; leaving the photo view does.
  const [downloadingIds, setDownloadingIds] = useState<string[]>([])
  const handleDownload = useCallback(async () => {
    const { id, downloadUrl } = currentPhoto
    if (!downloadUrl) return
    setDownloadingIds((ids) => [...ids, id])
    try {
      await downloadOriginal(downloadUrl, () => !mountedRef.current)
    } catch {
      if (mountedRef.current) addToast("Couldn't download the original. Try again in a few minutes.")
    } finally {
      if (mountedRef.current) setDownloadingIds((ids) => ids.filter((other) => other !== id))
    }
  }, [currentPhoto])

  const toggleInfo = useCallback(() => {
    setShowInfo((prev) => !prev)
  }, [])

  const togglePeopleBoxes = useCallback(() => {
    setShowPeopleBoxes((prev) => {
      const newValue = !prev
      localStorage.setItem('showPeopleBoxes', String(newValue))
      return newValue
    })
  }, [])

  const toggleObjectBoxes = useCallback(() => {
    setShowObjectBoxes((prev) => {
      const newValue = !prev
      localStorage.setItem('showObjectBoxes', String(newValue))
      return newValue
    })
  }, [])

  const handleViewerClick = useCallback(() => {
    if (showInfo) {
      setShowInfo(false)
    } else {
      setShowToolbar((prev) => !prev)
    }
  }, [showInfo])

  const handleRatingChange = useCallback(
    (newRating: number) => {
      setLocalRating(newRating)
      updateRating({
        variables: { photoId: currentPhoto.id, starRating: newRating },
      }).catch(() => {
        setLocalRating(currentPhoto.starRating)
        addToast("Couldn't save rating")
      })
    },
    [currentPhoto.id, currentPhoto.starRating, updateRating]
  )

  // Handle photo change from carousel (swipe or scroll)
  // Update URL so refreshing shows the correct photo, but the route component
  // is smart enough to not refetch when the photo is in the carousel
  const handlePhotoChange = useCallback((newPhotoId: string) => {
    setCurrentPhotoId(newPhotoId)
    // Update URL in browser history - the route component will detect this is a
    // carousel navigation and skip refetching
    window.history.replaceState(null, '', `/photo/${newPhotoId}`)
  }, [])

  // Keyboard shortcuts - use carousel scroll for prev/next
  useKeyboardShortcuts({
    onEscape: goToHome,
    onPrev: scrollToPrev,
    onNext: scrollToNext,
    onTogglePeopleBoxes: togglePeopleBoxes,
    onToggleObjectBoxes: toggleObjectBoxes,
    onToggleInfo: toggleInfo,
  })

  return (
    <div
      className="fixed inset-0 bg-[#1d1d1d] flex"
      onMouseMove={() => setShowNavArrows(true)}
      onMouseLeave={() => setShowNavArrows(false)}
    >
      {/* Toolbar - z-50 to appear above sidebar (z-40) */}
      {showToolbar && (
        <PhotoToolbar
          onBack={goToHome}
          onRotateCW={rotateClockwise}
          onRotateCCW={rotateCounterClockwise}
          download={
            currentPhoto.downloadUrl
              ? { pending: downloadingIds.includes(currentPhoto.id), onClick: handleDownload }
              : null
          }
          showInfo={showInfo}
          onToggleInfo={toggleInfo}
          onDelete={handleDelete}
          loadOriginal={
            tileCap !== undefined
              ? { pending: loadingOriginalId === currentPhoto.id, onClick: handleLoadOriginal }
              : undefined
          }
        />
      )}

      {/* Main photo area - z-30 keeps it below sidebar (z-40) */}
      <div className="flex-1 relative overflow-hidden z-30">
        {/* Photo carousel with swipe support */}
        <PhotoCarousel
          ref={carouselRef}
          currentPhotoId={currentPhotoId}
          rotation={totalRotation}
          rotationsByPhotoId={rotationsByPhotoId}
          onPhotoChange={handlePhotoChange}
          onClick={handleViewerClick}
          personTags={currentPhoto.personTags}
          objectTags={currentPhoto.objectTags}
          showPeopleBoxes={showPeopleBoxes}
          showObjectBoxes={showObjectBoxes}
          tagsPhotoId={currentPhoto.id}
          onRefetch={refetchCurrentPhoto}
          tileCap={tileCap}
          tileVersion={tileVersions[currentPhoto.id] ?? 0}
        />

        {/* Navigation arrows */}
        <NavigationArrows
          onPrev={scrollToPrev}
          onNext={scrollToNext}
          hasPrev={hasPrev()}
          hasNext={hasNext()}
          visible={showNavArrows || showToolbar}
        />

        {/* Fullscreen button */}
        <FullscreenButton />
      </div>

      {/* Info sidebar */}
      <PhotoInfoSidebar
        photo={{ ...currentPhoto, starRating: localRating }}
        show={showInfo}
        showPeopleBoxes={showPeopleBoxes}
        showObjectBoxes={showObjectBoxes}
        onTogglePeopleBoxes={togglePeopleBoxes}
        onToggleObjectBoxes={toggleObjectBoxes}
        onRatingChange={handleRatingChange}
        onTagsUpdated={refetchCurrentPhoto}
        resolution={resolution}
      />
    </div>
  )
}
