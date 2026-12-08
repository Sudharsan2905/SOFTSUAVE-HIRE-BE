from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import aiosmtplib

from app.core.config import settings
from app.core.logging import logger


async def send_email(to_email: str, subject: str, html_body: str) -> None:
    """Send an HTML email via SMTP. Logs a mock entry when SMTP is not configured."""
    if not settings.SMTP_USER:
        logger.info(f"[Email Mock] To: {to_email} | Subject: {subject}")
        return

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = settings.SMTP_USER
    msg["To"] = to_email
    msg.attach(MIMEText(html_body, "html"))

    try:
        await aiosmtplib.send(
            msg,
            hostname=settings.SMTP_HOST,
            port=settings.SMTP_PORT,
            username=settings.SMTP_USER,
            password=settings.SMTP_PASSWORD,
            start_tls=True,
        )
        logger.info(f"Email sent to {to_email} | Subject: {subject}")
    except Exception:
        logger.exception(f"Failed to send email to {to_email} | Subject: {subject}")


async def send_bulk_email(
    to_emails: list[str],
    bcc_emails: list[str],
    subject: str,
    html_body: str,
    text_body: str,
    reply_to: str | None = None,
    from_email: str | None = None,
    inline_images: dict[str, bytes] | None = None,
) -> None:
    """Send one message to ``to_emails`` (visible) and ``bcc_emails`` (hidden from each other).

    Unlike ``send_email`` this raises on failure so the caller can tell the user.
    """
    if not settings.SMTP_USER:
        logger.info(
            f"[Email Mock] To: {len(to_emails)} Bcc: {len(bcc_emails)} | Subject: {subject}"
        )
        return

    msg = MIMEMultipart("related")
    msg["Subject"] = subject
    # Gmail keeps a custom From only for verified "Send mail as" aliases; otherwise it rewrites
    # it to the login address, so the envelope sender below always stays SMTP_USER.
    msg["From"] = from_email or settings.SMTP_USER
    # With only Bcc recipients the visible To is the sender, so the header is never empty.
    msg["To"] = ", ".join(to_emails) if to_emails else settings.SMTP_USER
    if reply_to:
        msg["Reply-To"] = reply_to
    body = MIMEMultipart("alternative")
    body.attach(MIMEText(text_body, "plain"))
    body.attach(MIMEText(html_body, "html"))
    msg.attach(body)
    for cid, data in (inline_images or {}).items():
        image = MIMEImage(data, _subtype="png")
        image.add_header("Content-ID", f"<{cid}>")
        image.add_header("Content-Disposition", "inline", filename=f"{cid}.png")
        msg.attach(image)

    # Authenticate with PLAIN only: aiosmtplib's generic login() retries another method after a
    # rejection and Gmail then drops the connection, hiding the real "535 bad credentials" error.
    async with aiosmtplib.SMTP(
        hostname=settings.SMTP_HOST, port=settings.SMTP_PORT, start_tls=True, timeout=30
    ) as smtp:
        await smtp.auth_plain(settings.SMTP_USER, settings.SMTP_PASSWORD)
        await smtp.send_message(
            msg,
            sender=settings.SMTP_USER,
            recipients=[*(to_emails or [settings.SMTP_USER]), *bcc_emails],
        )
    logger.info(f"Bulk email sent: {len(to_emails)} To, {len(bcc_emails)} Bcc | Subject: {subject}")


async def send_assessment_invite(
    to_email: str, candidate_name: str, assessment_link: str, assessment_name: str
) -> None:
    """Send an assessment invitation email to a candidate."""
    html = f"""
    <div style="font-family:Inter,Arial,sans-serif;max-width:600px;margin:0 auto;padding:32px;background:#f8fafc;border-radius:12px">
      <div style="background:#2563EB;padding:20px 32px;border-radius:8px 8px 0 0">
        <h1 style="color:#fff;margin:0;font-size:22px;font-weight:700">{settings.APP_NAME}</h1>
      </div>
      <div style="background:#fff;padding:32px;border-radius:0 0 8px 8px;border:1px solid #e2e8f0">
        <p style="font-size:16px;color:#1e293b">Dear <strong>{candidate_name}</strong>,</p>
        <p style="font-size:15px;color:#475569">You have been invited to complete the <strong>{assessment_name}</strong> assessment.</p>
        <p style="font-size:15px;color:#475569">Click the button below to start your assessment:</p>
        <a href="{assessment_link}"
           style="display:inline-block;background:#2563EB;color:#fff;padding:14px 28px;border-radius:8px;text-decoration:none;font-weight:600;margin-top:8px;font-size:15px">
          Start Assessment
        </a>
        <p style="color:#94a3b8;margin-top:28px;font-size:13px">
          This link is unique to you. Do not share it with anyone.<br/>
          If you did not expect this email, please ignore it.
        </p>
      </div>
    </div>
    """
    await send_email(to_email, f"Assessment Invitation: {assessment_name}", html)
