import { useState } from 'react'
import { Modal } from './Modal'
import { Button } from './app-button'

interface ConfirmDeleteDialogProps {
  count: number
  onConfirm: () => void
  onClose: () => void
}

export function ConfirmDeleteDialog({
  count,
  onConfirm,
  onClose,
}: ConfirmDeleteDialogProps) {
  const one = count === 1
  // Radix only returns focus to its own Trigger, which this dialog lacks
  const [opener] = useState(() => document.activeElement as HTMLElement | null)
  return (
    <Modal
      title={one ? 'Delete photo' : `Delete ${count} photos`}
      subtitle={
        one
          ? 'Delete this photo? It moves to Trash and the file stays on disk.'
          : `Delete ${count} photos? They move to Trash and the files stay on disk.`
      }
      onClose={onClose}
      onCloseAutoFocus={(e) => {
        e.preventDefault()
        opener?.focus()
      }}
      data-testid="confirm-delete"
    >
      <div className="flex justify-end gap-2">
        <Button variant="secondary" onClick={onClose}>
          Cancel
        </Button>
        <Button
          onClick={onConfirm}
          className="bg-red-600 text-white hover:bg-red-700"
          data-testid="confirm-delete-button"
        >
          Delete
        </Button>
      </div>
    </Modal>
  )
}
