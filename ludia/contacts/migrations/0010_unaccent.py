from django.contrib.postgres.operations import UnaccentExtension
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("contacts", "0009_alter_publication_options_person_vupch_url"),
    ]

    operations = [
        UnaccentExtension(),
    ]
