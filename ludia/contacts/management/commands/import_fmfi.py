from pathlib import Path

from django.core.management.base import BaseCommand

from ludia.contacts.imports.fmfi import (
    import_contacts,
    import_people,
    import_relations,
    read_rows,
)


class Command(BaseCommand):
    help = (
        "Import FMFI-only people, their relations, and contacts from an FMFI CSV file."
    )

    def add_arguments(self, parser):
        parser.add_argument("path", type=Path, help="Path to the FMFI CSV file")

    def handle(self, *args, **options):
        with options["path"].open(encoding="utf-8-sig", newline="") as reader:
            rows = read_rows(reader)
        import_people(rows)
        import_relations(rows)
        import_contacts(rows)
        self.stdout.write(self.style.SUCCESS("Imported FMFI data."))
