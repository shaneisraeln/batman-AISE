"""Command line entry point.

    batman-mcp          run the server over stdio (what MCP clients launch)
    batman-mcp token    log in and create an access token
"""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import sys

from batman_ml import BatmanClient, BatmanError, ManagementClient

from batman_mcp import __version__


def main() -> int:
    parser = argparse.ArgumentParser(prog="batman-mcp", description="MCP server for BATMAN.")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command")
    token = commands.add_parser("token", help="log in and create an access token")
    token.add_argument("--base-url", default=os.getenv("BATMAN_BASE_URL"), help="BATMAN API URL")
    token.add_argument("--write", action="store_true", help="also allow changes")
    token.add_argument("--days", type=int, default=90, help="days until it expires (max 365)")
    args = parser.parse_args()
    try:
        return _create_token(args) if args.command == "token" else _serve()
    except BatmanError as exc:
        print(f"batman-mcp: {exc}", file=sys.stderr)
        return 1


def _serve() -> int:
    # stdout carries the protocol, so nothing here may print to it.
    from batman_mcp.server import build_server

    # httpx logs every URL, which would put session ids in the client's log files.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    writes = os.getenv("BATMAN_MCP_ALLOW_WRITES", "").strip().lower() in {"1", "true", "yes", "on"}
    inference = BatmanClient() if os.getenv("BATMAN_API_KEY") else None
    build_server(ManagementClient(), inference, allow_writes=writes).run()
    return 0


def _create_token(args: argparse.Namespace) -> int:
    scopes = ("read", "write") if args.write else ("read",)
    email = input("BATMAN email: ").strip()
    password = getpass.getpass("Password: ")
    raw = ManagementClient.create_access_token(
        args.base_url, email, password, "batman-mcp", scopes, args.days
    )
    print(f"\nAccess token ({', '.join(scopes)}, {args.days} days). It is shown only once:\n\n{raw}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
