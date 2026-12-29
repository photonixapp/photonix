import { gql } from '@apollo/client'
import type { TypedDocumentNode } from '@apollo/client'

// Soft-delete a set of photos (comma-separated ids).
export const SET_PHOTOS_DELETED: TypedDocumentNode<
  { setPhotosDeleted: { ok: boolean } },
  { photoIds: string; deleted: boolean }
> = gql`
  mutation SetPhotosDeleted($photoIds: String!, $deleted: Boolean) {
    setPhotosDeleted(photoIds: $photoIds, deleted: $deleted) {
      ok
    }
  }
`
