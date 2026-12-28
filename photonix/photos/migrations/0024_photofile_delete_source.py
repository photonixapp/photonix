from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('photos', '0023_object_storage'),
    ]

    operations = [
        migrations.AddField(
            model_name='photofile',
            name='stored_multipart',
            field=models.BooleanField(
                default=False,
                help_text='The object was uploaded as a multipart upload (so only a full read-back verifies it)'),
        ),
        migrations.AddField(
            model_name='photofile',
            name='delete_source',
            field=models.BooleanField(
                default=False,
                help_text='Delete the spool file once the original is verified (import --delete-after-import)'),
        ),
    ]
