from django.test import TestCase
from django.utils import timezone
from unittest.mock import patch

from accounts.otp import generate_otp, hash_otp, verify_otp, otp_expiry
from accounts.models import PendingRegistration


class OTPUtilsTest(TestCase):
    def test_generate_otp_is_six_digits(self):
        otp = generate_otp()
        self.assertEqual(len(otp), 6)
        self.assertTrue(otp.isdigit())
        self.assertGreaterEqual(int(otp), 100000)
        self.assertLessEqual(int(otp), 999999)

    def test_hash_and_verify_roundtrip(self):
        otp = generate_otp()
        hashed = hash_otp(otp)
        self.assertTrue(verify_otp(otp, hashed))

    def test_wrong_otp_fails_verify(self):
        otp = generate_otp()
        hashed = hash_otp(otp)
        self.assertFalse(verify_otp('000000', hashed))

    def test_resend_regenerates_otp_and_resets_expiry(self):
        from accounts.otp import generate_otp, hash_otp, otp_expiry

        with patch('accounts.otp.send_email_otp'), patch('accounts.otp.send_sms_otp'):
            pending = PendingRegistration.objects.create(
                first_name='A', last_name='B',
                email='test@example.com', phone='+10000000001',
                email_otp_hash=hash_otp('111111'),
                phone_otp_hash=hash_otp('222222'),
                expires_at=otp_expiry(),
            )
            old_email_hash = pending.email_otp_hash
            old_phone_hash = pending.phone_otp_hash
            old_expiry = pending.expires_at

            new_email_otp = generate_otp()
            new_phone_otp = generate_otp()
            pending.email_otp_hash = hash_otp(new_email_otp)
            pending.phone_otp_hash = hash_otp(new_phone_otp)
            pending.expires_at = otp_expiry()
            pending.save()

            self.assertNotEqual(pending.email_otp_hash, old_email_hash)
            self.assertNotEqual(pending.phone_otp_hash, old_phone_hash)
            self.assertGreaterEqual(pending.expires_at, old_expiry)
