"""Command-line entry point.

Subcommands:
    (none)              start the ACP stdio server (what an ACP client runs)
    --mock              same, but against the offline mock upstream
    --selftest          run offline self-checks and print a structured report
    login               wrap `muse-cli auth export` and verify the session
    print-codeg-config  print a ready-to-paste Codeg custom agent JSON

stdout discipline: only JSON-RPC frames may go to stdout when serving ACP. All
human-facing output goes to stderr, and structured report commands print to
stdout only because they are not serving a protocol.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import shutil
import sys
from pathlib import Path

from . import __version__
from .config import Config, load_config

PROG = "museai-acp"


# --------------------------------------------------------------------------- #
# logging
# --------------------------------------------------------------------------- #


def _harden_console_encoding() -> None:
    """Make stdout/stderr unable to raise on a non-UTF-8 console.

    Windows consoles default to a legacy code page (cp1252, cp936, ...) that cannot
    encode the arrows and dashes these messages use. `print` then raises
    `UnicodeEncodeError` - which on CI surfaced as the *parent* process failing to
    decode the child's output, because a half-written line was left behind. Falling
    back to `backslashreplace` keeps the message readable and, more importantly,
    keeps a cosmetic character from ever failing a command.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        with contextlib.suppress(ValueError, OSError):
            reconfigure(errors="backslashreplace")


def configure_logging(level: str = "INFO") -> None:
    """Send every log line to stderr, never stdout."""
    numeric = getattr(logging, level.upper(), logging.INFO)
    handler = logging.StreamHandler(stream=sys.stderr)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S")
    )
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(numeric)


# --------------------------------------------------------------------------- #
# ACP serving
# --------------------------------------------------------------------------- #


async def _serve(config: Config) -> int:
    """Run the ACP stdio server until the client disconnects."""
    import acp

    from .acp_server import MuseAIAgent
    from .thread_pool import WarmThreadPool
    from .transport import build_transport

    upstream = build_transport(config)
    await upstream.start()

    pool: WarmThreadPool | None = None
    if config.warm_pool_size > 0:
        pool = WarmThreadPool(upstream, config)
        await pool.start()

    agent = MuseAIAgent(config, upstream, pool)
    log = logging.getLogger("museai_acp")
    log.info(
        "%s %s starting (upstream=%s, warm pool=%d, mode=%s, approval=%s)",
        PROG, __version__, upstream.name, config.warm_pool_size,
        config.default_mode, config.default_approval_mode,
    )

    exit_code = 0
    try:
        await acp.run_agent(agent)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    except Exception as exc:
        log.exception("ACP server failed: %s", exc)
        exit_code = 1
    finally:
        await agent.aclose()
        await upstream.aclose()
        log.info("%s stopped", PROG)
    return exit_code


def cmd_serve(config: Config) -> int:
    try:
        return asyncio.run(_serve(config))
    except KeyboardInterrupt:
        return 130


# --------------------------------------------------------------------------- #
# login
# --------------------------------------------------------------------------- #


def cmd_login(config: Config, *, force: bool = False) -> int:
    """Prompt for a muse.ai session cookie, verify it, and store it 0600.

    Deliberately does not shell out to `muse-cli auth export`: that command reads
    cookies out of a local browser, which on Windows needs Chrome remote
    debugging and the Node `agent-browser` package. Pasting the cookie works
    everywhere, needs no browser automation, and is verified against the same
    two endpoints the gateway uses - so success here means the login really works.
    """
    from . import auth

    path = config.cookies_file

    print(f"{PROG} login - connect your muse.ai account", file=sys.stderr)
    print(f"Credentials will be written to: {path}\n", file=sys.stderr)

    existing = auth.read_existing(path)
    if existing is not None and not force:
        print(
            f"A login is already stored ({len(existing.pairs)} cookies: "
            f"{', '.join(existing.names)}).",
            file=sys.stderr,
        )
        print(
            "Re-run with --force to replace it, or `museai-acp whoami` to check it.",
            file=sys.stderr,
        )
        return 0

    raw = auth.read_piped_stdin()
    if raw is None:
        print(auth.paste_instructions(), file=sys.stderr)
        raw = auth.prompt_for_cookies()
        if raw is None:
            print("\nlogin cancelled.", file=sys.stderr)
            return 130
        print(file=sys.stderr)

    try:
        jar = auth.parse_cookies(raw)
    except auth.LoginError as exc:
        _print_login_error(exc)
        return 1

    print(f"Parsed {len(jar.pairs)} cookie(s): {', '.join(jar.names)}", file=sys.stderr)
    print("Verifying with muse.ai...", file=sys.stderr)

    try:
        identity = auth.verify(jar)
    except auth.LoginError as exc:
        _print_login_error(exc)
        return 1

    try:
        saved = auth.save(jar, path)
    except auth.LoginError as exc:
        _print_login_error(exc)
        return 1

    print(f"\nOK. Logged in - {identity.describe()}", file=sys.stderr)
    print(f"  Saved {len(jar.pairs)} cookies to {saved} (mode 0600)", file=sys.stderr)
    print(f"  Check any time:  {PROG} whoami", file=sys.stderr)
    print("  Then in your client, start a session as usual.", file=sys.stderr)
    return 0


def cmd_whoami(config: Config) -> int:
    """Report the stored login by actually calling muse.ai, not just stat-ing a file."""
    from . import auth

    path = config.cookies_file
    jar = auth.read_existing(path)
    if jar is None:
        print(f"No login stored at {path}.", file=sys.stderr)
        print(f"Run `{PROG} login` to connect an account.", file=sys.stderr)
        return 1

    print(f"Stored login: {path} ({len(jar.pairs)} cookies: {', '.join(jar.names)})",
          file=sys.stderr)
    print("Verifying with muse.ai...", file=sys.stderr)
    try:
        identity = auth.verify(jar)
    except auth.LoginError as exc:
        _print_login_error(exc)
        print(f"\nThe stored cookie did not verify. Run `{PROG} login --force`.",
              file=sys.stderr)
        return 1

    print(f"\nOK {identity.describe()}", file=sys.stderr)
    return 0


def cmd_logout(config: Config) -> int:
    """Delete the stored cookie file and its backup."""
    from . import auth

    path = config.cookies_file
    try:
        existed = auth.clear(path)
    except auth.LoginError as exc:
        _print_login_error(exc)
        return 1

    if existed:
        print(f"OK Removed the stored login at {path}", file=sys.stderr)
    else:
        print(f"No login to remove at {path}.", file=sys.stderr)
    return 0


def _print_login_error(exc: Exception) -> None:
    print(f"\nerror: {exc}", file=sys.stderr)
    hint = getattr(exc, "hint", "")
    if hint:
        for line in hint.splitlines():
            print(f"  {line}", file=sys.stderr)


# --------------------------------------------------------------------------- #
# print-codeg-config
# --------------------------------------------------------------------------- #


def resolve_executable() -> str:
    """Absolute path to the museai-acp launcher, for the client's config."""
    # Prefer the console script that is actually installed next to this
    # interpreter; fall back to a module invocation so the config always works.
    candidate = shutil.which(PROG)
    if candidate:
        return str(Path(candidate).resolve())
    return f"{sys.executable} -m {PROG.replace('-', '_')}"


def codeg_config(*, mock: bool = False, cwd: str | None = None,
                 npx: bool = False) -> dict:
    """A Codeg custom-agent spec for this adapter.

    Codeg's custom-agent form takes a ``distribution`` with one of three shapes:
    ``uvx``, ``npx`` or ``binary``. ``binary`` requires an ``archive`` URL -
    a bare local ``command`` is rejected by the API with HTTP 422 (``missing
    field `archive` ``), which is exactly what an early version of this
    function emitted.

    ``npx`` is the shape to use now that the package is on npm: it needs only
    ``package`` plus optional ``args``/``env``, and Codeg resolves the version
    itself. ``package`` carries an explicit version so a future breaking release
    cannot change what an existing config runs. The ``npx`` form is verified
    against Codeg's own ACP registry schema
    (``cdn.agentclientprotocol.com/registry/v1/latest/registry.json``), where
    every npm-distributed agent looks like ``{"package": "name@version",
    "args": [...]}``.

    ``uvx`` points at this checkout instead, with ``cmd`` naming the executable
    uvx should run from the resolved environment. That path is this
    installation's, not a registry name: the Python package is not on PyPI, so
    ``uvx`` with a bare name would fail with "was not found in the package
    registry". Asking for --npx avoids that entirely.
    """
    args = ["--mock"] if mock else []

    spec = {
        "id": PROG,
        "name": f"{PROG} (muse.ai)" if not mock else f"{PROG} (mock)",
        "description": (
            "ACP adapter for Meta muse.ai personal agents. Local coding tools in "
            "your workspace, or pass-through to the native cloud agent."
            if not mock
            else "Offline mock upstream for UI testing; needs no muse.ai account."
        ),
        "version": __version__,
    }

    if npx:
        spec["distribution"] = {
            "npx": {
                "package": f"{PROG}@{__version__}",
                "args": args,
                "env": {},
            }
        }
    else:
        project_root = _project_root()
        package = str(project_root) if project_root is not None else PROG
        spec["distribution"] = {
            "uvx": {
                "package": package,
                "cmd": PROG,
                "args": args,
                "env": {},
            }
        }

    if cwd:
        spec["defaultCwd"] = cwd
    return spec


def _project_root() -> Path | None:
    """The checkout this launcher belongs to, if it is running from one.

    Installed from a wheel there is no project root, and the spec falls back to
    the bare package name; from a checkout we emit the absolute path, because
    that is the only form Codeg's preflight can resolve for an unpublished
    package.
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file() and (parent / "src").is_dir():
            return parent
    return None


def cmd_print_codeg_config(args: argparse.Namespace) -> int:
    spec = codeg_config(mock=args.mock, npx=args.npx)
    print(json.dumps(spec, indent=2))
    if args.npx:
        hint = (
            "The `npx` distribution installs from npm, so it needs no Python and\n"
            f"no checkout. It runs `npx {spec['distribution']['npx']['package']}`.\n"
        )
    else:
        hint = (
            "The `uvx` distribution points at this checkout, with `cmd` naming the\n"
            "executable uvx should run from it. Add --npx for the npm version.\n"
        )
    print(
        "\nPaste this into Codeg: Settings -> Agents -> Add custom agent -> JSON.\n"
        + hint
        + f"Executable resolved to: {resolve_executable()}\n"
        "Tip: `museai-acp print-codeg-config --mock` gives a no-account version "
        "for UI testing.",
        file=sys.stderr,
    )
    return 0


# --------------------------------------------------------------------------- #
# selftest
# --------------------------------------------------------------------------- #


def cmd_selftest(config: Config) -> int:
    """Offline self-check. Prints a structured report; exits 0 when healthy."""
    from .selftest import run_selftest

    report = run_selftest(config)
    print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    return 0 if report.ok else 1


# --------------------------------------------------------------------------- #
# argument parsing
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=(
            "ACP (Agent Client Protocol) adapter for Meta muse.ai personal agents. "
            "With no arguments it serves ACP over stdio, which is what Codeg or Zed runs."
        ),
        epilog=(
            "Examples:\n"
            "  museai-acp                 serve ACP over stdio (real muse.ai)\n"
            "  museai-acp --mock          serve ACP over stdio (offline mock)\n"
            "  museai-acp login           paste a muse.ai cookie and verify it\n"
            "  museai-acp whoami          check the stored login against muse.ai\n"
            "  museai-acp logout          delete the stored login\n"
            "  museai-acp --selftest      run offline self-checks\n"
            "  museai-acp print-codeg-config   print a Codeg custom agent JSON\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("command", nargs="?",
                        choices=["serve", "login", "logout", "whoami",
                                 "print-codeg-config", "selftest"],
                        help="optional subcommand (default: serve)")
    parser.add_argument("--mock", action="store_true",
                        help="use the offline mock upstream (no muse.ai account needed)")
    parser.add_argument("--selftest", action="store_true",
                        help="run offline self-checks and print a JSON report")
    parser.add_argument("--force", action="store_true",
                        help="login: replace an already stored login")
    parser.add_argument("--npx", action="store_true",
                        help="print-codeg-config: emit the npm (npx) distribution "
                             "instead of the local uvx one")
    parser.add_argument("--log-level", default=None,
                        help="DEBUG, INFO, WARNING, ERROR (default: INFO)")
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    _harden_console_encoding()
    parser = build_parser()
    args = parser.parse_args(argv)

    config = load_config()
    if args.mock:
        config.mock = True
    if args.log_level:
        config.log_level = args.log_level.upper()
    configure_logging(config.log_level)

    if args.selftest or args.command == "selftest":
        return cmd_selftest(config)
    if args.command == "login":
        return cmd_login(config, force=args.force)
    if args.command == "whoami":
        return cmd_whoami(config)
    if args.command == "logout":
        return cmd_logout(config)
    if args.command == "print-codeg-config":
        return cmd_print_codeg_config(args)
    return cmd_serve(config)


if __name__ == "__main__":
    raise SystemExit(main())
