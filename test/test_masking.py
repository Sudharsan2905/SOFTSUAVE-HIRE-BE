from app.common.masking import mask_email, mask_phone, mask_pii
from app.components.candidate.candidate_service import _counts_toward_strikes


def test_mask_email_and_phone():
    assert mask_email("john.doe@gmail.com") == "j***@g***.com"
    assert mask_phone("+91 98765 43210") == "******10"


def test_mask_pii_is_recursive_and_leaves_other_fields():
    data = {
        "name": "Jane",
        "email": "jane@corp.io",
        "candidate": {"phone": "9876543210", "city": "Chennai"},
        "rows": [{"candidate_email": "a@b.com"}],
        "restricted_emails": ["x@y.com"],
    }
    out = mask_pii(data)
    assert out["name"] == "Jane"
    assert out["email"] == "j***@c***.io"
    assert out["candidate"] == {"phone": "******10", "city": "Chennai"}
    assert out["rows"][0]["candidate_email"] == "a***@b***.com"
    assert out["restricted_emails"] == ["x***@y***.com"]
    assert data["email"] == "jane@corp.io"  # input untouched


def test_only_video_and_noise_events_are_uncounted():
    for t in ("multiple_faces", "face_absence", "eye_direction"):
        assert not _counts_toward_strikes(t)
    for t in ("background_noise", "audio_violation", "speaking"):
        assert not _counts_toward_strikes(t)
    for t in ("tab_switch", "notification_received", "fullscreen_exit", "copy_paste"):
        assert _counts_toward_strikes(t)
