"""Tests for the login feature.

The network is never touched: ``verify()`` takes an injectable ``http`` stub, and
every case below exercises the real parsing, verification and storage logic
against a fake muse.ai. That covers the branches that matter - an expired cookie,
a cookie with no VM, unreachable network - without an account or outbound access.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from museai_acp import auth

# --------------------------------------------------------------------------- #
# fakes
# --------------------------------------------------------------------------- #


class FakeResponse:
    def __init__(self, status_code: int, payload: object = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text or json.dumps(payload or {})

    def json(self) -> object:
        if self._payload is None:
            raise ValueError("no JSON")
        return self._payload


class FakeHttp:
    """Stands in for ``curl_cffi.requests`` at the two endpoints verify() uses."""

    def __init__(
        self,
        *,
        check: FakeResponse | None = None,
        session: FakeResponse | None = None,
        raise_on: str | None = None,
    ) -> None:
        self.check = check if check is not None else FakeResponse(200, {"access_token": "tok"})
        self.session = session if session is not None else FakeResponse(
            200, {"vm_id": "vm-1", "email": "someone@example.test", "sessions": 7}
        )
        self.raise_on = raise_on
        self.calls: list[tuple[str, str, dict]] = []

    def post(self, url: str, **kwargs):
        self.calls.append(("POST", url, kwargs))
        if self.raise_on == "post":
            raise ConnectionError("network is down")
        return self.check

    def get(self, url: str, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if self.raise_on == "get":
            raise ConnectionError("network is down")
        return self.session


GOOD = "hatch_sess=abc123; datr=xyz"


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #


def test_parse_plain_pairs() -> None:
    jar = auth.parse_cookies("hatch_sess=abc123; datr=xyz")
    assert jar.pairs == {"hatch_sess": "abc123", "datr": "xyz"}
    assert jar.has_session


def test_parse_strips_cookie_header_prefix() -> None:
    """DevTools and curl both hand you the header, prefix and all."""
    for raw in ("Cookie: hatch_sess=abc", "cookie: hatch_sess=abc"):
        assert auth.parse_cookies(raw).pairs == {"hatch_sess": "abc"}


def test_parse_strips_wrapping_quotes() -> None:
    assert auth.parse_cookies('"hatch_sess=abc"').pairs == {"hatch_sess": "abc"}
    assert auth.parse_cookies("'hatch_sess=abc'").pairs == {"hatch_sess": "abc"}


def test_parse_strips_a_byte_order_mark() -> None:
    """A BOM from a Windows pipe must not end up inside the cookie *name*.

    This was a real bug: ``hatch_sess`` arrived as ``\\ufeffhatch_sess``, so the
    required-cookie check failed on a perfectly good paste.
    """
    jar = auth.parse_cookies("\ufeffhatch_sess=abc")
    assert jar.pairs == {"hatch_sess": "abc"}
    assert jar.has_session


@pytest.mark.parametrize("ghost", ["\u200b", "\u200c", "\u200d"])
def test_parse_strips_zero_width_characters(ghost: str) -> None:
    assert auth.parse_cookies(f"{ghost}hatch_sess=abc").pairs == {"hatch_sess": "abc"}


def test_parse_netscape_jar() -> None:
    jar_text = "\n".join(
        [
            "# Netscape HTTP Cookie File",
            "muse.ai\tFALSE\t/\tTRUE\t0\thatch_sess\tabc123",
            ".muse.ai\tTRUE\t/\tTRUE\t0\tdatr\txyz",
        ]
    )
    assert auth.parse_cookies(jar_text).pairs == {"hatch_sess": "abc123", "datr": "xyz"}


def test_parse_netscape_httponly_prefix() -> None:
    """curl marks HttpOnly cookies - hatch_sess among them - with this prefix."""
    line = "#HttpOnly_.muse.ai\tTRUE\t/\tTRUE\t0\thatch_sess\tabc123"
    assert auth.parse_cookies(line).pairs == {"hatch_sess": "abc123"}


def test_parse_netscape_ignores_other_domains() -> None:
    jar_text = "# Netscape HTTP Cookie File\nother.test\tFALSE\t/\tFALSE\t0\thatch_sess\tno"
    with pytest.raises(auth.LoginError, match=r"no muse\.ai cookies"):
        auth.parse_cookies(jar_text)


def test_parse_json_wrapped_and_flat() -> None:
    assert auth.parse_cookies('{"cookies": {"hatch_sess": "abc"}}').pairs == {
        "hatch_sess": "abc"
    }
    assert auth.parse_cookies('{"hatch_sess": "abc"}').pairs == {"hatch_sess": "abc"}


def test_parse_json_rejects_non_cookie_json() -> None:
    """Non-string values mean this is some other JSON, not a cookie export."""
    with pytest.raises(auth.LoginError, match="no cookie values"):
        auth.parse_cookies('{"a": 1}')


def test_parse_json_keeps_only_string_values() -> None:
    jar = auth.parse_cookies('{"hatch_sess": "abc", "count": 5}')
    assert jar.pairs == {"hatch_sess": "abc"}


@pytest.mark.parametrize("raw", ["", "   ", "\n\n"])
def test_parse_rejects_empty(raw: str) -> None:
    with pytest.raises(auth.LoginError, match="nothing was pasted"):
        auth.parse_cookies(raw)


def test_parse_rejects_text_without_pairs() -> None:
    with pytest.raises(auth.LoginError, match="name=value"):
        auth.parse_cookies("just some words")


def test_netscape_roundtrip_is_lossless() -> None:
    jar = auth.parse_cookies(GOOD)
    assert auth.parse_cookies(jar.to_netscape()).pairs == jar.pairs


def test_netscape_output_has_the_header_muse_cli_expects() -> None:
    rendered = auth.parse_cookies(GOOD).to_netscape()
    assert rendered.startswith("# Netscape HTTP Cookie File")
    assert rendered.endswith("\n")


# --------------------------------------------------------------------------- #
# verification
# --------------------------------------------------------------------------- #


def test_verify_success_reports_identity() -> None:
    identity = auth.verify(auth.parse_cookies(GOOD), http=FakeHttp())
    assert identity.vm_id == "vm-1"
    assert identity.session_count == 7
    assert identity.identity == "someone@example.test"
    assert "vm-1" in identity.describe()


def test_verify_calls_the_two_endpoints_the_gateway_uses() -> None:
    http = FakeHttp()
    auth.verify(auth.parse_cookies(GOOD), http=http)
    urls = [url for _, url, _ in http.calls]
    assert "https://muse.ai/api/auth/check" in urls
    assert "https://muse.ai/api/session" in urls
    # It must stop there: opening the WebSocket would wake the VM for no reason.
    assert len(http.calls) == 2


def test_verify_sends_the_cookie_header() -> None:
    http = FakeHttp()
    auth.verify(auth.parse_cookies(GOOD), http=http)
    headers = http.calls[0][2]["headers"]
    assert "hatch_sess=abc123" in headers["Cookie"]


def test_verify_requires_the_session_cookie() -> None:
    with pytest.raises(auth.LoginError, match=r"hatch_sess.*missing"):
        auth.verify(auth.parse_cookies("datr=xyz"), http=FakeHttp())


@pytest.mark.parametrize("status", [401, 403])
def test_verify_rejects_expired_cookie(status: int) -> None:
    http = FakeHttp(check=FakeResponse(status, text="nope"))
    with pytest.raises(auth.LoginError, match=rf"rejected the cookie \(HTTP {status}\)"):
        auth.verify(auth.parse_cookies(GOOD), http=http)


def test_verify_reports_unexpected_status() -> None:
    http = FakeHttp(check=FakeResponse(500, text="boom"))
    with pytest.raises(auth.LoginError, match="HTTP 500"):
        auth.verify(auth.parse_cookies(GOOD), http=http)


def test_verify_rejects_missing_access_token() -> None:
    http = FakeHttp(check=FakeResponse(200, {}))
    with pytest.raises(auth.LoginError, match="no access_token"):
        auth.verify(auth.parse_cookies(GOOD), http=http)


def test_verify_rejects_non_json() -> None:
    http = FakeHttp(check=FakeResponse(200, None))
    with pytest.raises(auth.LoginError, match="not JSON"):
        auth.verify(auth.parse_cookies(GOOD), http=http)


def test_verify_reports_no_vm_as_retryable_not_bad_input() -> None:
    """"Live cookie, VM starting up" is a transient upstream state."""
    http = FakeHttp(session=FakeResponse(200, {"status": "unavailable"}))
    with pytest.raises(auth.LoginError, match="did not return a VM") as info:
        auth.verify(auth.parse_cookies(GOOD), http=http)
    assert "again" in info.value.hint


def test_verify_reports_session_http_failure() -> None:
    http = FakeHttp(session=FakeResponse(503, text="down"))
    with pytest.raises(auth.LoginError, match="api/session returned HTTP 503"):
        auth.verify(auth.parse_cookies(GOOD), http=http)


@pytest.mark.parametrize("where", ["post", "get"])
def test_verify_translates_network_errors(where: str) -> None:
    http = FakeHttp(raise_on=where)
    with pytest.raises(auth.LoginError, match="could not"):
        auth.verify(auth.parse_cookies(GOOD), http=http)


def test_verify_never_leaks_the_cookie_value_in_errors() -> None:
    """A failure message ends up in logs and screenshots; it must not carry the secret."""
    secret = "SUPERSECRETVALUE"
    http = FakeHttp(check=FakeResponse(401, text="nope"))
    with pytest.raises(auth.LoginError) as info:
        auth.verify(auth.parse_cookies(f"hatch_sess={secret}"), http=http)
    assert secret not in str(info.value)
    assert secret not in (info.value.hint or "")


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #


def test_save_writes_0600(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "cookies.txt"
    jar = auth.parse_cookies(GOOD)
    saved = auth.save(jar, target)

    assert saved == target
    assert target.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert auth.parse_cookies(target.read_text(encoding="utf-8")).pairs == jar.pairs


def test_save_keeps_one_backup_of_a_previous_login(tmp_path: Path) -> None:
    target = tmp_path / "cookies.txt"
    auth.save(auth.parse_cookies("hatch_sess=old"), target)
    auth.save(auth.parse_cookies("hatch_sess=new"), target)

    assert auth.parse_cookies(target.read_text(encoding="utf-8")).pairs == {"hatch_sess": "new"}
    backup = target.with_suffix(".txt.bak")
    assert backup.is_file()
    assert auth.parse_cookies(backup.read_text(encoding="utf-8")).pairs == {"hatch_sess": "old"}


def test_save_leaves_no_temp_file_behind(tmp_path: Path) -> None:
    auth.save(auth.parse_cookies(GOOD), tmp_path / "cookies.txt")
    assert [p.name for p in tmp_path.iterdir()] == ["cookies.txt"]


def test_clear_removes_file_and_backup(tmp_path: Path) -> None:
    target = tmp_path / "cookies.txt"
    auth.save(auth.parse_cookies("hatch_sess=old"), target)
    auth.save(auth.parse_cookies("hatch_sess=new"), target)
    assert target.is_file()

    assert auth.clear(target) is True
    assert not target.exists()
    assert not target.with_suffix(".txt.bak").exists()


def test_clear_on_nothing_is_not_an_error(tmp_path: Path) -> None:
    assert auth.clear(tmp_path / "absent.txt") is False


def test_read_existing_returns_none_when_absent(tmp_path: Path) -> None:
    assert auth.read_existing(tmp_path / "absent.txt") is None


def test_read_existing_returns_none_for_empty_or_junk(tmp_path: Path) -> None:
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    assert auth.read_existing(empty) is None

    junk = tmp_path / "junk.txt"
    junk.write_text("not a cookie file", encoding="utf-8")
    assert auth.read_existing(junk) is None


def test_read_existing_parses_a_saved_jar(tmp_path: Path) -> None:
    target = tmp_path / "cookies.txt"
    auth.save(auth.parse_cookies(GOOD), target)
    jar = auth.read_existing(target)
    assert jar is not None
    assert jar.pairs == {"hatch_sess": "abc123", "datr": "xyz"}
    assert jar.source == "existing file"


# --------------------------------------------------------------------------- #
# CLI surface
# --------------------------------------------------------------------------- #


def run_cli(env: dict[str, str], *args: str, stdin: str | None = None):
    import subprocess

    merged = {**os.environ, **env}
    return subprocess.run(
        [sys.executable, "-m", "museai_acp", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        input=stdin,
        env=merged,
        timeout=120,
        check=False,
    )


@pytest.fixture
def config_dir(tmp_path: Path) -> dict[str, str]:
    return {"MUSE_CLI_CONFIG_DIR": str(tmp_path / "muse-cli")}


def test_login_saves_a_verified_cookie(config_dir: dict[str, str], tmp_path: Path) -> None:
    """End-to-end through the CLI, with muse.ai stubbed at the module boundary."""
    script = (
        "import sys; from museai_acp import auth; "
        "auth_verify = auth.verify; "
        "auth.verify = lambda jar, **kw: auth.Identity(vm_id='vm-9', session_count=3); "
        "from museai_acp.cli import main; "
        "sys.exit(main(['login']))"
    )
    import subprocess

    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        input="hatch_sess=abc123\n",
        env={**os.environ, **config_dir},
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Logged in" in result.stderr

    saved = Path(config_dir["MUSE_CLI_CONFIG_DIR"]) / "cookies.txt"
    assert saved.is_file()
    assert auth.parse_cookies(saved.read_text(encoding="utf-8")).pairs == {"hatch_sess": "abc123"}


def test_login_refuses_to_clobber_without_force(
    config_dir: dict[str, str], tmp_path: Path
) -> None:
    target = Path(config_dir["MUSE_CLI_CONFIG_DIR"]) / "cookies.txt"
    auth.save(auth.parse_cookies("hatch_sess=keepme"), target)

    result = run_cli(config_dir, "login", stdin="hatch_sess=other\n")
    assert result.returncode == 0
    assert "already stored" in result.stderr
    assert "--force" in result.stderr
    # The existing login must be untouched.
    assert auth.parse_cookies(target.read_text(encoding="utf-8")).pairs == {
        "hatch_sess": "keepme"
    }


def test_login_rejects_junk_before_touching_the_network(
    config_dir: dict[str, str],
) -> None:
    result = run_cli(config_dir, "login", stdin="hello there\n")
    assert result.returncode == 1
    assert "name=value" in result.stderr
    assert not (Path(config_dir["MUSE_CLI_CONFIG_DIR"]) / "cookies.txt").exists()


def test_login_does_not_save_when_verification_fails(
    config_dir: dict[str, str],
) -> None:
    """A failed verification must never leave a cookie file behind."""
    script = (
        "import sys; from museai_acp import auth; "
        "auth.verify = lambda jar, **kw: (_ for _ in ()).throw("
        "auth.LoginError('simulated rejection', hint='do the thing')); "
        "from museai_acp.cli import main; "
        "sys.exit(main(['login']))"
    )
    import subprocess

    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        input="hatch_sess=abc\n",
        env={**os.environ, **config_dir},
        timeout=120,
        check=False,
    )
    assert result.returncode == 1
    assert "simulated rejection" in result.stderr
    assert "do the thing" in result.stderr
    assert not (Path(config_dir["MUSE_CLI_CONFIG_DIR"]) / "cookies.txt").exists()


def test_whoami_without_a_login_explains_how_to_get_one(
    config_dir: dict[str, str],
) -> None:
    result = run_cli(config_dir, "whoami")
    assert result.returncode == 1
    assert "No login stored" in result.stderr
    assert "museai-acp login" in result.stderr


def test_logout_is_clean_when_there_is_nothing_to_remove(
    config_dir: dict[str, str],
) -> None:
    result = run_cli(config_dir, "logout")
    assert result.returncode == 0
    assert "No login to remove" in result.stderr


def test_logout_removes_a_stored_login(config_dir: dict[str, str]) -> None:
    target = Path(config_dir["MUSE_CLI_CONFIG_DIR"]) / "cookies.txt"
    auth.save(auth.parse_cookies(GOOD), target)
    assert target.is_file()

    result = run_cli(config_dir, "logout")
    assert result.returncode == 0
    assert "Removed" in result.stderr
    assert not target.exists()


def test_help_lists_the_login_commands(config_dir: dict[str, str]) -> None:
    result = run_cli(config_dir, "--help")
    assert result.returncode == 0
    for command in ("login", "logout", "whoami"):
        assert command in result.stdout


# --------------------------------------------------------------------------- #
# encoding: CLI output must survive a non-UTF-8 console
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("io_encoding", ["cp1252", "cp936", "ascii"])
def test_login_output_is_ascii_so_a_legacy_console_cannot_break_it(
    config_dir: dict[str, str], io_encoding: str
) -> None:
    """Windows consoles on a legacy code page encode em dashes as bytes like 0x97.

    A harness reading the child's output as UTF-8 then raises during decode and
    gets `stderr = None`, which is exactly how four tests passed on Linux/macOS and
    failed on the Windows CI runners. The durable fix is for user-facing CLI output
    to be pure ASCII, so this pins that: run the real CLI under cp1252 and require
    every byte it writes to be decodable as ASCII.
    """
    import subprocess

    script = (
        "import sys; from museai_acp import auth; "
        "auth.verify = lambda jar, **kw: auth.Identity(vm_id='vm-9', session_count=3); "
        "from museai_acp.cli import main; "
        "sys.exit(main(['login']))"
    )
    env = {**os.environ, **config_dir, "PYTHONIOENCODING": io_encoding}
    result = subprocess.run(
        [sys.executable, "-c", script],
        # bytes in, bytes out: the point is to inspect raw bytes, not to let
        # Python decode them for us and hide the problem.
        input=b"hatch_sess=abc123\n",
        capture_output=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    for stream_name, raw in (("stdout", result.stdout), ("stderr", result.stderr)):
        offenders = sorted({b for b in raw if b > 127})
        assert not offenders, (
            f"{stream_name} wrote non-ASCII bytes {offenders} under {io_encoding}; "
            "a legacy console would encode these outside UTF-8 and break any "
            f"harness decoding it. Output was: {raw[:200]!r}"
        )
