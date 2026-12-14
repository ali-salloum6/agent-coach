"""Read workouts from the Strong app, so the coach sees every logged set.

Strong has no public API. This talks to the private sync API the Strong app
itself uses (https://back.strong.app), as documented by the open-source
projects jerhinesmith/strong-mcp (MIT) and tolik518/strong-api-workout-sync.
It only reads; nothing is ever written back to Strong.

Sign-in happens once, from Telegram (/strong_login): the password is sent to
Strong to get a token pair and is never stored. Strong e-mails a 6-digit code
the first time a device signs in (MFA); the bot asks for it. After that the
rotating tokens in data/<agent>/strong/token.json keep the session alive.

Workouts are cached in data/<agent>/strong/snapshot.json and re-synced when
older than SYNC_MAX_AGE, so the coach's tool reads fresh data before it
answers. The bot also syncs in the background, and every sync rewrites the
coach's lift log (ledger LIFTS) from Strong, so Strong is the one record of
training. Sets told in chat stay only for days newer than Strong's latest
workout: Strong uploads a workout when it is finished, not while it runs.
Uses only the standard library, so it adds no dependencies.
"""

from __future__ import annotations

import asyncio
import base64
import html
from html.parser import HTMLParser
import http.cookiejar
import json
import logging
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import config
import ledger

log = logging.getLogger(__name__)

BASE_URL = "https://back.strong.app"
PAGE_LIMIT = 200  # Strong rejects anything above 200.
SYNC_MAX_AGE = 10 * 60  # seconds
CATALOG_MAX_AGE = 24 * 3600
TIMEOUT = 30
# The address the Strong app registers for finished MFA challenges. Strong's code
# page only serves its form for this one; the page answers a correct code with a
# link to it carrying the token, which is read here and never opened.
MFA_CALLBACK = "strongapp://mfa-redirect"
CLIENT_HEADERS = {
    "X-Client-Platform": "ios",
    "X-Client-Version": "6.4.2",
    "X-Client-Build": "8332",
    "User-Agent": "Strong iOS",
    "Accept": "application/json",
}
_JWT_USER_CLAIM = "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/nameidentifier"
_WEIGHT_CELLS = {"BARBELL_WEIGHT", "DUMBBELL_WEIGHT", "WEIGHTED_BODYWEIGHT", "WEIGHT", "OTHER_WEIGHT", "ASSISTED_BODYWEIGHT"}
_SKIP_CELLS = {"REST_TIMER", "NOTE"}


class StrongError(Exception):
    """A message that can be shown to the user as is."""


class NotConnected(StrongError):
    pass


@dataclass
class MfaChallenge:
    challenge: str
    redirect_url: str
    message: str


@dataclass
class Response:
    status: int
    text: str
    location: str | None = None
    url: str | None = None  # the final address, after any redirects the opener followed


# ---------------------------------------------------------------------------
# HTTP. One function, so tests can replace it.


def _request(
    method: str,
    url: str,
    *,
    json_body: dict | None = None,
    form: dict | None = None,
    headers: dict | None = None,
    opener: urllib.request.OpenerDirector | None = None,
) -> Response:
    data = None
    all_headers = dict(headers or {})
    if json_body is not None:
        data = json.dumps(json_body).encode()
        all_headers["Content-Type"] = "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
        all_headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=all_headers, method=method)
    open_ = (opener or _NO_REDIRECT).open
    try:
        with open_(req, timeout=TIMEOUT) as r:
            return Response(r.status, r.read().decode("utf-8", "replace"), r.headers.get("Location"), r.geturl())
    except urllib.error.HTTPError as e:
        return Response(e.code, e.read().decode("utf-8", "replace"), e.headers.get("Location"))
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise StrongError(f"Could not reach Strong ({type(e).__name__}).") from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # keep 3xx as responses
        return None


_NO_REDIRECT = urllib.request.build_opener(_NoRedirect())


# ---------------------------------------------------------------------------
# Files.


def strong_dir(slug: str) -> Path:
    return config.DATA_DIR / slug / "strong"


def _read_json(path: Path) -> dict | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: dict, *, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def _token_path(slug: str) -> Path:
    return strong_dir(slug) / "token.json"


def _snapshot_path(slug: str) -> Path:
    return strong_dir(slug) / "snapshot.json"


def _catalog_path(slug: str) -> Path:
    return strong_dir(slug) / "catalog.json"


def connected(slug: str) -> bool:
    return _token_path(slug).exists()


def disconnect(slug: str) -> None:
    """Forget the tokens and cached workouts (the device id stays trusted)."""
    for path in (_token_path(slug), _snapshot_path(slug)):
        path.unlink(missing_ok=True)


def _device_id(slug: str) -> str:
    """A stable id per install; Strong skips the e-mailed code once it trusts it."""
    path = strong_dir(slug) / "device.json"
    stored = _read_json(path)
    if stored and stored.get("deviceId"):
        return stored["deviceId"]
    device_id = str(uuid.uuid4()).upper()
    _write_json(path, {"deviceId": device_id}, private=True)
    return device_id


# ---------------------------------------------------------------------------
# Sign-in.


def _jwt_claims(token: str) -> tuple[str, float]:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return str(claims[_JWT_USER_CLAIM]), float(claims["exp"])
    except (IndexError, KeyError, ValueError) as e:
        raise StrongError("Strong sent a token I could not read.") from e


def _save_tokens(slug: str, data: dict, device_id: str) -> None:
    access, refresh = data.get("accessToken"), data.get("refreshToken")
    if not isinstance(access, str) or not isinstance(refresh, str):
        raise StrongError("Strong's answer had no tokens.")
    user_id, exp = _jwt_claims(access)
    _write_json(
        _token_path(slug),
        {"accessToken": access, "refreshToken": refresh, "userId": user_id,
         "deviceId": device_id, "expiresAt": exp},
        private=True,
    )


def login(slug: str, email: str, password: str) -> MfaChallenge | None:
    """Sign in. Returns a challenge when Strong e-mails a code, else None (signed in)."""
    device_id = _device_id(slug)
    r = _request(
        "POST", f"{BASE_URL}/auth/login",
        json_body={"usernameOrEmail": email.strip(), "password": password, "deviceId": device_id},
        headers=CLIENT_HEADERS,
    )
    body = _loads(r.text)
    if r.status == 403 and body.get("code") == "MFA_REQUIRED" and isinstance(body.get("challenge"), str):
        return MfaChallenge(
            challenge=body["challenge"],
            redirect_url=body.get("redirectUrl") or f"https://auth.strongapp.com/auth/mfa/{body['challenge']}",
            message=body.get("messageToUser") or "Strong sent a verification code to your e-mail.",
        )
    if not 200 <= r.status < 300:
        said = _strong_said(body)
        log.warning("Strong login refused: HTTP %s, code=%s, message=%s",
                    r.status, body.get("code"), said or "-")
        detail = f" Strong said: {said}" if said else ""
        if r.status in (401, 403):
            raise StrongError(f"Strong did not accept that e-mail and password (HTTP {r.status}).{detail}")
        raise StrongError(f"Strong sign-in failed (HTTP {r.status}).{detail}")
    _save_tokens(slug, body, device_id)
    return None


def _strong_said(body: dict) -> str:
    """Strong's own error text from a JSON answer, short, for the user and the log."""
    for key in ("messageToUser", "message", "title", "error", "code"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:200]
    return ""


_REDIRECT_RE = re.compile(r'(?:window\.location(?:\.href)?\s*=\s*|data-redirect=)["\']([^"\']+)["\']')


_FORM_HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
                  "(KHTML, like Gecko) Mobile/15E148",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


class _Forms(HTMLParser):
    """Every <form> on a page with its inputs, as a browser would submit them."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[dict] = []
        self.title = ""
        self._in_title = False
        self._current: dict | None = None
        self._loose: dict | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "form":
            self._current = {"action": a.get("action", ""), "method": a.get("method", "get").lower(),
                             "id": a.get("id", ""), "inputs": []}
            self.forms.append(self._current)
        elif tag in ("input", "button") and a.get("name"):
            if self._current is None:  # inputs outside any <form>: post them to the page itself
                if self._loose is None:
                    self._loose = {"action": "", "method": "post", "id": "", "inputs": []}
                    self.forms.append(self._loose)
                target = self._loose
            else:
                target = self._current
            target["inputs"].append(
                {"name": a["name"], "type": a.get("type", "text").lower(), "value": a.get("value", ""),
                 "tag": tag})
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._current = None
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data.strip()


def _code_fields(form: dict) -> list[str]:
    return [i["name"] for i in form["inputs"]
            if i["type"] not in ("hidden", "submit", "button", "checkbox", "radio")
            and re.search(r"code|otp|digit|token", i["name"], re.I)]


def _page_outline(page: Response, forms: _Forms) -> str:
    """The shape of a page for the log: no field values, no query string."""
    url = urllib.parse.urlsplit(page.url or "")
    parts = [f"HTTP {page.status}", f"{url.netloc}{url.path}", f"title={forms.title[:80]!r}",
             f"{len(page.text)} bytes"]
    for f in forms.forms:
        fields = ",".join(f"{i['name']}:{i['type']}" for i in f["inputs"])
        parts.append(f"form(id={f['id']!r} method={f['method']} action={urllib.parse.urlsplit(f['action']).path!r}"
                     f" fields=[{fields}])")
    if not forms.forms:
        parts.append("no <form>; scripts=%d" % len(re.findall(r"<script", page.text, re.I)))
    return " ".join(parts)


def _save_debug_page(slug: str, name: str, text: str) -> None:
    try:
        path = strong_dir(slug) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        os.chmod(path, 0o600)
    except OSError:
        log.warning("Could not save %s", name, exc_info=True)


def submit_mfa_code(slug: str, mfa: MfaChallenge, code: str) -> None:
    """Finish sign-in with the 6-digit code Strong e-mailed."""
    code = re.sub(r"\D", "", code)
    if len(code) != 6:
        raise StrongError("The code should be 6 digits.")
    jar = http.cookiejar.CookieJar()
    cookies = urllib.request.HTTPCookieProcessor(jar)
    sep = "&" if "?" in mfa.redirect_url else "?"
    form_url = f"{mfa.redirect_url}{sep}redirectUrl={urllib.parse.quote(MFA_CALLBACK, safe='')}"
    # The form page may redirect (as a browser would follow); the POST must not,
    # because its redirect goes to the made-up callback address.
    page = _request("GET", form_url, headers=_FORM_HEADERS,
                    opener=urllib.request.build_opener(cookies))
    page.url = page.url or form_url
    parsed = _Forms()
    parsed.feed(page.text)
    outline = _page_outline(page, parsed)
    log.info("Strong MFA page: %s", outline)
    form = next((f for f in parsed.forms if _code_fields(f)), None) \
        or next((f for f in parsed.forms if f["method"] == "post"), None) \
        or next((f for f in parsed.forms if f["inputs"]), None)
    if page.status != 200 or form is None:
        _save_debug_page(slug, "mfa_page.html", page.text)
        log.warning("Strong MFA page had no code form: %s", outline)
        raise StrongError(f"Strong's code page did not load (HTTP {page.status}). Send /strong_login again.")
    fields: dict[str, str] = {}
    for i in form["inputs"]:
        if i["type"] in ("checkbox", "radio") or i["tag"] == "button":
            continue
        fields[i["name"]] = i["value"]
    names = _code_fields(form)
    if len(names) == len(code) and len(names) > 1:
        fields.update(dict(zip(names, code)))
    elif names:
        fields[names[0]] = code
    else:
        fields["Code"] = code
    for key in list(fields):
        if key.lower() == "redirecturl" and not fields[key]:
            fields[key] = MFA_CALLBACK
        elif key.lower() == "challengeid" and not fields[key]:
            fields[key] = mfa.challenge
    post_url = urllib.parse.urljoin(page.url, form["action"]) if form["action"] else page.url
    r = _request("POST", post_url, form=fields, headers=_FORM_HEADERS,
                 opener=urllib.request.build_opener(_NoRedirect(), cookies))
    target = _mfa_link(r.location or "") or _mfa_link(_html_unescape(r.text))
    if not target:
        found = _REDIRECT_RE.search(r.text)
        target = _html_unescape(found.group(1)) if found else None
        if target and "token=" not in target:
            target = None
    if not target:
        after = _Forms()
        after.feed(r.text)
        log.warning("Strong MFA code refused: redirect=%s, %s", bool(r.location),
                    _page_outline(Response(r.status, r.text, r.location, post_url), after))
        _save_debug_page(slug, "mfa_answer.html", r.text)
        if re.search(r"too many attempts", r.text, re.I):
            raise StrongError("Strong says too many attempts. Send /strong_login again for a new code.")
        raise StrongError("Strong did not accept that code. Check it and send it again.")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(target).query)
    token = (query.get("token") or [None])[0]
    challenge = (query.get("challenge") or [mfa.challenge])[0]
    if not token:
        raise StrongError("Strong's answer to the code was not what I expected.")
    v = _request("POST", f"{BASE_URL}/auth/mfa/verify",
                 json_body={"token": token, "challenge": challenge}, headers=CLIENT_HEADERS)
    if not 200 <= v.status < 300:
        log.warning("Strong MFA verify: HTTP %s, message=%s", v.status, _strong_said(_loads(v.text)) or "-")
        raise StrongError(f"Strong did not finish the sign-in (HTTP {v.status}).")
    _save_tokens(slug, _loads(v.text), _device_id(slug))


def _mfa_link(text: str) -> str | None:
    """The strongapp://mfa-redirect?challenge=…&token=… link in a header or page, if any."""
    found = re.search(re.escape(MFA_CALLBACK) + r"""[^\s"'<>`]*""", text)
    return found.group(0) if found and "token=" in found.group(0) else None


def _html_unescape(text: str) -> str:
    return html.unescape(text)


def _loads(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _access_token(slug: str) -> tuple[str, str]:
    """A valid access token and the user id, refreshing the rotating pair if needed."""
    tokens = _read_json(_token_path(slug))
    if not tokens:
        raise NotConnected("Strong is not connected yet. Send /strong_login to connect it.")
    if time.time() < tokens["expiresAt"] - 60:
        return tokens["accessToken"], tokens["userId"]
    r = _request(
        "POST", f"{BASE_URL}/auth/login/refresh",
        json_body={"deviceId": tokens["deviceId"], "accessToken": tokens["accessToken"],
                   "refreshToken": tokens["refreshToken"]},
        headers=CLIENT_HEADERS,
    )
    if r.status in (400, 401, 403):
        raise NotConnected("The Strong session has ended. Send /strong_login to connect it again.")
    if not 200 <= r.status < 300:
        raise StrongError(f"Strong token refresh failed (HTTP {r.status}).")
    _save_tokens(slug, _loads(r.text), tokens["deviceId"])
    fresh = _read_json(_token_path(slug)) or {}
    return fresh["accessToken"], fresh["userId"]


# ---------------------------------------------------------------------------
# Sync.


def _empty_snapshot() -> dict:
    return {"log": {}, "measurement": {}, "continuation": None, "syncedAt": None}


def _get_json(url: str, token: str | None) -> dict:
    headers = dict(CLIENT_HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    r = _request("GET", url, headers=headers)
    if r.status in (401, 403):
        raise NotConnected("The Strong session has ended. Send /strong_login to connect it again.")
    if not 200 <= r.status < 300:
        raise StrongError(f"Strong returned HTTP {r.status}.")
    return _loads(r.text)


def _next_cursor(page: dict) -> str | None:
    href = ((page.get("_links") or {}).get("next") or {}).get("href")
    if not isinstance(href, str):
        return None
    query = href.split("?", 1)[1] if "?" in href else href
    return (urllib.parse.parse_qs(query).get("continuation") or [None])[0]


def _walk(snapshot: dict, token: str, user_id: str, cursor: str | None) -> dict:
    for _ in range(500):  # a hard stop, far above any real account
        # `continuation` must be sent even when empty, or Strong silently truncates.
        url = (f"{BASE_URL}/api/users/{user_id}/?include=log&include=measurement"
               f"&limit={PAGE_LIMIT}&continuation={urllib.parse.quote(cursor or '', safe='')}")
        page = _get_json(url, token)
        embedded = page.get("_embedded") or {}
        empty = True
        for kind in ("log", "measurement"):
            for entity in embedded.get(kind) or []:
                if isinstance(entity, dict) and isinstance(entity.get("id"), str):
                    snapshot[kind][entity["id"]] = entity
                    empty = False
        nxt = _next_cursor(page)
        if nxt:
            cursor = nxt
        if empty or not nxt:
            break
    snapshot["continuation"] = cursor
    snapshot["syncedAt"] = time.time()
    return snapshot


# Strong's refresh tokens work once, so two syncs at the same time (the
# background job and the coach's tool) must not refresh in parallel.
_SYNC_LOCK = threading.Lock()


def sync(slug: str) -> dict:
    """Pull changes since the last sync (or everything), save the snapshot and
    rewrite the coach's lift log from it."""
    with _SYNC_LOCK:
        snapshot = _sync(slug)
    try:
        mirror_lifts(slug, snapshot)
    except Exception:
        log.exception("Copying Strong workouts into the lift log failed")
    return snapshot


def _sync(slug: str) -> dict:
    token, user_id = _access_token(slug)
    snapshot = _read_json(_snapshot_path(slug)) or _empty_snapshot()
    try:
        snapshot = _walk(snapshot, token, user_id, snapshot.get("continuation"))
    except StrongError:
        if not snapshot.get("continuation"):
            raise
        snapshot = _walk(_empty_snapshot(), token, user_id, None)  # stale cursor: start over
    _write_json(_snapshot_path(slug), snapshot)
    return snapshot


def ensure_fresh(slug: str, max_age: float = SYNC_MAX_AGE) -> tuple[dict, str | None]:
    """The snapshot, synced first if older than max_age. A failed sync returns the
    cached copy with a warning, unless the account is not connected."""
    cached = _read_json(_snapshot_path(slug))
    if cached and cached.get("syncedAt") and time.time() - cached["syncedAt"] < max_age:
        return cached, None
    try:
        return sync(slug), None
    except NotConnected:
        raise
    except StrongError as e:
        if cached:
            return cached, f"{e} Showing the copy from the last sync."
        raise


# ---------------------------------------------------------------------------
# Exercise names. Built-in exercises are not in the user's document, so their
# names come from Strong's global catalogue, fetched page by page and cached.


def _catalog(slug: str, want: set[str]) -> dict[str, str]:
    cached = _read_json(_catalog_path(slug)) or {"names": {}, "fetchedAt": 0}
    names: dict[str, str] = cached["names"]
    missing = want - names.keys()
    if not missing or (cached["fetchedAt"] and time.time() - cached["fetchedAt"] < CATALOG_MAX_AGE):
        return names
    try:
        for page_no in range(1, 100):
            page = _get_json(f"{BASE_URL}/api/measurements?page={page_no}", None)
            items = (page.get("_embedded") or {}).get("measurement") or []
            for m in items:
                if isinstance(m, dict) and m.get("id"):
                    names[m["id"]] = _name(m)
            if not items or len(names) >= int(page.get("total") or 0):
                break
    except StrongError:
        log.warning("Strong exercise catalogue fetch failed", exc_info=True)
    _write_json(_catalog_path(slug), {"names": names, "fetchedAt": time.time()})
    return names


def _name(entity: dict) -> str:
    n = entity.get("name")
    if isinstance(n, dict):
        return (n.get("custom") or n.get("en") or "").strip() or "Unknown"
    return str(n or "Unknown")


# ---------------------------------------------------------------------------
# Workouts, flattened for the coach.


def _num(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return int(f) if f.is_integer() else round(f, 2)


def _measurement_id(group: dict) -> str | None:
    href = (((group.get("_links") or {}).get("measurement")) or {}).get("href")
    return href.rstrip("/").rsplit("/", 1)[-1] if isinstance(href, str) else None


def _local(iso: str | None, tz_name: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        tz = ZoneInfo(tz_name) if tz_name else config.MEMORY_TIMEZONE
    except Exception:
        tz = config.MEMORY_TIMEZONE
    return dt.astimezone(tz)


def _sets(group: dict) -> list[dict]:
    out = []
    for cs in group.get("cellSets") or []:
        if not isinstance(cs, dict) or cs.get("isHidden") or cs.get("isCompleted") is False:
            continue
        cells = [c for c in cs.get("cells") or [] if isinstance(c, dict) and not c.get("isHidden")]
        if not cells or all(c.get("cellType") in _SKIP_CELLS for c in cells):
            continue
        s: dict[str, Any] = {}
        for c in cells:
            kind, value = c.get("cellType") or "", _num(c.get("value"))
            if kind in _SKIP_CELLS or value is None:
                continue
            if kind in _WEIGHT_CELLS:
                s["kg"] = -value if kind == "ASSISTED_BODYWEIGHT" else value
            else:
                s[kind.lower()] = value
        if s:
            out.append(s)
    return out


def workouts(snapshot: dict, slug: str) -> list[dict]:
    """Finished workouts, oldest first, each with its exercises and sets (kg)."""
    logs = [l for l in snapshot.get("log", {}).values()
            if not l.get("isHidden") and l.get("logType", "WORKOUT") == "WORKOUT"]
    groups_by_log = {l["id"]: [g for g in (l.get("_embedded") or {}).get("cellSetGroup") or []
                               if isinstance(g, dict) and not g.get("isHidden")] for l in logs}
    ids = {_measurement_id(g) for gs in groups_by_log.values() for g in gs} - {None}
    own = {mid: _name(m) for mid, m in snapshot.get("measurement", {}).items()}
    names = dict(_catalog(slug, ids - own.keys())) if ids - own.keys() else {}
    names.update(own)
    result = []
    for l in logs:
        start = _local(l.get("startDate"), l.get("timezoneId"))
        end = _local(l.get("endDate"), l.get("timezoneId"))
        if start is None:
            continue
        exercises = []
        for g in groups_by_log[l["id"]]:
            sets = _sets(g)
            if sets:
                exercises.append({"exercise": names.get(_measurement_id(g) or "", "Unknown"), "sets": sets})
        if not exercises:
            continue
        w: dict[str, Any] = {"date": start.date().isoformat(), "start": start.strftime("%H:%M"),
                             "name": _name(l), "exercises": exercises}
        if end and end > start:
            w["minutes"] = round((end - start).total_seconds() / 60)
        result.append(w)
    result.sort(key=lambda w: (w["date"], w["start"]))
    return result


# ---------------------------------------------------------------------------
# The coach's lift log, rewritten from Strong.

LIFT_SRC = "strong"
LIFT_BACKUP = "lifts-before-strong.jsonl"


def _lift_name(name: str) -> str:
    """Strong's name, lower-case, with "(Barbell)" dropped because the coach
    calls the barbell version by the plain name (bench press, squat)."""
    name = " ".join(name.lower().split())
    return name[: -len(" (barbell)")] if name.endswith(" (barbell)") else name


def lift_rows(found: list[dict]) -> list[dict]:
    """Workouts as lift-log rows: one per day, exercise and load, reps in order."""
    grouped: dict[tuple[str, str, float | None], list[int]] = {}
    for w in found:
        for ex in w["exercises"]:
            for s in ex["sets"]:
                reps = s.get("reps")
                if not reps or reps <= 0:
                    continue
                key = (w["date"], _lift_name(ex["exercise"]), s.get("kg"))
                grouped.setdefault(key, []).append(int(round(reps)))
    return [
        {"date": d, "exercise": e, "load": kg, "unit": "kg" if kg is not None else None, "reps": reps, "note": ""}
        for (d, e, kg), reps in grouped.items()
    ]


def mirror_lifts(slug: str, snapshot: dict) -> dict:
    """Replace the coach's lift log with Strong's sets. Rows told in chat are kept
    only for today, and only until Strong has a workout for today (one still in
    progress has not been uploaded yet).
    The log as it was before the first rewrite is kept once, in strong/."""
    rows = lift_rows(workouts(snapshot, slug))
    if not rows:
        return {"strong": 0, "kept_from_chat": 0, "dropped_from_chat": 0}
    newest = max(r["date"] for r in rows)
    old = ledger.read_log(slug, ledger.LIFTS)
    from_chat = [r for r in old if r.get("src") != LIFT_SRC]
    backup = strong_dir(slug) / LIFT_BACKUP
    source = ledger.log_path(slug, ledger.LIFTS)
    if from_chat and not backup.exists() and source.exists():
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, backup)
    today = ledger.today_iso()
    kept = [r for r in from_chat if r.get("date", "") >= today and r.get("date", "") > newest]
    stamped: list[dict] = list(kept)
    added = config.local_now().isoformat(timespec="seconds")
    for row in sorted(rows, key=lambda r: (r["date"], r["exercise"], r["load"] if r["load"] is not None else -1)):
        row.update(id=ledger._new_id(stamped), src=LIFT_SRC, added=added)
        stamped.append(row)
    ledger.write_log(slug, ledger.LIFTS, sorted(stamped, key=lambda r: r["date"]))
    result = {"strong": len(rows), "kept_from_chat": len(kept), "dropped_from_chat": len(from_chat) - len(kept)}
    if result["dropped_from_chat"]:
        log.info("Lift log rewritten from Strong: %s", result)
    return result


# ---------------------------------------------------------------------------
# The coach's tool.

MAX_SESSIONS = 30
_DATE = {"type": "string", "description": "YYYY-MM-DD"}

SCHEMA: dict = {
    "type": "function",
    "function": {
        "name": "strong_workouts",
        "description": (
            "The user's workouts as logged set by set in the Strong app, synced from Strong "
            "before answering (weights in kg). Without `exercise`: whole sessions in the range, "
            "newest first, with every exercise and set. With `exercise`: only matching "
            "exercises, per session, with volume and estimated one-rep max, plus the best set. "
            "Defaults to the last 14 days. An exercise that matches nothing returns the "
            "exercise names logged in Strong."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "start": _DATE,
                "end": {**_DATE, "description": "YYYY-MM-DD, inclusive. Defaults to today."},
                "exercise": {"type": "string", "description": "Words in the exercise name, e.g. 'bench press' or 'squat'."},
                "limit": {"type": "integer", "description": f"Most sessions to return (default and max {MAX_SESSIONS})."},
            },
            "required": [],
            "additionalProperties": False,
        },
    },
}


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _e1rm(kg: float, reps: float) -> float:
    return kg if reps <= 1 else kg * (1 + reps / 30)


def query(slug: str, args: dict, today: str) -> dict:
    """Run the tool on the synced snapshot (syncs first if stale)."""
    from datetime import date as date_cls, timedelta

    try:
        snapshot, warning = ensure_fresh(slug)
    except StrongError as e:
        return {"error": str(e)}
    try:
        end = date_cls.fromisoformat(args.get("end") or today)
        start = date_cls.fromisoformat(args.get("start")) if args.get("start") else end - timedelta(days=13)
    except ValueError:
        return {"error": "dates must be YYYY-MM-DD"}
    try:
        limit = max(1, min(int(args.get("limit") or MAX_SESSIONS), MAX_SESSIONS))
    except (TypeError, ValueError):
        limit = MAX_SESSIONS
    every = workouts(snapshot, slug)
    picked = [w for w in every if start.isoformat() <= w["date"] <= end.isoformat()]
    result: dict[str, Any] = {
        "synced": datetime.fromtimestamp(snapshot["syncedAt"], config.MEMORY_TIMEZONE).strftime("%Y-%m-%d %H:%M"),
        "start": start.isoformat(), "end": end.isoformat(),
    }
    if warning:
        result["warning"] = warning
    if every:
        result["last_workout"] = every[-1]["date"]
    words = _words(args.get("exercise") or "")
    if words:
        sessions, best = [], None
        for w in picked:
            hits = [e for e in w["exercises"] if all(x in _words(e["exercise"]) for x in words)]
            for e in hits:
                entry: dict[str, Any] = {"date": w["date"], "exercise": e["exercise"], "sets": e["sets"]}
                rated = [s for s in e["sets"] if s.get("kg") and s.get("reps")]
                if rated:
                    entry["volume_kg"] = round(sum(s["kg"] * s["reps"] for s in rated), 1)
                    top = max(rated, key=lambda s: _e1rm(s["kg"], s["reps"]))
                    entry["e1rm_kg"] = round(_e1rm(top["kg"], top["reps"]), 1)
                    if best is None or entry["e1rm_kg"] > best["e1rm_kg"]:
                        best = {"date": w["date"], "exercise": e["exercise"], "kg": top["kg"],
                                "reps": top["reps"], "e1rm_kg": entry["e1rm_kg"]}
                sessions.append(entry)
        if not sessions:
            known = sorted({e["exercise"] for w in every for e in w["exercises"]})
            close = [n for n in known if any(x in _words(n) for x in words)]
            result["error"] = f"no {args['exercise']!r} in this range"
            if close:
                result["similar_names"] = close[:40]
            else:
                result["all_exercise_names"] = known
            return result
        sessions.reverse()
        result["sessions"] = sessions[:limit]
        if len(sessions) > limit:
            result["cut"] = f"showing the newest {limit} of {len(sessions)}"
        result["best_e1rm"] = best
        return result
    picked.reverse()
    result["workouts_in_range"] = len(picked)
    result["workouts"] = picked[:limit]
    if len(picked) > limit:
        result["cut"] = f"showing the newest {limit} of {len(picked)}"
    return result


async def run_tool(slug: str, arguments: str | dict | None, today: str) -> str:
    """Tool entry point for the reply loop; network work runs off the event loop."""
    try:
        args = arguments if isinstance(arguments, dict) else json.loads(arguments or "{}")
        if not isinstance(args, dict):
            raise ValueError
    except ValueError:
        return json.dumps({"error": "arguments must be a JSON object"})
    result = await asyncio.to_thread(query, slug, args, today)
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str)
