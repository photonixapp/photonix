from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('photos', '0024_photofile_delete_source'),
    ]

    operations = [
        migrations.AddField(
            model_name='photofile',
            name='migration_source_path',
            field=models.CharField(
                blank=True, default='', max_length=1024,
                help_text='migrate_library_storage: the local file this row came from, kept until that source is removed or the row is local again'),
        ),
        migrations.AddField(
            model_name='photofile',
            name='migration_owned',
            field=models.BooleanField(
                default=False,
                help_text='migrate_library_storage moved this row to object storage (so a later run may finish or back out its source)'),
        ),
    ]
