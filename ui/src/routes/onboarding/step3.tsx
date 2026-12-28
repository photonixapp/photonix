import { createFileRoute, useNavigate } from '@tanstack/react-router'
import { useMutation } from '@apollo/client/react'
import { useForm } from '@tanstack/react-form'
import { z } from 'zod'
import { OnboardingCard } from '../../components/onboarding'
import { Button, Input, Select } from '../../components/ui'
import {
  CREATE_LIBRARY_LOCAL,
  type CreateLibraryResponse,
  useOnboardingStore,
  type StorageBackend,
  getErrorMessage,
} from '../../lib/onboarding'

export const Route = createFileRoute('/onboarding/step3')({
  component: Step3CreateLibrary,
})

const step3Schema = z.object({
  libraryName: z.string().min(3, 'Library name must be at least 3 characters'),
  storageBackend: z.enum(['Lo']),
  basePath: z.string().min(1, 'Base path is required'),
})

const STORAGE_OPTIONS = [
  { value: 'Lo', label: 'Local Storage' },
]

function Step3CreateLibrary() {
  const navigate = useNavigate()
  const { userId, formData, updateFormData, setLibraryIds, setCurrentStep } =
    useOnboardingStore()

  const [createLibraryLocal, { loading: loadingLocal, error: errorLocal }] =
    useMutation<CreateLibraryResponse>(CREATE_LIBRARY_LOCAL)

  const loading = loadingLocal
  const mutationError = errorLocal

  const form = useForm({
    defaultValues: {
      libraryName: formData.libraryName || '',
      storageBackend: (formData.storageBackend || 'Lo') as StorageBackend,
      basePath: formData.basePath || '/data/photos',
    },
    validators: {
      onSubmit: step3Schema,
    },
    onSubmit: async ({ value }) => {
      try {
        const result = await createLibraryLocal({
          variables: {
            name: value.libraryName,
            backendType: value.storageBackend,
            path: value.basePath,
            userId,
          },
        })

        if (result.data?.createLibrary.hasCreatedLibrary) {
          updateFormData(value)
          setLibraryIds(
            result.data.createLibrary.libraryId,
            result.data.createLibrary.libraryPathId
          )
          setCurrentStep(4)
          navigate({ to: '/onboarding/step4' })
        }
      } catch (err) {
        console.error('Failed to create library:', err)
      }
    },
  })

  return (
    <OnboardingCard
      title="Create Photo Library"
      description="Configure where your photos will be stored and organized."
    >
      <form
        onSubmit={(e) => {
          e.preventDefault()
          e.stopPropagation()
          form.handleSubmit()
        }}
        className="space-y-4"
      >
        <form.Field name="libraryName">
          {(field) => (
            <Input
              label="Library Name"
              name={field.name}
              value={field.state.value}
              onChange={(e) => field.handleChange(e.target.value)}
              onBlur={field.handleBlur}
              error={getErrorMessage(field.state.meta.errors)}
              placeholder="My Photos"
              data-testid="library-name-input"
            />
          )}
        </form.Field>

        <form.Field name="storageBackend">
          {(field) => (
            <Select
              label="Storage Type"
              name={field.name}
              value={field.state.value}
              onValueChange={(value) => field.handleChange(value as StorageBackend)}
              onBlur={field.handleBlur}
              error={getErrorMessage(field.state.meta.errors)}
              options={STORAGE_OPTIONS}
              data-testid="storage-type-select"
            />
          )}
        </form.Field>

        <form.Subscribe selector={(state) => state.values.storageBackend}>
          {(storageBackend) => (
            <>
              {storageBackend === 'Lo' && (
                <form.Field name="basePath">
                  {(field) => (
                    <Input
                      label="Base Path"
                      name={field.name}
                      value={field.state.value}
                      onChange={(e) => field.handleChange(e.target.value)}
                      onBlur={field.handleBlur}
                      error={getErrorMessage(field.state.meta.errors)}
                      placeholder="/data/photos"
                      hint="The directory where photos will be stored"
                      data-testid="base-path-input"
                    />
                  )}
                </form.Field>
              )}

            </>
          )}
        </form.Subscribe>

        {mutationError && (
          <div className="rounded-md bg-red-900/50 p-3 text-sm text-red-300">
            {mutationError.message}
          </div>
        )}

        <div className="flex justify-between pt-4">
          <Button
            type="button"
            variant="secondary"
            onClick={() => navigate({ to: '/onboarding/step2' })}
            data-testid="back-button"
          >
            Back
          </Button>
          <Button type="submit" isLoading={loading} data-testid="submit-button">
            Create Library
          </Button>
        </div>
      </form>
    </OnboardingCard>
  )
}
