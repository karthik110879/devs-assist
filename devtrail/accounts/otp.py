import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.utils import timezone


def generate_otp() -> str:
    return str(secrets.randbelow(900000) + 100000)


def hash_otp(otp: str) -> str:
    return hashlib.sha256(otp.encode()).hexdigest()


def verify_otp(otp: str, stored_hash: str) -> bool:
    return hash_otp(otp) == stored_hash


def otp_expiry():
    minutes = getattr(settings, 'OTP_EXPIRY_MINUTES', 10)
    return timezone.now() + timedelta(minutes=minutes)


def send_email_otp(email: str, otp: str):
    if settings.DEBUG and not getattr(settings, 'SENDGRID_API_KEY', None):
        print(f"[DEV] Email OTP for {email}: {otp}")
        return
    import sendgrid
    from sendgrid.helpers.mail import Mail
    sg = sendgrid.SendGridAPIClient(api_key=settings.SENDGRID_API_KEY)
    message = Mail(
        from_email=settings.DEFAULT_FROM_EMAIL,
        to_emails=email,
        subject="DevTrail — Your verification code",
        plain_text_content=(
            f"Your DevTrail verification code is: {otp}\n\n"
            f"Expires in {settings.OTP_EXPIRY_MINUTES} minutes."
        ),
    )
    sg.send(message)


def send_sms_otp(phone: str, otp: str):
    if settings.DEBUG and not getattr(settings, 'TWILIO_ACCOUNT_SID', None):
        print(f"[DEV] SMS OTP for {phone}: {otp}")
        return
    from twilio.rest import Client
    client = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
    client.messages.create(
        body=(
            f"Your DevTrail verification code is: {otp}. "
            f"Expires in {settings.OTP_EXPIRY_MINUTES} minutes."
        ),
        from_=settings.TWILIO_FROM_NUMBER,
        to=phone,
    )
