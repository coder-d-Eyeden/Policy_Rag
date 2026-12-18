import os
import shutil

from django.conf import settings
from django.core.management.base import BaseCommand

from ragapp.services.ingestion import process_pdf, get_vs_dir


class Command(BaseCommand):
    help = "Extract the compendium PDFs, populate the Government Order repository and build the vector stores."

    def add_arguments(self, parser):
        parser.add_argument("--force", action="store_true",
                            help="Delete existing vector stores and rebuild them.")
        parser.add_argument("--only", nargs="+", metavar="FILE",
                            help="Only process these file names, e.g. --only compendium_vol_I.pdf")

    def handle(self, *args, **options):
        # (relative path, table_start_page, table_end_page, starting_page)
        jobs = [
            ("others/documents/compendium_vol_I.pdf",   7, 13, 15),
            ("others/documents/compendium_vol_II.pdf",  7, 24, 25),
            ("others/documents/compendium_vol_III.pdf", 7, 12, 13),
        ]

        for rel_path, table_start, table_end, starting_page in jobs:
            name = os.path.basename(rel_path)
            if options["only"] and name not in options["only"]:
                continue

            pdf_path = os.path.join(settings.BASE_DIR, rel_path)
            if not os.path.isfile(pdf_path):
                self.stderr.write(self.style.WARNING(f"Skipping {name}: not found at {pdf_path}"))
                continue

            if options["force"]:
                shutil.rmtree(get_vs_dir(pdf_path), ignore_errors=True)

            self.stdout.write(f"Processing {name} ...")
            process_pdf(pdf_path, table_start, table_end, starting_page)
            self.stdout.write(self.style.SUCCESS(f"Done: {name}"))

        self.stdout.write(self.style.SUCCESS("All vector stores are ready."))