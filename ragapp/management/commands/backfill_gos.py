from django.core.management.base import BaseCommand
from ragapp.services.government_orders import save_government_orders
from ragapp.services.ingestion import extract_pdf_content


class Command(BaseCommand):
    help = "Re-extracts already-uploaded PDFs and populates the GovernmentOrder repository, without rebuilding vectorstores."

    def handle(self, *args, **options):
        jobs = [
            ("others/documents/compendium_vol_I.pdf", 7, 13, 15),
            ("others/documents/compendium_vol_II.pdf", 7, 24, 25),
            ("others/documents/compendium_vol_III.pdf", 7, 12, 13),
        ]

        for pdf_path, start, end, offset in jobs:
            self.stdout.write(f"Processing {pdf_path}...")
            output = extract_pdf_content(pdf_path, start, end, offset)
            save_government_orders(output, pdf_path.split("/")[-1])
            self.stdout.write(self.style.SUCCESS(f"  -> {len(output)} orders saved."))