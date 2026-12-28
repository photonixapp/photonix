import { gql } from '@apollo/client'
import type { TypedDocumentNode } from '@apollo/client'
import type {
  GetPhotoResponse,
  SaveRotationResponse,
  LoadOriginalResponse,
  EditFaceTagResponse,
  BlockFaceTagResponse,
  VerifyFaceTagResponse,
  CreateGenericTagResponse,
  RemoveGenericTagResponse,
  PhotosAroundResponse,
  PhotoFileMetadataResponse,
} from './detail-types'

// Query for full photo details
export const GET_PHOTO: TypedDocumentNode<GetPhotoResponse, { id: string }> = gql`
  query GetPhoto($id: UUID!) {
    photo(id: $id) {
      id
      width
      height
      rotation
      userRotation
      downloadUrl
      tileMaxDimension
      location
      takenAt
      aperture
      exposure
      isoSpeed
      focalLength
      flash
      meteringMode
      driveMode
      shootingMode
      starRating
      camera {
        id
        make
        model
      }
      lens {
        id
        name
      }
      locationTags {
        tag {
          id
          name
          parent {
            id
          }
        }
      }
      objectTags {
        id
        tag {
          name
        }
        positionX
        positionY
        sizeX
        sizeY
      }
      personTags {
        id
        tag {
          name
        }
        positionX
        positionY
        sizeX
        sizeY
        verified
        deleted
        showVerifyIcon
      }
      colorTags {
        tag {
          name
        }
        significance
      }
      styleTags {
        tag {
          name
        }
      }
      eventTags {
        tag {
          name
        }
      }
      genericTags {
        tag {
          id
          name
        }
      }
      photoFile {
        id
        path
      }
      baseFileId
    }
  }
`

// Mutation to save photo rotation
export const SAVE_ROTATION: TypedDocumentNode<
  SaveRotationResponse,
  { photoFileId: string; rotation: number }
> = gql`
  mutation SavePhotoFileRotation($photoFileId: ID!, $rotation: Int!) {
    savePhotofileRotation(photoFileId: $photoFileId, rotation: $rotation) {
      ok
      rotation
    }
  }
`

// Mutation to make a remote photo's full-resolution file available for deep
// zoom. Answers at once; ask again while `pending`.
export const LOAD_ORIGINAL: TypedDocumentNode<
  LoadOriginalResponse,
  { photoId: string }
> = gql`
  mutation LoadOriginal($photoId: ID!) {
    loadOriginal(photoId: $photoId) {
      ok
      pending
      tileMaxDimension
    }
  }
`

// Mutation to edit face tag name
export const EDIT_FACE_TAG: TypedDocumentNode<
  EditFaceTagResponse,
  { photoTagId: string; newName: string }
> = gql`
  mutation EditFaceTag($photoTagId: ID!, $newName: String!) {
    editFaceTag(photoTagId: $photoTagId, newName: $newName) {
      ok
    }
  }
`

// Mutation to block/reject face tag
export const BLOCK_FACE_TAG: TypedDocumentNode<
  BlockFaceTagResponse,
  { photoTagId: string }
> = gql`
  mutation BlockFaceTag($photoTagId: ID!) {
    blockFaceTag(photoTagId: $photoTagId) {
      ok
    }
  }
`

// Mutation to verify face tag
export const VERIFY_FACE_TAG: TypedDocumentNode<
  VerifyFaceTagResponse,
  { photoTagId: string }
> = gql`
  mutation VerifyFaceTag($photoTagId: ID!) {
    verifyPhoto(photoTagId: $photoTagId) {
      ok
    }
  }
`

// Mutation to create generic tag
export const CREATE_GENERIC_TAG: TypedDocumentNode<
  CreateGenericTagResponse,
  { name: string; photoId: string }
> = gql`
  mutation CreateGenericTag($name: String!, $photoId: ID!) {
    createGenericTag(name: $name, photoId: $photoId) {
      ok
      photoTagId
      tagId
      name
    }
  }
`

// Mutation to remove generic tag
export const REMOVE_GENERIC_TAG: TypedDocumentNode<
  RemoveGenericTagResponse,
  { tagId: string; photoId: string }
> = gql`
  mutation RemoveGenericTag($tagId: ID!, $photoId: ID!) {
    removeGenericTag(tagId: $tagId, photoId: $photoId) {
      ok
    }
  }
`

// Query for the full EXIF metadata dump of a photo file ("Show all")
export const GET_PHOTO_FILE_METADATA: TypedDocumentNode<
  PhotoFileMetadataResponse,
  { photoFileId: string }
> = gql`
  query PhotoFileMetadata($photoFileId: UUID) {
    photoFileMetadata(photoFileId: $photoFileId) {
      data
      ok
    }
  }
`

// Switch which file version a photo displays. The backend re-queues
// thumbnailing/classification for the new base file.
export const CHANGE_PREFERRED_PHOTO_FILE: TypedDocumentNode<
  { changePreferredPhotoFile: { ok: boolean } },
  { selectedPhotoFileId: string }
> = gql`
  mutation ChangePreferredPhotoFile($selectedPhotoFileId: ID!) {
    changePreferredPhotoFile(selectedPhotoFileId: $selectedPhotoFileId) {
      ok
    }
  }
`

// Query for photos around a specific photo (for navigation when directly landing on photo detail).
// multiFilter keeps prev/next navigation within the active search/filter context.
export const GET_PHOTOS_AROUND: TypedDocumentNode<
  PhotosAroundResponse,
  { photoId: string; count?: number; multiFilter?: string }
> = gql`
  query GetPhotosAround($photoId: UUID!, $count: Int, $multiFilter: String) {
    photosAround(photoId: $photoId, count: $count, multiFilter: $multiFilter) {
      photoIds
      rotations
      currentIndex
    }
  }
`
