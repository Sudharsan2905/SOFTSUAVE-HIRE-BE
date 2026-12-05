from unittest.mock import AsyncMock, patch

import pytest
from bson import ObjectId

from app.common.exceptions import ConflictException, ForbiddenException
from app.common.services import email_service
from app.common.services.email_templates import render_assessment_invite
from app.components.assessment import assessment_service
from app.core.config import settings

LINK = "http://localhost:5174/assessment/tok.sig"


def test_java_and_python_templates_differ_only_by_track():
    j_subject, j_html, j_text = render_assessment_invite("java", LINK, "Asha")
    p_subject, p_html, p_text = render_assessment_invite("python", LINK, "Asha")
    assert j_subject == "SET Level 1 Java Assessment"
    assert p_subject == "SET Level 1 Python Assessment"
    assert "Assessment Link Java -" in j_text and "Assessment Link Python -" not in j_text
    assert "Assessment Link Python -" in p_text and LINK in p_html
    assert j_text.replace("Java", "X") == p_text.replace("Python", "X")
    assert "Asha" in j_text


def test_link_is_hidden_behind_text_and_logo_is_inline():
    import re

    from app.common.services.email_templates import LOGO_CID, load_logo_png

    _, html, _ = render_assessment_invite("python", LINK, "Asha")
    visible = re.sub(r"<[^>]+>", " ", html)  # text a reader sees, without tag attributes
    assert LINK not in visible
    assert f'href="{LINK}"' in html and "Assessment Link" in visible
    assert f"cid:{LOGO_CID}" in html
    assert load_logo_png() is not None


def test_sender_name_and_link_are_html_escaped():
    _, html, _ = render_assessment_invite("java", LINK, "<script>x</script>")
    assert "<script>" not in html


async def test_bulk_email_puts_candidates_in_bcc_only(monkeypatch):
    monkeypatch.setattr(settings, "SMTP_USER", "hr@example.com")
    smtp = AsyncMock()
    smtp.__aenter__.return_value = smtp
    with patch.object(email_service.aiosmtplib, "SMTP", return_value=smtp):
        await email_service.send_bulk_email(
            ["to@x.com"], ["a@x.com", "b@x.com"], "S", "<p>h</p>", "t"
        )
    smtp.auth_plain.assert_awaited_once()
    msg = smtp.send_message.call_args.args[0]
    assert msg["To"] == "to@x.com"
    assert "a@x.com" not in msg.as_string()
    assert smtp.send_message.call_args.kwargs["recipients"] == ["to@x.com", "a@x.com", "b@x.com"]


async def test_rejected_login_gives_a_clear_error(db, monkeypatch):
    monkeypatch.setattr(settings, "CORS_ORIGINS", ["http://localhost:5174"])
    ws = ObjectId()
    res = await db.assessments.insert_one(
        {"workspace_id": ws, "is_active": True, "share_link": "tok.sig"}
    )
    err = email_service.aiosmtplib.SMTPAuthenticationError(535, "bad credentials")
    with patch.object(email_service, "send_bulk_email", new=AsyncMock(side_effect=err)):
        with pytest.raises(ConflictException, match="rejected the sender login"):
            await assessment_service.send_invite_mail(
                db, str(ws), str(res.inserted_id), "java", ["a@x.com"], [], LINK, {}
            )


async def test_send_invite_mail_rejects_foreign_link(db, monkeypatch):
    monkeypatch.setattr(settings, "CORS_ORIGINS", ["http://localhost:5174"])
    ws = ObjectId()
    res = await db.assessments.insert_one(
        {"workspace_id": ws, "is_active": True, "share_link": "tok.sig"}
    )
    with pytest.raises(ForbiddenException):
        await assessment_service.send_invite_mail(
            db, str(ws), str(res.inserted_id), "java", ["a@x.com"], [],
            "https://evil.example/assessment/tok.sig", {"first_name": "A"},
        )  # fmt: skip


async def test_send_invite_mail_sends_deduped(db, monkeypatch):
    monkeypatch.setattr(settings, "CORS_ORIGINS", ["http://localhost:5174"])
    ws = ObjectId()
    res = await db.assessments.insert_one(
        {"workspace_id": ws, "is_active": True, "share_link": "tok.sig"}
    )
    with patch.object(email_service, "send_bulk_email", new=AsyncMock()) as send:
        out = await assessment_service.send_invite_mail(
            db, str(ws), str(res.inserted_id), "python",
            ["A@x.com", "a@x.com"], ["b@x.com", "a@x.com"],
            LINK, {"first_name": "Asha", "last_name": "K", "email": "asha@x.com"},
        )  # fmt: skip
    assert out["sent_to"] == 2 and out["subject"] == "SET Level 1 Python Assessment"
    assert send.call_args.args[0] == ["a@x.com"]
    assert send.call_args.args[1] == ["b@x.com"]


async def test_sent_invite_is_stored_and_listed(db, monkeypatch):
    monkeypatch.setattr(settings, "CORS_ORIGINS", ["http://localhost:5174"])
    ws = ObjectId()
    res = await db.assessments.insert_one(
        {"workspace_id": ws, "is_active": True, "share_link": "tok.sig"}
    )
    with patch.object(email_service, "send_bulk_email", new=AsyncMock()):
        await assessment_service.send_invite_mail(
            db, str(ws), str(res.inserted_id), "java", [], ["b@x.com", "c@x.com"],
            LINK, {"_id": "u1", "first_name": "Asha"},
        )  # fmt: skip
    rows = await assessment_service.list_sent_invites(db, str(ws), str(res.inserted_id))
    assert len(rows) == 1
    assert rows[0]["bcc"] == ["b@x.com", "c@x.com"] and rows[0]["track"] == "java"
