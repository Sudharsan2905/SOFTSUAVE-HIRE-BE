"""HR assessment-invitation mail templates (SET Level 1 Java / Python).

Both tracks share one body; only the subject and the "Assessment Link <Track>" line differ.
"""

from html import escape
from pathlib import Path

ASSESSMENT_TRACKS: dict[str, str] = {"java": "Java", "python": "Python"}

# Content-ID of the logo embedded in the mail (see ``load_logo_png``).
LOGO_CID = "talentia-logo"

_LOGO_PATH = Path(__file__).parent / "assets" / "logo.png"


def load_logo_png() -> bytes | None:
    """The logo image embedded in invitation mails, or None if the file is missing."""
    try:
        return _LOGO_PATH.read_bytes()
    except OSError:
        return None


_PRE_REQUISITES = (
    "Need Laptop or Desktop to attend the interview.",
    "Take the interview in a bright & noise-free environment.",
    "Ensure that you have a strong wi-fi network for uninterrupted performance.",
    "Take the interview from Chrome or Edge browser only.",
)

_STEPS = (
    "Log in to your desktop or laptop using your college email ID or personal email ID.",
    "Click on the test link provided.",
    "On the Talentia login page, select Login in with Google.",
    "Give the required details.",
    "Give access to all the assessment setup.",
    "After answering all the questions, click on Finish Interview to submit.",
)


def _lettered(items: tuple[str, ...]) -> list[str]:
    return [f"{chr(ord('a') + i)}) {text}" for i, text in enumerate(items)]


def assessment_subject(track: str) -> str:
    return f"SET Level 1 {ASSESSMENT_TRACKS[track]} Assessment"


def render_assessment_invite(track: str, link: str, sender_name: str) -> tuple[str, str, str]:
    """Return ``(subject, html_body, text_body)`` for the given track ("java" or "python")."""
    label = ASSESSMENT_TRACKS[track]
    pre = _lettered(_PRE_REQUISITES)
    steps = _lettered(_STEPS)
    safe_link = escape(link, quote=True)
    safe_name = escape(sender_name)

    def rows(items: tuple[str, ...]) -> str:
        out = []
        for i, text in enumerate(items):
            out.append(
                '<tr><td valign="top" style="width:30px;padding:5px 0">'
                '<span style="display:inline-block;width:22px;height:22px;line-height:22px;'
                "text-align:center;border-radius:11px;background:#e8efff;color:#2563eb;"
                f'font-size:12px;font-weight:700">{chr(ord("a") + i)}</span></td>'
                f'<td style="padding:5px 0;font-size:14px;color:#334155;line-height:1.5">'
                f"{escape(text)}</td></tr>"
            )
        return "".join(out)

    def section(title: str, items: tuple[str, ...]) -> str:
        return (
            f'<p style="margin:16px 0 6px;font-size:15px;font-weight:700;color:#0f172a">'
            f"{escape(title)}</p>"
            f'<table role="presentation" cellpadding="0" cellspacing="0" width="100%">'
            f"{rows(items)}</table>"
        )

    html = f"""
<div style="background:#eef2f7;padding:28px 12px;font-family:Segoe UI,Helvetica,Arial,sans-serif">
  <table role="presentation" cellpadding="0" cellspacing="0" align="center" width="100%"
         style="max-width:640px;background:#ffffff;border-radius:14px;overflow:hidden;
                border:1px solid #dde4ee">
    <tr><td style="background:#0f2a5c;padding:22px 32px">
      <table role="presentation" cellpadding="0" cellspacing="0" width="100%"><tr>
        <td width="52" valign="middle">
          <img src="cid:{LOGO_CID}" width="44" height="44" alt="Talentia"
               style="display:block;border:0;background:#ffffff;border-radius:10px;padding:4px"/>
        </td>
        <td valign="middle" style="padding-left:12px">
          <div style="font-size:19px;font-weight:700;color:#ffffff;letter-spacing:.3px">
            Talentia</div>
          <div style="font-size:12px;color:#aebfdc;margin-top:2px">
            Soft Suave Technologies (P) Ltd.</div>
        </td>
      </tr></table>
    </td></tr>
    <tr><td style="background:#2563eb;padding:14px 32px;font-size:17px;font-weight:700;
                   color:#ffffff">SET Level 1 {label} Assessment</td></tr>

    <tr><td style="padding:28px 32px 8px;color:#334155;font-size:14px;line-height:1.65">
      <p style="margin:0 0 10px;font-size:16px;color:#0f172a">Dear Candidate,</p>
      <p style="margin:0">Kindly go through the following instructions carefully to complete
      your sign-up process &amp; take the assessments.</p>

      {section("Pre - Requisite", _PRE_REQUISITES)}

      <p style="margin:22px 0 0;font-size:12.5px;color:#64748b">
        From your Desktop/Laptop (use only Chrome or Edge browser)</p>
      {section("Steps to attend the interview", _STEPS)}

      <table role="presentation" cellpadding="0" cellspacing="0" width="100%"
             style="margin-top:22px">
        <tr><td style="background:#fffbeb;border-left:4px solid #f59e0b;border-radius:4px;
                       padding:12px 16px;font-size:14px;color:#78350f;line-height:1.55">
          <b>Important:</b> Switching browser tabs during the interview will automatically
          close the interview, and you will not be able to continue. Please stay on the
          interview screen until you finish.
        </td></tr>
      </table>

      <table role="presentation" cellpadding="0" cellspacing="0" width="100%"
             style="margin-top:26px;background:#f4f7fc;border:1px solid #dde4ee;border-radius:10px">
        <tr><td align="center" style="padding:22px 16px">
          <div style="margin-bottom:12px;font-size:14px;color:#0f172a">
            <b>Assessment Link {label} -</b>
            <a href="{safe_link}" style="color:#2563eb;font-weight:700;text-decoration:underline">
              Assessment Link</a>
          </div>
          <table role="presentation" cellpadding="0" cellspacing="0"><tr>
            <td style="background:#2563eb;border-radius:8px">
              <a href="{safe_link}" style="display:inline-block;padding:13px 32px;color:#ffffff;
                 font-size:15px;font-weight:700;text-decoration:none">
                Start {label} Assessment</a>
            </td>
          </tr></table>
        </td></tr>
      </table>

      <p style="margin:22px 0 0;font-size:13px;color:#64748b">
        Refreshing/closing the tab or using the Finish Interview option before answering all
        the questions will not allow you to continue the interview. Please be cautious while
        taking the interview.</p>

      <p style="margin:24px 0 0;color:#0f172a">Thanks and Regards,<br/>
        <b>{safe_name}</b><br/>Soft Suave Technologies (P) Ltd.<br/>Chennai</p>
    </td></tr>
    <tr><td style="padding:18px 32px 24px">
      <div style="border-top:1px solid #e5eaf2;padding-top:14px;font-size:11.5px;color:#94a3b8;
                  line-height:1.5">This email was sent by Soft Suave Technologies (P) Ltd.
        through Talentia. This assessment link is meant only for you.</div>
    </td></tr>
  </table>
</div>
"""
    text = "\n".join(
        [
            "Dear Candidate,",
            "",
            "Kindly go through the following instructions carefully to complete your sign-up "
            "process & take the assessments.",
            "",
            "Pre - Requisite:",
            *pre,
            "",
            "From your Desktop/Laptop (Use only Chrome or Edge Browser)",
            "Steps to attend the interview:",
            *steps,
            "",
            "Important: Switching browser tabs during the interview will automatically close the "
            "interview, and you will not be able to continue. Please stay on the interview "
            "screen until you finish.",
            "",
            f"Assessment Link {label} - {link}",
            "",
            "Refreshing/closing the tab or using the Finish Interview option before answering "
            "all the questions will not allow you to continue the interview. Please be cautious "
            "while taking the interview.",
            "",
            "Thanks and Regards,",
            sender_name,
            "Soft Suave Technologies (P) Ltd.",
            "Chennai",
        ]
    )
    return assessment_subject(track), html, text
