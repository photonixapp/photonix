import { createFileRoute } from '@tanstack/react-router'
import { TrashGrid } from '../../../components/trash/TrashGrid'
import { useLibrariesStore } from '../../../lib/libraries'

export const Route = createFileRoute('/_authenticated/_browse/trash')({
  component: TrashPage,
})

function TrashPage() {
  const activeLibraryId = useLibrariesStore((s) => s.activeLibraryId)

  return (
    <>
      <div className="px-10 pt-5 max-md:px-5 max-sm:px-2.5">
        <h1 className="text-lg font-medium text-white">Trash</h1>
        <p className="text-sm text-neutral-400">
          Photos here are hidden from your library. Their files stay on disk.
        </p>
      </div>
      <main className="flex-grow overflow-auto pb-24">
        {/* The selection belongs to one library */}
        <TrashGrid key={activeLibraryId} />
      </main>
    </>
  )
}
