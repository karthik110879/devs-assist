"""Email service — sends invite emails via SMTP using fastapi-mail."""
from typing import Optional

from fastapi_mail import ConnectionConfig, FastMail, MessageSchema, MessageType

from app.config import settings


def _get_mail_config() -> ConnectionConfig:
    return ConnectionConfig(
        MAIL_USERNAME=settings.mail_username,
        MAIL_PASSWORD=settings.mail_password,
        MAIL_FROM=settings.mail_from,
        MAIL_PORT=settings.mail_port,
        MAIL_SERVER=settings.mail_server,
        MAIL_STARTTLS=True,
        MAIL_SSL_TLS=False,
        USE_CREDENTIALS=bool(settings.mail_username),
        VALIDATE_CERTS=True,
    )


async def send_invite_email(
    to_email: str,
    first_name: str,
    invite_link: str,
    invited_by_name: Optional[str] = None,
    project_name: Optional[str] = None,
) -> None:
    """Send the invitation email. Raises on failure."""
    if project_name and invited_by_name:
        subject = f"{invited_by_name} invited you to {project_name} on DevTrail"
        body = f"""Hi {first_name},

{invited_by_name} has invited you to join the project "{project_name}" on DevTrail.

Click the link below to set up your password and get started:

{invite_link}

This link expires in 48 hours.

If you weren't expecting this invitation, you can safely ignore this email.

— The DevTrail Team
"""
    else:
        subject = "Welcome to DevTrail — Set up your account"
        body = f"""Hi {first_name},

Your DevTrail account has been created. Click the link below to set your password:

{invite_link}

This link expires in 48 hours.

— The DevTrail Team
"""

    message = MessageSchema(
        subject=subject,
        recipients=[to_email],
        body=body,
        subtype=MessageType.plain,
    )

    fm = FastMail(_get_mail_config())
    await fm.send_message(message)
