import smtplib
import ssl
from email.message import EmailMessage

from fastapi import HTTPException


def send_invitation(settings, email, team, token):
    if not settings.smtp_host:
        raise HTTPException(503, "Invitation mail is not configured")
    message = EmailMessage()
    message["From"] = settings.smtp_from
    message["To"] = email
    message["Subject"] = "Memory Lab team invitation"
    message.set_content(
        f"Join {team} within seven days:\n{settings.workspace_url.rstrip('/')}/#invite={token}"
    )
    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=8) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            if settings.smtp_user:
                smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.send_message(message)
    except (OSError, smtplib.SMTPException) as exc:
        raise HTTPException(503, "Invitation email delivery failed") from exc
