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
import json
import logging
import shutil
import subprocess
import sys
from pathlib import Path

from . import __version__
from .config import Config, load_config

PROG = "museai-acp"


# --------------------------------------------------------------------------- #
# logging
# --------------------------------------------------------------------------- #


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


def cmd_login(config: Config) -> int:
    """Delegate to `muse-cli auth export`, then verify with `muse-cli status`."""
    print(f"{PROG} login: reusing muse-cli's login state", file=sys.stderr)

    muse_cli = shutil.which("muse-cli")
    if muse_cli is None:
        print(
            "error: `muse-cli` is not on PATH.\n"
            "Install it first:  uv tool install muse-cli\n"
            "                  (or)  pip install muse-cli",
            file=sys.stderr,
        )
        return 1

    print("\n--- muse-cli auth export ---", file=sys.stderr)
    export_ok = _run_interactive([muse_cli, "auth", "export"])
    if export_ok != 0:
        print(
            f"\nerror: `muse-cli auth export` exited with {export_ok}.",
            file=sys.stderr,
        )
        return export_ok

    print("\n--- muse-cli status ---", file=sys.stderr)
    status_ok = _run_interactive([muse_cli, "status"])
    if status_ok != 0:
        print(
            f"\nwarning: `muse-cli status` exited with {status_ok}. "
            "The cookie may not be usable yet.",
            file=sys.stderr,
        )
        return status_ok

    print(
        f"\nLogin state looks good. Credentials: {config.cookies_file}\n"
        f"Verify the adapter itself with:  {PROG} --selftest",
        file=sys.stderr,
    )
    return 0


def _run_interactive(argv: list[str]) -> int:
    """Run a child command attached to the terminal, passing its exit code."""
    try:
        return subprocess.call(argv)
    except OSError as exc:
        print(f"error: could not run {argv[0]}: {exc}", file=sys.stderr)
        return 1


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


def codeg_config(*, mock: bool = False, cwd: str | None = None) -> dict:
    """A Codeg custom-agent spec for this adapter.

    Codeg's custom-agent form takes a ``distribution`` with one of three shapes:
    ``uvx``, ``npx`` or ``binary``. ``binary`` requires an ``archive`` URL —
    a bare local ``command`` is rejected by the API with HTTP 422 (``missing
    field `archive` ``), which is exactly what an early version of this
    function emitted. ``uvx`` with a local path preflights clean and is what
    the recorded E2E run used, so that is what we generate.

    The path is this installation's, not a registry name: the package is not on
    PyPI, so ``uvx`` would otherwise fail with "was not found in the package
    registry". ``cmd`` names the executable uvx should run from the resolved
    environment, and ``args`` carries ``--mock`` when asked.
    """
    project_root = _project_root()
    package = str(project_root) if project_root is not None else PROG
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
        "distribution": {
            "uvx": {
                "package": package,
                "cmd": PROG,
                "args": args,
                "env": {},
            }
        },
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
    spec = codeg_config(mock=args.mock)
    print(json.dumps(spec, indent=2))
    print(
        "\nPaste this into Codeg: Settings -> Agents -> Add custom agent -> JSON.\n"
        "The `uvx` distribution points at this checkout, with `cmd` naming the\n"
        "executable uvx should run from it.\n"
        f"Executable resolved to: {resolve_executable()}\n"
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
            "  museai-acp --selftest      run offline self-checks\n"
            "  museai-acp login           reuse muse-cli's login state\n"
            "  museai-acp print-codeg-config   print a Codeg custom agent JSON\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("command", nargs="?",
                        choices=["serve", "login", "print-codeg-config", "selftest"],
                        help="optional subcommand (default: serve)")
    parser.add_argument("--mock", action="store_true",
                        help="use the offline mock upstream (no muse.ai account needed)")
    parser.add_argument("--selftest", action="store_true",
                        help="run offline self-checks and print a JSON report")
    parser.add_argument("--log-level", default=None,
                        help="DEBUG, INFO, WARNING, ERROR (default: INFO)")
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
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
        return cmd_login(config)
    if args.command == "print-codeg-config":
        return cmd_print_codeg_config(args)
    return cmd_serve(config)


if __name__ == "__main__":
    raise SystemExit(main())
