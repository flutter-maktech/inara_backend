from html import unescape
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid
import re
import smtplib
from typing import Optional

from app.core.config import settings


def _html_to_plain_text(html_content: str) -> str:
    """Derive a clean plain-text email fallback from HTML content."""
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html_content or "")
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|tr|h[1-6]|li|hr)>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _sender_domain(sender_email: Optional[str]) -> str:
    """Extract the domain portion of the sender email for Message-ID generation."""
    if sender_email and "@" in sender_email:
        return sender_email.split("@", 1)[1].strip() or "inarayoga.com"
    return "inarayoga.com"


def send_email(
    email_to: str,
    subject: str,
    html_content: str,
    text_content: Optional[str] = None,
) -> bool:
    """Send a multipart (plain + HTML) email with proper deliverability headers."""
    if not settings.SMTP_HOST:
        print("SMTP_HOST not configured, skipping email send")
        return False

    from_email = (settings.EMAILS_FROM_EMAIL or settings.SMTP_USER or "").strip()
    from_name = (settings.EMAILS_FROM_NAME or settings.APP_NAME or "Inara Yoga").strip()
    plain_body = (text_content or "").strip() or _html_to_plain_text(html_content)

    message = MIMEMultipart("alternative")
    message["Subject"] = subject
    message["From"] = formataddr((from_name, from_email)) if from_email else from_name
    message["To"] = email_to
    if from_email:
        message["Reply-To"] = from_email
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain=_sender_domain(from_email))

    message.attach(MIMEText(plain_body, "plain", "utf-8"))
    message.attach(MIMEText(html_content, "html", "utf-8"))

    try:
        server = smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT)
        if settings.SMTP_TLS:
            server.starttls()
        if settings.SMTP_USER and settings.SMTP_PASSWORD:
            server.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
        server.sendmail(from_email or settings.SMTP_USER, email_to, message.as_string())
        server.quit()
        return True
    except Exception as e:
        print(f"Error sending email: {e}")
        return False


def send_otp_email(email_to: str, otp_code: str, type: str = "verification") -> bool:
    """Send OTP email to user."""
    subject = "Your Verification Code" if type == "verification" else "Password Reset Code"

    html_content = f"""
    <html>
        <body style="font-family: 'Helvetica Neue', Helvetica, Arial, sans-serif; color: #3d2e26;">
            <h3>Hello,</h3>
            <p>Your {type} code is: <strong>{otp_code}</strong></p>
            <p>This code will expire in 10 minutes.</p>
            <p style="font-size: 12px; color: #7c675b;">Inara Yoga &bull; Doha, The Pearl &bull; +974 5550 5301</p>
        </body>
    </html>
    """
    text_content = (
        f"Hello,\n\n"
        f"Your {type} code is: {otp_code}\n"
        f"This code will expire in 10 minutes.\n\n"
        f"Inara Yoga | Doha, The Pearl | +974 5550 5301"
    )
    return send_email(email_to, subject, html_content, text_content)
