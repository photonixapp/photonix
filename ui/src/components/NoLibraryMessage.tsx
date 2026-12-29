import { useQuery } from '@apollo/client/react'
import { Link } from '@tanstack/react-router'
import { GET_PROFILE } from '../lib/auth/graphql'
import { GET_ALL_LIBRARIES } from '../lib/libraries'

/** What the browse screens show while there is no active library. */
export function NoLibraryMessage() {
  const { data, error } = useQuery(GET_ALL_LIBRARIES)
  const { data: profileData } = useQuery(GET_PROFILE)

  if (error) return <p>Could not load libraries.</p>
  // With libraries, one is about to become active
  if (!profileData || data?.allLibraries?.length !== 0) return null

  return (
    <p data-testid="no-libraries">
      No libraries yet.{' '}
      {profileData.profile?.isStaff ? (
        <Link to="/settings/libraries" className="text-primary underline">
          Settings &gt; Libraries
        </Link>
      ) : (
        'Ask an admin to add you to a library.'
      )}
    </p>
  )
}
