"""Emails a student their personal link. Failing to send never blocks handing in a key."""

import asyncio
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

import log

TEXT = """\
Hi,

your Databricks key for Data Engineering 2 is handed in.

Your personal link:
{link}

Your workspace:
https://{host}

Save this email. You will use the link for the whole course, and to change your
token or workspace address. Anyone who has the link can do that too, so don't
share it.

If you didn't hand in a key, reply to this email.

Zoltan
"""


def build(to: str, link: str, host: str) -> EmailMessage:
    sender = os.environ["DE2_MAIL_FROM"]
    message = EmailMessage()
    message["Subject"] = "Your personal link for Data Engineering 2"
    message["From"] = formataddr(("Data Engineering 2", sender))
    message["To"] = to
    message["Reply-To"] = os.environ["DE2_MAIL_REPLY_TO"]
    message["Message-ID"] = make_msgid(domain=sender.split("@")[1])
    message.set_content(TEXT.format(link=link, host=host))
    return message


def _send(message: EmailMessage) -> str:
    with smtplib.SMTP(os.environ["DE2_SMTP_HOST"], 587, timeout=10) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        smtp.login(os.environ["DE2_SMTP_USER"], os.environ["DE2_SMTP_PASSWORD"])
        smtp.mail(message["From"].addresses[0].addr_spec)
        code, answer = smtp.rcpt(message["To"])
        if code >= 400:
            raise smtplib.SMTPResponseException(code, answer)
        code, answer = smtp.data(message.as_bytes())
        if code >= 400:
            raise smtplib.SMTPResponseException(code, answer)
        return answer.decode(errors="replace")


async def send_link(to: str, link: str, host: str) -> bool:
    if not os.environ.get("DE2_SMTP_HOST"):
        log.event("mail_off", to=to)
        return False
    try:
        answer = await asyncio.to_thread(_send, build(to, link, host))
    except Exception as e:  # noqa: BLE001 - any mail problem: the key is stored and the page shows the link
        log.event("mail_failed", to=to, error=repr(e))
        return False
    log.event("mail_sent", to=to, answer=answer)
    return True
