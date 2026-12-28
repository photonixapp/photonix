import {
  ArrowLeft,
  RotateCcw,
  RotateCw,
  Download,
  Info,
  Loader2,
  ScanSearch,
  Trash2,
  X,
} from 'lucide-react'

interface PhotoToolbarProps {
  onBack: () => void
  onRotateCW: () => void
  onRotateCCW: () => void
  // Null when the photo has no download
  download: { pending: boolean; onClick: () => void } | null
  showInfo: boolean
  onToggleInfo: () => void
  onDelete: () => void
  // Set when deeper zoom needs the original fetched (a remote photo)
  loadOriginal?: { pending: boolean; onClick: () => void }
}

export function PhotoToolbar({
  onBack,
  onRotateCW,
  onRotateCCW,
  download,
  showInfo,
  onToggleInfo,
  onDelete,
  loadOriginal,
}: PhotoToolbarProps) {
  return (
    <div data-testid="photo-toolbar" className="absolute top-0 left-0 right-0 z-50 flex items-center justify-between p-3">
      {/* Left side - Back button */}
      <button
        onClick={onBack}
        className="p-2 text-white/90 hover:text-white transition-colors cursor-pointer"
        title="Press [Esc] to go back"
      >
        <ArrowLeft className="w-7 h-7" />
      </button>

      {/* Right side - Action icons */}
      <div className="flex items-center gap-1">
        <button
          onClick={onRotateCCW}
          className="p-2 text-white/90 hover:text-white transition-colors cursor-pointer"
          title="Rotate counter-clockwise"
        >
          <RotateCcw className="w-6 h-6" />
        </button>

        <button
          onClick={onRotateCW}
          className="p-2 text-white/90 hover:text-white transition-colors cursor-pointer"
          title="Rotate clockwise"
        >
          <RotateCw className="w-6 h-6" />
        </button>

        {loadOriginal && (
          <button
            onClick={loadOriginal.onClick}
            disabled={loadOriginal.pending}
            aria-label={loadOriginal.pending ? 'Loading original' : 'Load original'}
            className="flex items-center gap-2 p-2 sm:px-3 sm:py-1.5 mr-1 rounded-md text-sm whitespace-nowrap text-white/90 hover:text-white bg-white/10 hover:bg-white/20 disabled:opacity-70 disabled:cursor-default transition-colors cursor-pointer"
            title="Fetch the full-resolution file for deeper zoom"
            data-testid="load-original"
          >
            {loadOriginal.pending ? (
              <Loader2 className="w-5 h-5 sm:w-4 sm:h-4 animate-spin" />
            ) : (
              <ScanSearch className="w-5 h-5 sm:w-4 sm:h-4" />
            )}
            <span className="hidden sm:inline">
              {loadOriginal.pending ? 'Loading original…' : 'Load original'}
            </span>
          </button>
        )}

        {download && (
          <button
            onClick={download.onClick}
            disabled={download.pending}
            aria-label={download.pending ? 'Preparing download' : 'Download original'}
            className="p-2 text-white/90 hover:text-white disabled:opacity-70 disabled:cursor-default transition-colors cursor-pointer"
            title={download.pending ? 'Preparing your download…' : 'Download original'}
            data-testid="download-original"
          >
            {download.pending ? (
              <Loader2 className="w-6 h-6 animate-spin" />
            ) : (
              <Download className="w-6 h-6" />
            )}
          </button>
        )}

        <button
          onClick={onDelete}
          className="p-2 text-white/90 hover:text-white transition-colors cursor-pointer"
          title="Delete photo"
          data-testid="delete-photo"
        >
          <Trash2 className="w-6 h-6" />
        </button>

        <button
          onClick={onToggleInfo}
          className="p-2 text-white/90 hover:text-white transition-colors cursor-pointer ml-3"
          title="Press [I] to toggle info panel"
        >
          {showInfo ? (
            <X className="w-6 h-6" />
          ) : (
            <Info className="w-6 h-6" />
          )}
        </button>
      </div>
    </div>
  )
}
