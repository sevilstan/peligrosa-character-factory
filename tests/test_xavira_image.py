import json

import pytest

from character_factory.errors import FactoryError
from character_factory.image import inspect_image
from character_factory.xavira import GenerationFailed, Response, XaviraClient, XaviraError, build_request, idempotency_key

from .conftest import API_KEY, FakeXavira, make_image

BODY = {"model_id": "realistic-v2", "traits": {"gender": "female", "ageRange": "23-29"}}


def client(api, sleeps=None, retries=3):
    s = sleeps if sleeps is not None else []
    return XaviraClient("https://api.xavira.ai", API_KEY, transport=api, sleep=s.append, max_retries=retries), s


def test_request_is_async_and_never_mutates_input():
    original = dict(BODY, wait=True)
    assert build_request(original)["wait"] is False and original["wait"] is True


def test_idempotency_keys():
    assert idempotency_key("mira", 1) == "pcf-mira" and idempotency_key("mira", 3) == "pcf-mira-r3"
    assert len(idempotency_key("a" * 300, 1)) <= 100


def test_create_sends_key_header_and_parses_cost_from_response():
    api = FakeXavira()
    api.cost = 2.0
    c, _ = client(api)
    r = c.create_character(BODY, "k1")
    assert r.cost_credits == 2.0 and r.character_id.startswith("char-") and api.idem_keys == ["k1"]
    assert c.create_character(BODY, "k1").character_id == r.character_id and len(api.posts) == 1  # replay: no second charge


def test_wait_polls_until_completed():
    api = FakeXavira()
    api.pending_polls = 3
    c, sleeps = client(api)
    url, _ = c.wait_for_avatar("gen-1", 0.5, 30)
    assert url == "https://cdn.example/avatar.png" and sleeps == [0.5, 0.5, 0.5]


@pytest.mark.parametrize("status", ["failed", "cancelled", "timed_out"])
def test_terminal_failure_is_reported_as_refunded(status):
    api = FakeXavira()
    api.fail_generation = True
    c, _ = client(api)
    with pytest.raises(GenerationFailed, match="iade"):
        c.wait_for_avatar("gen-1", 0, 30)


def test_wait_timeout_points_to_resume():
    api = FakeXavira()
    api.pending_polls = 10**6
    t = {"now": 0.0}
    c = XaviraClient("https://api.xavira.ai", API_KEY, transport=api, sleep=lambda s: t.__setitem__("now", t["now"] + s), monotonic=lambda: t["now"])
    with pytest.raises(FactoryError, match="resume"):
        c.wait_for_avatar("gen-1", 5, 20)


def test_429_honours_retry_after_then_succeeds():
    api = FakeXavira()
    api.post_responses = [Response(429, {"retry-after": "7"}, b'{"error":{"code":"rate_limited","message":"slow"}}')]
    c, sleeps = client(api)
    assert c.create_character(BODY, "k").character_id
    assert sleeps == [7.0]


def test_502_is_retried_for_post_with_idempotency_key():
    api = FakeXavira()
    api.post_responses = [Response(502, {}, b'{"error":{"code":"upstream_error","message":"x"}}')]
    c, sleeps = client(api)
    assert c.create_character(BODY, "k").character_id and len(sleeps) == 1


def test_gives_up_after_max_retries():
    api = FakeXavira()
    api.post_responses = [Response(429, {"retry-after": "1"}, b"{}")] * 10
    c, _ = client(api, retries=2)
    with pytest.raises(XaviraError) as e:
        c.create_character(BODY, "k")
    assert e.value.status == 429


def test_network_errors_are_retried_then_reported():
    calls = []

    def down(*a):
        calls.append(1)
        raise ConnectionError("no route")

    c = XaviraClient("https://api.xavira.ai", API_KEY, transport=down, sleep=lambda s: None, max_retries=2)
    with pytest.raises(FactoryError, match="ulaşılamadı"):
        c.account()
    assert len(calls) == 3


def test_error_shape_is_parsed_with_request_id():
    api = FakeXavira()
    api.post_error = (402, "insufficient_credits")
    c, _ = client(api)
    with pytest.raises(XaviraError) as e:
        c.create_character(BODY, "k")
    assert e.value.code == "insufficient_credits" and "req1" in str(e.value)


def test_unexpected_success_body_is_rejected():
    c = XaviraClient("https://api.xavira.ai", API_KEY, transport=lambda *a: Response(202, {}, b"{}"), sleep=lambda s: None)
    with pytest.raises(FactoryError, match="beklenmeyen"):
        c.create_character(BODY, "k")


def test_download_never_sends_the_api_key():
    seen = []

    def spy(method, url, headers, body, timeout):
        seen.append(headers)
        return Response(200, {}, make_image())

    c = XaviraClient("https://api.xavira.ai", API_KEY, transport=spy)
    c.download("https://cdn.example/a.png", 10**7)
    assert all("Authorization" not in h for h in seen)
    with pytest.raises(FactoryError, match="https"):
        c.download("http://cdn.example/a.png", 10**7)
    with pytest.raises(FactoryError, match="büyük"):
        c.download("https://cdn.example/a.png", 10)


def test_empty_key_rejected():
    with pytest.raises(FactoryError):
        XaviraClient("https://api.xavira.ai", "")


# ---------------------------------------------------------------- images
@pytest.mark.parametrize("fmt,ext", [("PNG", "png"), ("JPEG", "jpg"), ("WEBP", "webp")])
def test_real_format_decides_extension(fmt, ext):
    assert inspect_image(make_image(fmt)).ext == ext


def test_png_bytes_are_png_even_if_url_said_jpg():
    assert inspect_image(make_image("PNG")).ext == "png"


@pytest.mark.parametrize("data", [b"", b"GIF89a....", b"<html></html>", b"\x89PNG\r\n\x1a\ntruncated"])
def test_bad_images_rejected(data):
    with pytest.raises(FactoryError):
        inspect_image(data)


def test_gif_rejected_as_unsupported():
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("P", (30, 40)).save(buf, "GIF")
    with pytest.raises(FactoryError, match="Desteklenmeyen"):
        inspect_image(buf.getvalue())


def test_ratio_warning_only_when_far_from_3_4():
    assert inspect_image(make_image("PNG", (300, 400))).warnings == ()
    assert inspect_image(make_image("PNG", (400, 400))).warnings
