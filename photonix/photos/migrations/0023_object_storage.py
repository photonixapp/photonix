import django.db.models.deletion
import uuid
from django.db import migrations, models


def mark_existing_files_local(apps, schema_editor):
    # Every file that exists before object storage is a local file. The
    # column default already does this; being explicit keeps it true even if
    # the default changes later.
    PhotoFile = apps.get_model('photos', 'PhotoFile')
    PhotoFile.objects.exclude(storage_state='L').update(storage_state='L')


def refuse_if_remote_files(apps, schema_editor):
    # Going back drops storage_state, which would make every remote file look
    # local; housekeeping would then delete rows whose objects only exist in
    # the bucket. Refuse unless there are none.
    PhotoFile = apps.get_model('photos', 'PhotoFile')
    if PhotoFile.objects.exclude(storage_state='L').exists():
        raise RuntimeError(
            'Cannot reverse photos.0023_object_storage: some photo files are held in object storage '
            '(storage_state is not L). Rolling back would make them look like missing local files '
            'and they would be deleted. Move them back to local storage first.')


class Migration(migrations.Migration):

    dependencies = [
        ('photos', '0022_merge_20261220'),
    ]

    operations = [
        migrations.RemoveField(
            model_name='librarypath',
            name='s3_access_key_id',
        ),
        migrations.RemoveField(
            model_name='librarypath',
            name='s3_secret_key',
        ),
        migrations.RemoveField(
            model_name='librarypath',
            name='url',
        ),
        migrations.AddField(
            model_name='library',
            name='age_identity_enc',
            field=models.TextField(blank=True, default='', help_text='Library age identity, encrypted to the instance identity'),
        ),
        migrations.AddField(
            model_name='library',
            name='age_recipient',
            field=models.TextField(blank=True, default='', help_text="Public age recipient (age1pq1...) that this library's remote objects are encrypted to"),
        ),
        migrations.AddField(
            model_name='photofile',
            name='derivatives_stored_version',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='photofile',
            name='sha256',
            field=models.CharField(blank=True, db_index=True, help_text='SHA-256 of the plaintext file', max_length=64),
        ),
        migrations.AddField(
            model_name='photofile',
            name='spool_path',
            field=models.CharField(blank=True, help_text='Local source while it exists', max_length=1024),
        ),
        migrations.AddField(
            model_name='photofile',
            name='storage_state',
            field=models.CharField(choices=[('L', 'Local file'), ('S', 'Spooled'), ('U', 'Uploaded'), ('V', 'Verified')], db_index=True, default='L', max_length=1),
        ),
        migrations.AddField(
            model_name='photofile',
            name='stored_bytes',
            field=models.BigIntegerField(blank=True, help_text='Size of the stored object', null=True),
        ),
        migrations.AlterField(
            model_name='photofile',
            name='bytes',
            field=models.BigIntegerField(),
        ),
        migrations.CreateModel(
            name='StorageLocation',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(blank=True, db_index=True)),
                ('updated_at', models.DateTimeField(blank=True)),
                ('name', models.CharField(max_length=128)),
                ('backend', models.CharField(choices=[('Lo', 'Local filesystem'), ('S3', 'S3-compatible object storage')], max_length=2)),
                ('endpoint_url', models.CharField(blank=True, help_text='Blank means AWS', max_length=256)),
                ('region', models.CharField(blank=True, max_length=64)),
                ('bucket', models.CharField(blank=True, max_length=128)),
                ('prefix', models.CharField(blank=True, help_text='Empty, or ends with /', max_length=256)),
                ('addressing_style', models.CharField(default='auto', help_text='auto, path or virtual', max_length=8)),
                ('access_key_id', models.CharField(blank=True, max_length=128)),
                ('secret_access_key_enc', models.TextField(blank=True, help_text='age-armored, encrypted to the instance identity')),
                ('encrypted', models.BooleanField(default=True, help_text='Store objects as age ciphertext')),
                ('checksum_mode', models.CharField(default='when_required', help_text='when_required or when_supported', max_length=16)),
                ('library', models.ForeignKey(blank=True, help_text='Leave empty for an instance-wide location that any library can use', null=True, on_delete=django.db.models.deletion.CASCADE, related_name='storage_locations', to='photos.library')),
            ],
            options={
                'abstract': False,
            },
        ),
        migrations.AddField(
            model_name='librarypath',
            name='storage_location',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.RESTRICT, related_name='library_paths', to='photos.storagelocation'),
        ),
        migrations.RunPython(mark_existing_files_local, refuse_if_remote_files),
    ]
