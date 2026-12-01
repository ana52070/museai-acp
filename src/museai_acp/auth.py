"""Login: turn a paste-in session cookie into a verified muse.ai login.

Why this module exists
----------------------
``muse-cli auth export`` reads cookies *out of a browser profile*. On Windows and
Linux that path needs Chrome remote debugging plus the Node package
``agent-browser``, and on any platform it needs the user to already be logged in
to muse.ai in a local browser. For an ACP adapter spawned by Codeg or Zed that is
the wrong shape: the user is in a chat client, not a terminal with a debug port.

The gateway only actually needs the session cookie - ``hatch_sess`` - and
``muse_cli.gateway.load_cookies`` already accepts a plain ``a=b; c=d`` line, the
Netscape jar that a browser exports, and a ``{"cookies": {...}}`` JSON object.
So the whole login can be: paste the cookies, verify them against the two HTTP
endpoints the gateway itself uses, and write them 0600.

What is verified, not assumed
-----------------------------
``verify()`` makes the same two calls ``Gateway.__init__`` makes:

* ``POST https://muse.ai/api/auth/check`` -> an ``access_token``, or a 401/403
  meaning the cookie is dead;
* ``GET  https://muse.ai/api/session`` -> the ``vm_id`` of the personal VM.

If both succeed the cookie is provably usable, so a "log in" that reports success
is not a promise - it is a fact. Nothing here writes the file until verification
passes, so a failed attempt can never clobber a working login.

Credential hygiene
------------------
The cookie value is never echoed, logged, or written anywhere except the cookie
file. Errors report HTTP status codes and the *names* of the cookies that were
supplied, never their values. The file is created ``0600`` from the start.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# The one cookie the gateway cannot work without. Everything else is optional
# context that muse.ai's frontend sets alongside it.
REQUIRED_COOKIE = "hatch_sess"

NESTSCAPE_HEADER = "# Netscape HTTP Cookie File"
COOKIE_DOMAIN = "muse.ai"

# Where a browser keeps cookies, for the "find them yourself" hint. Only used to
# print advice; never read from, because reading them is exactly the thing that
# needs a debug port.
BROWSER_HINTS = (
    ("Chrome / Edge / Brave", "F12 -> Application -> Cookies -> https://muse.ai"),
    ("Firefox", "F12 -> Storage -> Cookies -> https://muse.ai"),
    ("Safari", "Develop -> Show Web Inspector -> Storage -> Cookies"),
)


class LoginError(Exception):
    """A login attempt failed in a way worth showing the user verbatim."""

    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


@dataclass(slots=True)
class CookieJar:
    """The cookies we intend to save, parsed but not yet verified."""

    pairs: dict[str, str] = field(default_factory=dict)
    source: str = "pasted"

    @property
    def names(self) -> list[str]:
        return list(self.pairs)

    @property
    def has_session(self) -> bool:
        value = self.pairs.get(REQUIRED_COOKIE)
        return bool(value and value.strip())

    def cookie_header(self) -> str:
        """Render as a single ``Cookie:`` header value."""
        return "; ".join(f"{name}={value}" for name, value in self.pairs.items())

    def to_netscape(self) -> str:
        """Render as a Netscape cookie jar, muse-cli's native format.

        Session cookies get expiry ``0``, which is what a browser uses to mean
        "until the browser closes". ``load_cookies`` on the other side accepts it,
        and the gateway does not require an expiry to use the cookie.
        """
        lines = [NESTSCAPE_HEADER]
        for name, value in self.pairs.items():
            lines.append(
                "\t".join(
                    [
                        COOKIE_DOMAIN,
                        "FALSE",
                        "/",
                        "TRUE",
                        "0",
                        name,
                        value,
                    ]
                )
            )
        return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #


def parse_cookies(raw: str) -> CookieJar:
    """Parse whatever the user pasted into a :class:`CookieJar`.

    Four shapes are accepted:

    * a bare cookie **value** with no name, e.g. just the `hatch_sess` string.
      This is what the docs tell people to copy ("copy the value"), and what you
      get from double-clicking the Value cell in DevTools, so it must work;
    * ``hatch_sess=abc; datr=def`` - a ``Cookie:`` header value (what the Network
      panel and curl hand you);
    * a Netscape jar (what a "export cookies" browser extension writes);
    * ``{"cookies": {"hatch_sess": "abc"}}`` or a flat JSON object.

    A ``Cookie:`` prefix and surrounding quotes are stripped, because copying
    from DevTools or curl frequently includes them.
    """
    text = _clean_pasted(raw)
    if not text:
        raise LoginError("nothing was pasted", hint=_paste_hint())

    if text.startswith("{"):
        return _parse_json(text)
    if _looks_like_netscape(text):
        return _parse_netscape(text)
    if _is_bare_value(text):
        # No '=' anywhere: treat the whole thing as the session cookie itself.
        return CookieJar(pairs={REQUIRED_COOKIE: text}, source="bare value")
    return _parse_pairs(text)


def _is_bare_value(text: str) -> bool:
    """True when the paste is a single opaque token rather than name=value pairs.

    A `hatch_sess` value looks like
    ``<uuid>.v1%3A<base64-ish>%3A<more>.<signature>`` -- no '=', no ';'. Someone
    who copies it from the Value column gets exactly that, and rejecting it with
    "could not find any name=value pairs" is unhelpful when we know perfectly well
    which cookie it must be.
    """
    if "=" in text or ";" in text:
        return False
    if any(ch.isspace() for ch in text):
        # Whitespace-separated words are prose or a mis-paste, not a token.
        return False
    return len(text) >= 16


# Invisible characters that survive copy-paste and would otherwise end up inside
# a cookie *name*, making a perfectly good cookie look absent. A UTF-8 BOM is the
# usual culprit: piping through PowerShell prepends one, and so does saving a
# note in some editors before copying from it.
_INVISIBLE = {
    "\ufeff": "",  # BOM / zero-width no-break space
    "\u200b": "",  # zero-width space
    "\u200c": "",  # zero-width non-joiner
    "\u200d": "",  # zero-width joiner
    "\u00a0": " ",  # non-breaking space, legitimately used as a separator
    "\r\n": "\n",
    "\r": "\n",
}


def _clean_pasted(raw: str) -> str:
    """Normalise the invisible damage that copy-paste does to a cookie string."""
    text = raw or ""
    for bad, good in _INVISIBLE.items():
        text = text.replace(bad, good)
    return text.strip()


def _parse_pairs(text: str) -> CookieJar:
    body = text
    # "Cookie: a=b; c=d" and curl's "cookie: ..." both show up in the wild.
    for prefix in ("Cookie:", "cookie:"):
        if body.startswith(prefix):
            body = body[len(prefix) :].strip()
            break
    # A trailing ";" or wrapping quotes come along with copy-paste.
    body = body.strip().strip('"').strip("'").strip()

    pairs: dict[str, str] = {}
    for chunk in body.replace("\n", ";").split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        name, _, value = chunk.partition("=")
        name = name.strip()
        value = value.strip().strip('"')
        if name:
            pairs[name] = value

    if not pairs:
        raise LoginError(
            "could not find any name=value pairs in that",
            hint=_paste_hint(),
        )
    return CookieJar(pairs=pairs, source="pasted pairs")


def _looks_like_netscape(text: str) -> bool:
    if NESTSCAPE_HEADER.lower() in text.lower():
        return True
    for line in text.splitlines():
        stripped = line.removeprefix("#HttpOnly_").strip()
        if not stripped or stripped.startswith("#"):
            continue
        if len(stripped.split("\t")) >= 7:
            return True
    return False


def _parse_netscape(text: str) -> CookieJar:
    pairs: dict[str, str] = {}
    for line in text.splitlines():
        # curl marks HttpOnly cookies, hatch_sess among them, with this prefix.
        line = line.removeprefix("#HttpOnly_")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) < 7:
            continue
        domain = cols[0].lstrip(".").lower()
        if domain != COOKIE_DOMAIN:
            continue
        name, value = cols[5].strip(), cols[6].strip()
        if name:
            pairs[name] = value

    if not pairs:
        raise LoginError(
            "that looked like a Netscape cookie jar but held no muse.ai cookies",
            hint="Make sure you exported while on https://muse.ai.",
        )
    return CookieJar(pairs=pairs, source="Netscape jar")


def _parse_json(text: str) -> CookieJar:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LoginError(f"that JSON does not parse: {exc.msg}") from exc

    if not isinstance(data, dict):
        raise LoginError("expected a JSON object of cookies")

    # Accept both {"cookies": {...}} and a flat {"hatch_sess": "..."} object.
    raw = data["cookies"] if isinstance(data.get("cookies"), dict) else data

    # Cookie values are always strings. Anything else - numbers, lists, nested
    # objects - means this is some other JSON, not a cookie export, and keeping it
    # would put junk in the cookie file. muse-cli's own parser only reads strings
    # back anyway.
    pairs = {
        str(name): value
        for name, value in raw.items()
        if isinstance(value, str) and value.strip()
    }
    if not pairs:
        raise LoginError(
            "that JSON had no cookie values in it",
            hint='Expected something like {"cookies": {"hatch_sess": "..."}}.',
        )
    return CookieJar(pairs=pairs, source="JSON")


def _paste_hint() -> str:
    lines = ["Open https://muse.ai in your browser, log in, then copy the cookies:"]
    for name, where in BROWSER_HINTS:
        lines.append(f"  {name}: {where}")
    lines.append(f"Copy the `{REQUIRED_COOKIE}` row's value, or the whole cookie string.")
    return "\n".join(lines)


def paste_instructions() -> str:
    """The full how-to shown before the prompt."""
    return (
        "How to get your cookie:\n"
        "  1. Open https://muse.ai in a browser and log in.\n"
        "  2. Open DevTools (F12) -> Application -> Cookies -> https://muse.ai\n"
        f"  3. Find `{REQUIRED_COOKIE}` and copy its value - or select the whole\n"
        "     cookie list and copy it as one `a=b; c=d` string.\n"
        "\n"
        "Paste it below. Nothing is echoed, and nothing is saved until muse.ai\n"
        "confirms the cookie works.\n"
    )


# --------------------------------------------------------------------------- #
# verification
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class Identity:
    """What muse.ai says about the account behind these cookies."""

    vm_id: str | None = None
    session_count: int | None = None
    identity: str | None = None

    def describe(self) -> str:
        bits = []
        if self.identity:
            bits.append(self.identity)
        if self.vm_id:
            bits.append(f"vm {self.vm_id}")
        if self.session_count is not None:
            bits.append(f"{self.session_count} chats")
        return ", ".join(bits) or "verified"


def verify(
    jar: CookieJar,
    *,
    timeout: float = 20.0,
    http: Any | None = None,
) -> Identity:
    """Prove the cookies work by calling the gateway's own endpoints.

    Mirrors ``muse_cli.gateway``: ``auth/check`` mints an access token, then
    ``api/session`` resolves the personal VM. Doing the first two calls and
    stopping is deliberate - opening the Noise WebSocket would wake the VM and is
    unnecessary to know whether a cookie is valid.

    ``http`` lets a test inject a stub with ``post``/``get``; production passes
    nothing and gets ``curl_cffi.requests``, which muse-cli already depends on.

    Raises :class:`LoginError` with a readable reason on any failure.
    """
    if not jar.has_session:
        raise LoginError(
            f"the `{REQUIRED_COOKIE}` cookie is missing",
            hint=(
                f"`{REQUIRED_COOKIE}` is the only one the gateway needs, and the "
                "cookie string you pasted does not contain it.\n" + _paste_hint()
            ),
        )

    try:
        from muse_cli.gateway import _hatch_headers
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise LoginError(f"muse-cli is not importable: {exc}") from exc

    if http is None:
        try:
            from curl_cffi import requests as curl_requests
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise LoginError(
                "the HTTP client muse-cli depends on is missing "
                f"({exc}). Reinstall with `uv sync`."
            ) from exc
        # Route the verification through the same proxy the chat path will use, so
        # a login that succeeds here cannot then fail to connect.
        from . import proxy

        proxy.install()
        http = curl_requests

    header = jar.cookie_header()
    headers = _hatch_headers(header)

    try:
        check = http.post(
            "https://muse.ai/api/auth/check",
            headers=headers,
            data=b"",
            impersonate="chrome",
            timeout=timeout,
        )
    except Exception as exc:
        raise LoginError(
            f"could not reach muse.ai: {type(exc).__name__}: {exc}",
            hint="Check your network, proxy or VPN and try again.",
        ) from exc

    if check.status_code in (401, 403):
        raise LoginError(
            f"muse.ai rejected the cookie (HTTP {check.status_code})",
            hint=(
                "The session expired or was copied incompletely. Log in to "
                "https://muse.ai again and copy a fresh value."
            ),
        )
    if check.status_code != 200:
        raise LoginError(
            f"auth/check returned HTTP {check.status_code}: {check.text[:160]}"
        )

    try:
        access_token = check.json().get("access_token")
    except ValueError as exc:
        raise LoginError("auth/check returned something that is not JSON") from exc
    if not access_token:
        raise LoginError("auth/check succeeded but handed back no access_token")

    try:
        session = http.get(
            "https://muse.ai/api/session",
            headers=_hatch_headers(header),
            impersonate="chrome",
            timeout=timeout,
        )
    except Exception as exc:
        raise LoginError(
            f"could not read the session: {type(exc).__name__}: {exc}"
        ) from exc

    if session.status_code in (401, 403):
        raise LoginError(
            f"api/session rejected the cookie (HTTP {session.status_code})",
            hint="The cookie is valid for auth but not for this account's VM.",
        )
    if session.status_code != 200:
        raise LoginError(f"api/session returned HTTP {session.status_code}")

    try:
        info = session.json()
    except ValueError as exc:
        raise LoginError("api/session returned something that is not JSON") from exc

    vm_id = info.get("vm_id")
    if not vm_id:
        # A live cookie with no VM is a transient upstream state, not bad input.
        raise LoginError(
            "the cookie is valid, but muse.ai did not return a VM for this account",
            hint=(
                "Your personal VM may be starting up. The login was not saved; "
                "wait a moment and run `museai-acp login` again."
            ),
        )

    return Identity(
        vm_id=str(vm_id),
        session_count=_as_int(info.get("sessions")),
        identity=_short_identity(info),
    )


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _short_identity(info: dict[str, Any]) -> str | None:
    """Best-effort human label, never a credential."""
    for key in ("email", "username", "name", "display_name", "user_id", "owner"):
        value = info.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:80]
    user = info.get("user")
    if isinstance(user, dict):
        for key in ("email", "username", "name"):
            value = user.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:80]
    return None


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #


def cookie_path() -> Path:
    """Where the login is written, honouring the config's own resolution."""
    from .config import load_config

    return load_config().cookies_file


def save(jar: CookieJar, path: Path) -> Path:
    """Write the jar 0600, atomically, keeping one ``.bak`` of the old file.

    Written to a temp file in the same directory and then moved into place, so an
    interrupted write cannot leave a half-written cookie file behind. The mode is
    set before any bytes are written, so the secrets are never briefly readable.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = jar.to_netscape()

    fd, tmp_name = tempfile.mkstemp(prefix=".cookies-", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
        if path.exists():
            backup = path.with_suffix(path.suffix + ".bak")
            try:
                shutil.copy2(path, backup)
                os.chmod(backup, 0o600)
            except OSError:
                pass  # a missing backup must not sink a good login
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise LoginError(f"could not write {path}: {exc}") from exc

    return path


def clear(path: Path) -> bool:
    """Remove the cookie file (and its backup). Returns whether one existed."""
    existed = path.exists()
    for target in (path, path.with_suffix(path.suffix + ".bak")):
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            raise LoginError(f"could not delete {target}: {exc}") from exc
    return existed


def read_existing(path: Path) -> CookieJar | None:
    """Load what is already on disk, if anything, without verifying it."""
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if not text.strip():
        return None
    try:
        jar = parse_cookies(text)
    except LoginError:
        return None
    jar.source = "existing file"
    return jar


# --------------------------------------------------------------------------- #
# non-interactive input
# --------------------------------------------------------------------------- #


def read_piped_stdin() -> str | None:
    """Return stdin's contents when it is a pipe, else None.

    Lets ``pbpaste | museai-acp login`` and ``museai-acp login < cookie.txt``
    work in a script, while a plain interactive run still gets the prompt.
    """
    if sys.stdin is None or sys.stdin.isatty():
        return None
    try:
        return sys.stdin.read()
    except (OSError, UnicodeDecodeError):
        return None


def prompt_for_cookies() -> str | None:
    """Ask for the cookie with echo off. Returns None if the user cancels.

    Echo is suppressed because a session cookie is a bearer credential: leaving it
    on the terminal and in scrollback is exactly how it ends up in a screenshot.
    """
    import getpass

    try:
        return getpass.getpass("Paste your muse.ai cookie: ")
    except (EOFError, KeyboardInterrupt):
        return None
