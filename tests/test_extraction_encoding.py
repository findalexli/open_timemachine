"""Encoding decisions must depend on archived declarations, not installed guesses."""

import pytest
from bs4 import dammit

from open_timemachine.ingest import _decode_payload, _extract


def test_archived_http_big5_header_is_honored():
    raw = "<html><head><title>回首頁</title></head><body><p>回首頁</p></body></html>".encode("big5")
    title, text, published = _extract(raw, "text/html; charset=Big5")
    assert title == text == "回首頁" and published is None


def test_optional_charset_detector_cannot_change_extraction(monkeypatch):
    def forbidden_detector(*args, **kwargs):
        raise AssertionError("byte guessing must never be invoked by extraction v3")

    monkeypatch.setattr(dammit, "_chardet_dammit", forbidden_detector)
    raw = "<html><head><title>回首頁</title></head><body><p>回首頁</p></body></html>".encode("big5")
    assert _extract(raw, "text/html; charset=Big5")[:2] == ("回首頁", "回首頁")
    assert _extract(b"<p>unknown byte \x80</p>", "text/html")[1] == "unknown byte \ufffd"


def test_bom_overrides_conflicting_http_and_html_charsets():
    raw = b"\xef\xbb\xbf" + '<meta charset="windows-1252"><p>€</p>'.encode()
    assert _decode_payload(raw, "text/html; charset=Big5")[1] == "utf-8"
    assert _extract(raw, "text/html; charset=Big5")[1] == "€"


def test_http_charset_overrides_conflicting_html_metadata():
    raw = '<meta charset="utf-8"><p>回首頁</p>'.encode("big5")
    assert _extract(raw, 'text/html; charset="Big5"')[1] == "回首頁"


@pytest.mark.parametrize("meta", [
    b'<meta charset="iso-8859-1">',
    b'<meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1">',
])
def test_whatwg_meta_labels_use_windows_1252_alias(meta):
    decoded, encoding = _decode_payload(meta + b"<p>\x80</p>", "text/html")
    assert encoding == "windows-1252" and "€" in decoded
    assert _extract(meta + b"<p>\x80</p>", "text/html")[1] == "€"


def test_whatwg_gb2312_label_maps_to_gbk():
    raw = '<meta charset="gb2312"><p>汉字</p>'.encode("gbk")
    assert _decode_payload(raw, "text/html")[1] == "gbk"
    assert _extract(raw, "text/html")[1] == "汉字"


@pytest.mark.parametrize("content_type", [
    "text/plain", "text/plain; charset=unknown-charset", "text/plain; charset=unicode_escape",
    "text/plain; charset=base64_codec",
])
def test_missing_or_nonweb_charsets_use_fixed_utf8_replacement(content_type):
    text, encoding = _decode_payload(b"\\u0041 \x80", content_type)
    assert text == "\\u0041 \ufffd" and encoding == "utf-8"


def test_charset_inside_comment_or_script_is_not_a_declaration():
    body = b'<!-- <meta charset="windows-1252"> --><script>"<meta charset=windows-1252>"</script><p>\x80</p>'
    assert _decode_payload(body, "text/html")[1] == "utf-8"
    assert _extract(body, "text/html")[1] == "\ufffd"


def test_late_charset_declaration_does_not_change_encoding_policy():
    body = b" " * 1024 + b'<meta charset="windows-1252"><p>\x80</p>'
    assert _decode_payload(body, "text/html")[1] == "utf-8"
    assert _extract(body, "text/html")[1] == "\ufffd"


def test_meta_utf16_label_without_bom_uses_utf8():
    body = b'<meta charset="utf-16"><p>plain content</p>'
    assert _decode_payload(body, "text/html")[1] == "utf-8"
    assert _extract(body, "text/html")[1] == "plain content"
