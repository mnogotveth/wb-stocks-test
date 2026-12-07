import io
import logging

import pytest

from wbstocks.masking import MASK, MaskingFormatter, Secret, mask_headers, redact


def test_mask_headers_any_case(fake_token):
    for key in ("Authorization", "authorization", "AUTHORIZATION"):
        masked = mask_headers({key: fake_token, "Content-Type": "application/json"})
        assert masked[key] == MASK
        assert masked["Content-Type"] == "application/json"


def test_mask_headers_does_not_mutate(fake_token):
    h = {"Authorization": fake_token}
    mask_headers(h)
    assert h["Authorization"] == fake_token


@pytest.mark.parametrize("text", [
    "Authorization: {t}",
    "authorization: Bearer {t}",
    "{{'Authorization': '{t}', 'Accept': '*/*'}}",
    '{{"authorization": "{t}"}}',
    "authorization={t}&x=1",
])
def test_redact_auth_patterns_without_knowing_token(text):
    other = "someOtherTokenValue_ABCDEFGH12345"
    out = redact(text.format(t=other))
    assert other not in out
    assert MASK in out


def test_redact_known_token_anywhere(fake_token):
    out = redact("url=https://x/?k={} body={{'t': '{}'}}".format(fake_token, fake_token), [fake_token])
    assert fake_token not in out


def make_logger(fake_token):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(MaskingFormatter("%(levelname)s %(message)s", secrets=[fake_token]))
    logger = logging.getLogger("test_masking")
    logger.handlers[:] = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    return logger, stream


def test_formatter_masks_message_args_and_traceback(fake_token):
    logger, stream = make_logger(fake_token)
    logger.info("запрос: headers=%s", {"Authorization": fake_token})
    logger.info("токен в тексте %s", fake_token)
    try:
        raise RuntimeError("упало с токеном " + fake_token)
    except RuntimeError:
        logger.exception("ошибка")
    out = stream.getvalue()
    assert fake_token not in out
    assert "RuntimeError" in out  # трейсбек на месте, только без токена
    assert out.count(MASK) >= 3


def test_secret_printing(fake_token):
    s = Secret(fake_token)
    assert s.get() == fake_token
    for text in (str(s), repr(s), f"{s}", "{}".format(s), "%s" % s, str([s]), str({"t": s})):
        assert fake_token not in text


OTHER = "someOtherTokenValue_ABCDEFGH12345"


@pytest.mark.parametrize("text", [
    "[('Authorization', '{t}')]",
    "[(b'Authorization', b'{t}')]",
    "Authorization: Basic {t}",
    '{{\\"Authorization\\": \\"{t}\\"}}',
    "Proxy-Authorization: {t}",
])
def test_redact_more_forms(text):
    out = redact(text.format(t=OTHER))
    assert OTHER not in out
    assert MASK in out


def test_mask_headers_bytes_and_proxy():
    masked = mask_headers({b"Authorization": b"x", "Proxy-Authorization": "y", "Accept": "*/*"})
    assert masked[b"Authorization"] == MASK
    assert masked["Proxy-Authorization"] == MASK
    assert masked["Accept"] == "*/*"


def test_redact_leaves_normal_text():
    text = "PUT https://marketplace-api.essentq.ru/api/v3/stocks/529547 -> 204, пачка 1000"
    assert redact(text) == text
