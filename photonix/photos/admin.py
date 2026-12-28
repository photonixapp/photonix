from django.contrib import admin

from .models import Camera, Lens, Library, LibraryUser, LibraryPath, Photo, PhotoFile, PhotoTag, StorageLocation, Tag, remote_library_delete_message


class VersionedAdmin(admin.ModelAdmin):
    fieldsets = (
        ('Created/Updated', {
            'classes': ('collapse',),
            'fields': ('created_at', 'updated_at')
        }),
    )
    readonly_fields = ['created_at', 'updated_at']


class LibraryUserInline(admin.TabularInline):
    model = LibraryUser
    exclude = ['created_at', 'updated_at']


class LibraryPathInline(admin.TabularInline):
    model = LibraryPath
    exclude = ['created_at', 'updated_at']


class LibraryAdmin(VersionedAdmin):
    list_display = ('name', 'classification_color_enabled', 'classification_location_enabled', 'classification_style_enabled', 'classification_object_enabled', 'classification_face_enabled', 'classification_event_enabled', 'classification_clip_enabled', 'setup_stage_completed', 'created_at', 'updated_at')
    ordering = ('name',)
    list_filter = ('classification_color_enabled', 'classification_location_enabled', 'classification_style_enabled', 'classification_object_enabled', 'classification_face_enabled', 'classification_event_enabled', 'classification_clip_enabled', 'setup_stage_completed',)
    inlines = [LibraryUserInline, LibraryPathInline]

    fieldsets = (
        (None, {
            'fields': ('name', 'classification_color_enabled', 'classification_location_enabled', 'classification_style_enabled', 'classification_object_enabled', 'classification_face_enabled', 'classification_event_enabled', 'classification_clip_enabled','setup_stage_completed'),
        }),
    ) + VersionedAdmin.fieldsets

    def get_deleted_objects(self, objs, request):
        """List libraries that still have files in object storage as protected,
        so the confirmation page explains it and has no delete button."""
        to_delete, model_count, perms_needed, protected = super().get_deleted_objects(objs, request)
        blocked = [remote_library_delete_message(library) for library in objs if library.has_remote_files()]
        return to_delete, model_count, perms_needed, list(protected) + blocked


class CameraAdmin(VersionedAdmin):
    list_display = ('id', 'library', 'make', 'model', 'earliest_photo', 'latest_photo')
    ordering = ('make', 'model')
    search_fields = ('id', 'library__id', 'make', 'model')

    fieldsets = (
        (None, {
            'fields': ('library', 'make', 'model', 'earliest_photo', 'latest_photo'),
        }),
    ) + VersionedAdmin.fieldsets
    readonly_fields = ['earliest_photo', 'latest_photo']


class LensAdmin(VersionedAdmin):
    list_display = ('id', 'library', 'name', 'earliest_photo', 'latest_photo')
    ordering = ('name',)
    search_fields = ('id', 'library__id', 'name')

    fieldsets = (
        (None, {
            'fields': ('library', 'name', 'earliest_photo', 'latest_photo'),
        }),
    ) + VersionedAdmin.fieldsets
    readonly_fields = ['earliest_photo', 'latest_photo']


class PhotoFileInline(admin.TabularInline):
    model = PhotoFile
    exclude = ['created_at', 'updated_at',]
    readonly_fields = ['file_modified_at',]


class PhotoTagInline(admin.TabularInline):
    model = PhotoTag
    exclude = ['created_at', 'updated_at',]


class PhotoAdmin(VersionedAdmin):
    list_display = ('id', 'library', 'visible', 'taken_at', 'taken_by')
    ordering = ('taken_at',)
    search_fields = ('id', 'library__id')
    inlines = [PhotoFileInline, PhotoTagInline]

    fieldsets = (
        (None, {
            'fields': ('library', 'visible', 'taken_at', 'taken_by', 'aperture', 'exposure', 'iso_speed', 'focal_length', 'flash', 'metering_mode', 'drive_mode', 'shooting_mode', 'camera', 'lens', 'latitude', 'longitude', 'altitude'),
        }),
    ) + VersionedAdmin.fieldsets


class TagAdmin(VersionedAdmin):
    list_display = ('id', 'name', 'library', 'parent', 'type', 'source')
    ordering = ('name',)
    list_filter = ('type', 'source')
    search_fields = ('id', 'name', 'library__id')

    fieldsets = (
        (None, {
            'fields': ('library', 'name', 'parent', 'type', 'source'),
        }),
    ) + VersionedAdmin.fieldsets


class StorageLocationAdmin(VersionedAdmin):
    # secret_access_key_enc is deliberately absent from the form and the
    # list; set it with the create_storage_location command.
    list_display = ('name', 'backend', 'library', 'endpoint_url', 'bucket', 'prefix', 'encrypted')
    ordering = ('name',)
    list_filter = ('backend', 'encrypted')
    search_fields = ('id', 'name', 'bucket')

    # Fields that decide where objects live and how they are keyed; changing
    # them under a location in use would orphan or mis-address stored objects.
    LOCKED_FIELDS = ('backend', 'endpoint_url', 'region', 'bucket', 'prefix', 'addressing_style', 'encrypted')

    def get_readonly_fields(self, request, obj=None):
        readonly = super().get_readonly_fields(request, obj)
        if obj is not None and obj.library_paths.exists():
            return tuple(readonly) + self.LOCKED_FIELDS
        return readonly

    fieldsets = (
        (None, {
            'fields': ('name', 'backend', 'library', 'endpoint_url', 'region', 'bucket', 'prefix', 'addressing_style', 'access_key_id', 'encrypted', 'checksum_mode'),
        }),
    ) + VersionedAdmin.fieldsets


admin.site.register(Library, LibraryAdmin)
admin.site.register(StorageLocation, StorageLocationAdmin)
admin.site.register(Camera, CameraAdmin)
admin.site.register(Lens, LensAdmin)
admin.site.register(Photo, PhotoAdmin)
admin.site.register(Tag, TagAdmin)
