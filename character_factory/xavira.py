"""Xavira API: request validation (before spending credit) and a small client.

The model and its price are never fixed here. The model comes from xavira.json,
the price from the API's own answer (and the operator's config for the estimate).
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable

from .errors import FactoryError

# Closed enums, copied from the Xavira docs (POST /v1/characters). They only guard against
# typos; with strict_enums=false an unknown value becomes a warning, so a newer API is not blocked.
MODELS = {"realistic-sharp-v1", "realistic-v2", "semireal-v1", "anime-v2", "anime-pure-v1"}
TRAIT_ENUMS: dict[str, set[str]] = {
    "gender": {"female", "male"},
    "ethnicity": {"white", "black", "hispanic", "middle-eastern", "indian", "east-asian", "south-east-asian"},
    "ageRange": {"18-22", "21-22", "23-29", "30-39", "40-plus", "50-plus"},
    "hairLength": {"short", "medium", "long"},
    "hairColor": {"black", "brown", "blonde", "red", "auburn", "grey", "white"},
    "build": {"petite", "slim", "athletic", "curvy", "voluptuous"},
    "breastSize": {"small", "medium", "large", "very-large", "huge"},
    "assSize": {"small", "medium", "large", "very-large", "huge"},
    "eyeColor": {"blue", "green", "brown", "hazel", "gray", "amber", "violet", "dark-brown"},
    "tattoos": {"none", "small", "sleeves", "heavy"},
}
REQUIRED_TRAITS = ("gender", "ageRange")
ALLOWED_BODY_KEYS = {"model_id", "traits", "scene", "appearance", "wait"}
SCENE_LIMIT, APPEARANCE_LIMIT = 1000, 300
AGE_RANGES = {"18-22": (18, 22), "21-22": (21, 22), "23-29": (23, 29), "30-39": (30, 39), "40-plus": (40, 200), "50-plus": (50, 200)}


def validate_request(body: dict, strict: bool, warnings: list[str], profile_age: int | None = None) -> list[str]:
    problems: list[str] = []
    unknown = set(body) - ALLOWED_BODY_KEYS
    if unknown:
        problems.append(f"xavira.json: izin verilmeyen alan(lar): {', '.join(sorted(unknown))} (callback_url gibi alanlar desteklenmez).")
    model = body.get("model_id")
    if not isinstance(model, str) or not model:
        problems.append("xavira.json: model_id zorunlu.")
    elif model not in MODELS:
        (problems if strict else warnings).append(f"xavira.json: bilinmeyen model_id '{model}' (bilinenler: {', '.join(sorted(MODELS))}).")
    traits = body.get("traits")
    if not isinstance(traits, dict) or not traits:
        problems.append("xavira.json: traits zorunlu ve boş olmamalı.")
        traits = {}
    for key in REQUIRED_TRAITS:
        if key not in traits:
            problems.append(f"xavira.json: traits.{key} zorunlu.")
    for key, value in traits.items():
        if key not in TRAIT_ENUMS:
            (problems if strict else warnings).append(f"xavira.json: bilinmeyen trait '{key}'.")
        elif value not in TRAIT_ENUMS[key]:
            (problems if strict else warnings).append(
                f"xavira.json: traits.{key}='{value}' geçersiz (geçerli: {', '.join(sorted(TRAIT_ENUMS[key]))})."
            )
    for key, limit in (("scene", SCENE_LIMIT), ("appearance", APPEARANCE_LIMIT)):
        value = body.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            problems.append(f"xavira.json: {key} metin olmalı.")
        else:
            if len(value) > limit:
                problems.append(f"xavira.json: {key} {limit} karakterden uzun ({len(value)}).")
            if not value.isascii():
                warnings.append(f"xavira.json: {key} yalnızca İngilizce olmalı (ASCII dışı karakter var).")
    if "wait" in body and body["wait"] is not False:
        warnings.append("xavira.json: 'wait' araç tarafından false yapılır.")
    age_range = traits.get("ageRange")
    if profile_age is not None and age_range in AGE_RANGES:
        lo, hi = AGE_RANGES[age_range]
        if not lo <= profile_age <= hi:
            warnings.append(f"Yaş uyumsuz olabilir: telegram.yaml {profile_age}, Xavira ageRange '{age_range}'.")
    return problems


def build_request(body: dict) -> dict:
    """The exact JSON that will be sent (async mode)."""
    out = {k: v for k, v in body.items() if k != "wait"}
    out["wait"] = False
    return out


def idempotency_key(slug: str, attempt: int) -> str:
    key = f"pcf-{slug}" if attempt <= 1 else f"pcf-{slug}-r{attempt}"
    return key[:100]


# ------------------------------------------------------------------- transport

@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> dict:
        try:
            data = json.loads(self.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}


Transport = Callable[[str, str, dict[str, str], bytes | None, float], Response]


def urllib_transport(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> Response:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (https enforced by callers)
            return Response(resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read())
    except urllib.error.HTTPError as exc:
        return Response(exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read())
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ConnectionError(str(getattr(exc, "reason", exc))) from exc


class XaviraError(FactoryError):
    def __init__(self, status: int, code: str, message: str, request_id: str = "", details: dict | None = None):
        self.status, self.code, self.request_id, self.details = status, code, request_id, details or {}
        suffix = f" (request_id={request_id})" if request_id else ""
        super().__init__(f"Xavira {status} {code}: {message}{suffix}")


class GenerationFailed(FactoryError):
    """The avatar render ended without an image. Xavira refunds these."""


@dataclass
class CreateResult:
    character_id: str
    generation_id: str
    status: str  # "completed" for a 201, "pending" for a 202
    avatar_url: str | None
    cost_credits: float | None
    credits_remaining: float | None
    raw_keys: tuple[str, ...] = ()


class XaviraClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        transport: Transport = urllib_transport,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        max_retries: int = 3,
        request_timeout: float = 60.0,
    ):
        if not api_key:
            raise FactoryError("Xavira API anahtarı boş.")
        self._base = base_url.rstrip("/")
        self._key = api_key
        self._transport, self._sleep, self._clock = transport, sleep, monotonic
        self._max_retries, self._timeout = max_retries, request_timeout

    # ------------------------------------------------------------ plumbing
    def _call(self, method: str, path: str, body: dict | None = None, idem: str | None = None) -> Response:
        headers = {"Authorization": f"Bearer {self._key}", "Accept": "application/json"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        if idem:
            headers["Idempotency-Key"] = idem
        attempt = 0
        while True:
            try:
                resp = self._transport(method, self._base + path, headers, data, self._timeout)
            except ConnectionError as exc:
                if attempt >= self._max_retries:
                    raise FactoryError(f"Xavira'ya ulaşılamadı: {exc}") from exc
                attempt += 1
                self._sleep(min(2 ** attempt, 30))
                continue
            if resp.status == 429 and attempt < self._max_retries:
                attempt += 1
                self._sleep(_retry_after(resp))
                continue
            if resp.status in (500, 502, 503) and attempt < self._max_retries and (idem or method == "GET"):
                attempt += 1
                self._sleep(min(2 ** attempt, 30))
                continue
            if resp.status >= 400:
                raise _error(resp)
            return resp

    # --------------------------------------------------------------- calls
    def account(self) -> dict:
        return self._call("GET", "/v1/account").json()

    def credits_remaining(self) -> float | None:
        value = self.account().get("credits_remaining")
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    def create_character(self, body: dict, idem: str) -> CreateResult:
        resp = self._call("POST", "/v1/characters", build_request(body), idem)
        data = resp.json()
        cid, gid = data.get("character_id"), data.get("generation_id")
        if not isinstance(cid, str) or not cid or not isinstance(gid, str) or not gid:
            raise FactoryError("Xavira cevabında character_id/generation_id yok; beklenmeyen cevap.")
        return CreateResult(
            character_id=cid,
            generation_id=gid,
            status=str(data.get("status") or ("completed" if data.get("avatar_url") else "pending")),
            avatar_url=data.get("avatar_url") if isinstance(data.get("avatar_url"), str) else None,
            cost_credits=_num(data.get("cost_credits")),
            credits_remaining=_num(data.get("credits_remaining")),
            raw_keys=tuple(sorted(data)),
        )

    def wait_for_avatar(self, generation_id: str, interval: float, timeout: float) -> tuple[str, dict]:
        """Poll until the avatar exists. Returns (output_url, last response)."""
        deadline = self._clock() + timeout
        while True:
            data = self._call("GET", f"/v1/generations/{generation_id}").json()
            status = data.get("status")
            if status == "completed":
                url = data.get("output_url")
                if not isinstance(url, str) or not url:
                    raise FactoryError("Üretim tamamlandı ama output_url yok.")
                return url, data
            if status in ("failed", "cancelled", "timed_out"):
                raise GenerationFailed(
                    f"Avatar üretimi '{status}' ile bitti: {data.get('error_message') or 'neden belirtilmedi'}. "
                    "Xavira başarısız üretimlerde krediyi iade eder."
                )
            if self._clock() >= deadline:
                raise FactoryError(
                    f"Avatar {timeout:.0f} sn içinde hazır olmadı (durum: {status}). "
                    "Üretim sürüyor olabilir; aynı komutla 'resume' çalıştır, ikinci kredi harcanmaz."
                )
            self._sleep(interval)

    def download(self, url: str, max_bytes: int) -> bytes:
        """Fetch the finished image. The API key is NOT sent to this (public storage) address."""
        if not url.startswith("https://"):
            raise FactoryError("Görsel adresi https değil; indirilmedi.")
        resp = self._transport("GET", url, {"Accept": "image/*"}, None, self._timeout)
        if resp.status != 200:
            raise FactoryError(f"Görsel indirilemedi (HTTP {resp.status}).")
        if len(resp.body) > max_bytes:
            raise FactoryError("Görsel beklenenden büyük; indirme reddedildi.")
        return resp.body


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _retry_after(resp: Response) -> float:
    try:
        return min(max(float(resp.headers.get("retry-after", "5")), 1.0), 60.0)
    except ValueError:
        return 5.0


def _error(resp: Response) -> XaviraError:
    body = resp.json()
    err = body.get("error") if isinstance(body.get("error"), dict) else {}
    return XaviraError(
        resp.status,
        str(err.get("code") or "error"),
        str(err.get("message") or "bilinmeyen hata"),
        str(err.get("request_id") or body.get("request_id") or resp.headers.get("x-request-id", "")),
        err.get("details") if isinstance(err.get("details"), dict) else None,
    )
