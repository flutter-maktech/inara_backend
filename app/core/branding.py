"""
app/core/branding.py
====================
Shared Inara Yoga visual branding constants and HTML email shell helper
used across member invitations, welcome emails, team/instructor invitations,
and public onboarding web forms.
"""

from __future__ import annotations

from typing import Optional

from app.core.config import settings

STUDIO_NAME = "Inara Yoga"
STUDIO_ADDRESS = "Doha, The Pearl"
STUDIO_PHONE = "+974 5550 5301"
STUDIO_PHONE_URI = "tel:+97455505301"

BRAND_PRIMARY = "#675146"
BRAND_PRIMARY_DARK = "#523F36"
BRAND_CREAM = "#EFE7E0"
BRAND_CREAM_SOFT = "#FAF7F4"
BRAND_BORDER = "#DFD5CC"
BRAND_TEXT = "#3D2E26"
BRAND_MUTED = "#7C675B"


def resolve_public_base_url(base_url: Optional[str] = None) -> str:
    """Return an HTTPS public base URL, falling back to configured PUBLIC_API_BASE_URL."""
    raw = (base_url or getattr(settings, "PUBLIC_API_BASE_URL", "") or "https://api.inarayoga.com").strip().rstrip("/")
    if raw.startswith("http://") and not raw.startswith("http://localhost") and not raw.startswith("http://127.0.0.1"):
        raw = "https://" + raw[len("http://"):]
    return raw


def get_logo_url(base_url: Optional[str] = None) -> str:
    """Return the absolute URL to the hosted Inara Yoga PNG logo."""
    return f"{resolve_public_base_url(base_url)}/static/inara-logo.png"


def build_qr_url(target_url: str, size: int = 160) -> str:
    """Build a URL-encoded QR image URL styled in the Inara espresso brown tone."""
    from urllib.parse import quote

    encoded = quote(target_url, safe="")
    return (
        f"https://api.qrserver.com/v1/create-qr-code/"
        f"?size={size}x{size}&data={encoded}&color=675146&bgcolor=ffffff&margin=10"
    )


def render_branded_email(
    *,
    title: str,
    subtitle: str,
    body_html: str,
    footer_note: str,
    base_url: Optional[str] = None,
) -> str:
    """Wrap email body markup in the official Inara Yoga email layout."""
    logo_url = get_logo_url(base_url)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1.0"/>
  <title>{title}</title>
</head>
<body style="margin:0;padding:0;background-color:{BRAND_CREAM};
             font-family:'Helvetica Neue',Helvetica,Arial,sans-serif;color:{BRAND_TEXT};">
  <table width="100%" cellpadding="0" cellspacing="0"
         style="background-color:{BRAND_CREAM};padding:36px 16px;">
    <tr>
      <td align="center">
        <table width="600" cellpadding="0" cellspacing="0"
               style="max-width:600px;width:100%;background-color:#ffffff;border-radius:12px;
                      overflow:hidden;border:1px solid {BRAND_BORDER};
                      box-shadow:0 4px 18px rgba(103,81,70,0.08);">

          <!-- STUDIO HEADER WITH LOGO -->
          <tr>
            <td style="background-color:{BRAND_CREAM_SOFT};padding:32px 40px 24px;
                       text-align:center;border-bottom:2px solid {BRAND_CREAM};">
              <img src="{logo_url}" width="110" alt="{STUDIO_NAME}"
                   style="display:block;margin:0 auto 14px;height:auto;border:0;"/>
              <p style="margin:0;color:{BRAND_PRIMARY};font-size:13px;font-weight:600;
                        letter-spacing:1.2px;text-transform:uppercase;">
                {subtitle}
              </p>
            </td>
          </tr>

          <!-- BODY -->
          <tr>
            <td style="padding:36px 40px;">
              {body_html}
            </td>
          </tr>

          <!-- STUDIO BRANDING FOOTER -->
          <tr>
            <td style="background-color:{BRAND_CREAM_SOFT};padding:22px 40px;
                       text-align:center;border-top:1px solid {BRAND_BORDER};">
              <p style="margin:0 0 6px;font-size:13px;font-weight:700;color:{BRAND_PRIMARY};">
                {STUDIO_NAME}
              </p>
              <p style="margin:0 0 10px;font-size:12px;color:{BRAND_MUTED};line-height:1.5;">
                {STUDIO_ADDRESS} &nbsp;&bull;&nbsp;
                <a href="{STUDIO_PHONE_URI}" style="color:{BRAND_PRIMARY};text-decoration:none;font-weight:600;">
                  {STUDIO_PHONE}
                </a>
              </p>
              <p style="margin:0;font-size:11px;color:#9b8b80;line-height:1.5;">
                {footer_note}
              </p>
            </td>
          </tr>

        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""
