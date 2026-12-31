from django.core.management.base import BaseCommand
from django.utils import timezone

from accounts.models import PendingRegistration


class Command(BaseCommand):
    help = "Delete expired PendingRegistration rows that were never completed."

    def handle(self, *args, **options):
        deleted_count, _ = PendingRegistration.objects.filter(
            expires_at__lt=timezone.now()
        ).delete()
        self.stdout.write(
            self.style.SUCCESS(
                f"Deleted {deleted_count} expired pending registration(s)."
            )
        )
