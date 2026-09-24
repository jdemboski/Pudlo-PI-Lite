from __future__ import annotations

_SECTION_ORDER = ["Program Operations", "NOAM Coil", "August Releases", "November Q4"]

_DOC_START = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>BIOS Weekly Update | Key Things to Know</title>
</head>
<body style="margin:0;padding:0;background:#eef1f5;font-family:Arial,sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#eef1f5;padding:24px 0;">
<tr><td align="center">
<table width="640" cellpadding="0" cellspacing="0" border="0" style="background:#ffffff;">
<tr>
  <td style="background:#1e2b4a;padding:18px 24px;">
    <p style="margin:0;font-size:18px;font-weight:700;color:#ffffff;">BIOS Weekly Update | Key Things to Know</p>
    <p style="margin:6px 0 0;font-size:11px;color:#c7d0de;">
      Issue Date: {issue_date} | For Internal Use Only &ndash; Do Not Distribute
    </p>
  </td>
</tr>
<tr>
  <td style="padding:20px 24px;">"""

_DOC_END = """  </td>
</tr>
<tr>
  <td style="padding:14px 24px;border-top:1px solid #dde3ec;">
    <p style="margin:0;font-size:10.5px;color:#7a869a;">
      This summary reflects program status as of the Issue Date above and may not capture developments since publication.
    </p>
  </td>
</tr>
</table>
</td></tr>
</table>
</body>
</html>"""


def _section_header(label: str) -> str:
    return (
        '<table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:22px 0 10px;">'
        '<tr><td style="border-bottom:2px solid #1e2b4a;padding-bottom:6px;">'
        f'<span style="font-size:13px;font-weight:700;color:#1e2b4a;'
        f'text-transform:uppercase;letter-spacing:0.6px;">{label}</span>'
        '</td></tr></table>'
    )


def _sub_section_header(label: str) -> str:
    return (
        '<table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:14px 0 8px;">'
        '<tr><td style="padding-bottom:4px;">'
        f'<span style="font-size:12px;font-weight:700;color:#2d5fa6;'
        f'text-transform:uppercase;letter-spacing:0.4px;">{label}</span>'
        '</td></tr></table>'
    )


def _item_card(title: str, body: str, status: str) -> str:
    if status == "open_risk":
        sym_color = "#D97706"
        sym = "&#9888;"
    else:
        sym_color = "#2D5FA6"
        sym = "&#10003;"
    return (
        '<table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom:12px;">'
        '<tr>'
        f'<td width="28" valign="top" style="padding:14px 0 14px 14px;border:1px solid #c7d0de;background:#ffffff;">'
        f'<span style="color:{sym_color};font-size:15px;font-weight:700;">{sym}</span>'
        '</td>'
        '<td valign="top" style="padding:14px 14px 14px 10px;border:1px solid #c7d0de;border-left:none;background:#ffffff;">'
        f'<p style="margin:0 0 4px 0;font-size:13px;font-weight:700;color:#1e2b4a;">{title}</p>'
        f'<p style="margin:0;font-size:12.5px;color:#333333;line-height:1.55;">{body}</p>'
        '</td>'
        '</tr></table>'
    )


def render_html(items: list[dict], issue_date: str) -> str:
    # Bucket items by section; Feb 2027 / Program Pulse always into pulse_items
    buckets: dict[str, list[dict]] = {s: [] for s in _SECTION_ORDER}
    pulse_items: list[dict] = []

    for item in items:
        sec = item.get("section", "Program Operations")
        if sec in ("February 2027 Q1", "Program Pulse"):
            pulse_items.append(item)
        elif sec in buckets:
            buckets[sec].append(item)
        else:
            buckets["Program Operations"].append(item)

    parts: list[str] = []

    for section in _SECTION_ORDER:
        sec_items = buckets[section]

        if section == "August Releases" and not sec_items:
            continue

        parts.append(_section_header(section))

        if section == "Program Operations":
            for item in sec_items:
                parts.append(_item_card(item["title"], item["body"], item["status"]))
            if pulse_items:
                parts.append(_sub_section_header("Program Pulse"))
                for item in pulse_items:
                    parts.append(_item_card(item["title"], item["body"], item["status"]))
        else:
            for item in sec_items:
                title = item["title"]
                if section == "August Releases" and item.get("august_prefix"):
                    title = f"{item['august_prefix']} &mdash; {title}"
                parts.append(_item_card(title, item["body"], item["status"]))

    body = "\n".join(parts)
    return _DOC_START.format(issue_date=issue_date) + "\n" + body + "\n" + _DOC_END
