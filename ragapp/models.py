from django.db import models


class GovernmentOrder(models.Model):
    source_pdf = models.CharField(max_length=500, db_index=True)
    order_number = models.CharField(max_length=200, blank=True, db_index=True)
    date = models.DateField(null=True, blank=True, db_index=True)
    year = models.IntegerField(null=True, blank=True, db_index=True)
    subject = models.TextField()
    category = models.CharField(max_length=100, db_index=True, default="Uncategorized")
    is_amendment = models.BooleanField(default=False, db_index=True)   # <-- new field

    book_page_start = models.IntegerField(null=True)
    book_page_end = models.IntegerField(null=True)
    pdf_page_start = models.IntegerField()
    pdf_page_end = models.IntegerField()

    full_text = models.TextField()

    class Meta:
        indexes = [models.Index(fields=["category", "year"])]
        ordering = ["-date", "order_number"]

    def __str__(self):
        return f"{self.order_number or 'GO'} ({self.date or 'undated'}) — {self.subject[:60]}"