import { useEffect, useState } from 'react'
import { useApolloClient } from '@apollo/client/react'
import { Link } from '@tanstack/react-router'
import { Trash2 } from 'lucide-react'
import { Button } from '../ui/app-button'
import { restorePhotos } from '../../lib/photos/deletion'
import { usePhotoListStore } from '../../lib/photos/photo-list-store'

/** Shown in place of the viewer for a photo that has been deleted. */
export function TrashedPhoto({ photoId }: { photoId: string }) {
  const client = useApolloClient()
  const setPhotoList = usePhotoListStore((s) => s.setPhotoList)
  const [restoring, setRestoring] = useState(false)

  // The neighbours were listed without this photo: have them fetched again,
  // whether it is restored from here or by Undo
  useEffect(() => setPhotoList([]), [setPhotoList])

  const restore = async () => {
    setRestoring(true)
    if (!(await restorePhotos(client, [photoId]))) setRestoring(false)
  }

  return (
    <div
      className="fixed inset-0 bg-[#1d1d1d] flex flex-col items-center justify-center gap-4 p-6 text-center"
      data-testid="trashed-photo"
    >
      <Trash2 className="w-10 h-10 text-white/40" />
      <h1 className="text-lg font-semibold text-white">This photo is in Trash</h1>
      <p className="max-w-sm text-sm text-neutral-400">
        It is hidden from your library. Its file stays on disk.
      </p>
      <Button onClick={restore} isLoading={restoring} data-testid="restore-photo">
        Restore
      </Button>
      <Link to="/" className="text-sm text-neutral-400 underline hover:text-white">
        Back to your photos
      </Link>
    </div>
  )
}
