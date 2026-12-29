"""The ASN email (subject, sender, body, no provider name) and the welcome email's help contact."""

import pytest

from app.core.config import get_settings
from app.services import email_sender
from app.services.asn_xml_generator_service import extract_asn_po_numbers, get_asn_email_subject
from app.services.email_sender import branded_sender, render_supplier_welcome_email, send_asn_dispatch_email

XML = """<SdDataSlice><SdPackingSlip>
<SdPackingSlipLine><OrderNumber>2001669024</OrderNumber></SdPackingSlipLine>
<SdPackingSlipLine><OrderNumber>2001669024</OrderNumber></SdPackingSlipLine>
<SdPackingSlipLine><OrderNumber>2001666082</OrderNumber></SdPackingSlipLine>
</SdPackingSlip></SdDataSlice>"""


def test_subject_has_only_partner_id_and_po():
    assert get_asn_email_subject("1122", ["2001669024"]) == "Partner ID 0000001122 - PO 2001669024"
    assert get_asn_email_subject("0000001122", ["1", "2"]) == "Partner ID 0000001122 - PO 1, 2"
    assert get_asn_email_subject("1122", list("12345")) == "Partner ID 0000001122 - PO 1, 2, 3 (+2 more)"
    assert get_asn_email_subject("1122", []) == "Partner ID 0000001122"
    assert "\n" not in get_asn_email_subject("1122", ["12\nBcc: x@example.com"])


def test_po_numbers_come_from_the_xml_without_repeats():
    assert extract_asn_po_numbers(XML) == ["2001669024", "2001666082"]
    assert extract_asn_po_numbers("") == []
    assert extract_asn_po_numbers("not xml") == []


def test_sender_name_is_always_asn_portal():
    assert branded_sender("ANS Portal <asn@example.com>") == "ASN Portal <asn@example.com>"
    assert branded_sender("asn@example.com") == "ASN Portal <asn@example.com>"


def test_dispatch_email(monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, **kwargs): ...
        def __enter__(self): return self
        def __exit__(self, *args): ...
        def starttls(self): ...
        def login(self, *args): ...
        def send_message(self, msg): sent.append(msg)

    monkeypatch.setattr(email_sender.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(get_settings(), "SMTP_FROM_EMAIL", "ANS Portal <asn@example.com>")
    assert send_asn_dispatch_email(
        to_email="orders@example.com", asn_number="ASN-003", shipment_number="00000003", supplier_code="1122",
        supplier_name="A & B <Fabric>", xml_content=XML, xml_filename="PL.xml",
        email_subject="Partner ID 0000001122 - PO 2001669024", po_numbers=["2001669024"],
    )
    msg = sent[0]
    assert msg["From"] == "ASN Portal <asn@example.com>"
    parts = {p.get_content_type(): p.get_payload(decode=True).decode() for p in msg.walk() if not p.is_multipart()}
    for body in (parts["text/plain"], parts["text/html"]):
        assert "Advanced Shipping Note (ASN)" in body
        assert "2001669024" in body
        assert "iungo" not in body.lower()
        assert "notice" not in body.lower()
    assert "A &amp; B &lt;Fabric&gt;" in parts["text/html"]


@pytest.mark.parametrize("lang", ["en", "it", "zh-CN"])
def test_welcome_email_uses_the_configured_help_contact(monkeypatch, lang):
    def render():
        return "".join(render_supplier_welcome_email("S", "1122", "pw", "https://p.example.com", lang))

    monkeypatch.setattr(get_settings(), "SUPPORT_EMAIL", "help@example.com")
    assert "help@example.com" in render()
    monkeypatch.setattr(get_settings(), "SUPPORT_EMAIL", "")
    monkeypatch.setattr(get_settings(), "SMTP_FROM_EMAIL", "ASN Portal <no-reply@asnplatform.local>")
    text = render()
    assert "mailto:" not in text and "{support}" not in text
