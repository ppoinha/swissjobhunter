"""
Admin CLI: `swissjobhunter-admin` (or `python -m swissjobhunter.admin`).

Run it where the server's data lives, e.g. inside the running container:

    docker compose exec swissjobhunter-mcp swissjobhunter-admin user add alice

Commands:
    user add NAME [--no-token] [--label L]   create a user (and print their first token)
    user invite NAME [--days N]              one-time invite code for the OAuth sign-in page
    user invites [NAME]                      invites with their state (valid/used/expired), UTC
                                             (creates the user if needed; needs PUBLIC_URL)
    user signout NAME                        revoke every OAuth sign-in of a user
    user list                                users, job counts, tokens, terms accepted
    user disable NAME | user enable NAME     refuse / allow all of a user's tokens, data kept
    user rename OLD NEW                      e.g. the migrated "default" user → your name
    user delete NAME --yes                   delete the user, their jobs, tokens and CVs
    token create NAME [--label L]            issue another token (printed once)
    token list [NAME]                        tokens (prefix only, never the secret)
    token revoke ID                          revoke one token immediately
    probe-sources [--keyword K] [--location L] [--sources S ...]
                                             try each job board once from this machine and
                                             report which ones answer and which are blocked
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from typing import Optional

from . import users
from .db import init_db


def _print_token(token: str, info: users.TokenInfo) -> None:
    print(f"Token for {info.user} (id {info.id}{', ' + info.label if info.label else ''}):\n")
    print(f"    {token}\n")
    print("It is shown only once: give it to the user now. In their MCP client they send it as\n"
          "    Authorization: Bearer <token>")


async def _probe(keyword: str, location: str, sources: Optional[list[str]], timeout: float) -> list[dict]:
    from .pipeline import validate_sources
    from .scrapers import ALL_SOURCES, SCRAPER_REGISTRY

    names = validate_sources(sources) if sources else list(ALL_SOURCES)

    async def one(name: str) -> dict:
        started = time.monotonic()
        found = 0
        try:
            async def run() -> None:
                nonlocal found
                async with SCRAPER_REGISTRY[name]() as scraper:
                    async for _ in scraper.scrape(keyword, location, 1):
                        found += 1
                        if found >= 3:
                            return
            await asyncio.wait_for(run(), timeout)
            status, error = ("ok" if found else "empty"), None
        except asyncio.TimeoutError:
            status, error = ("ok" if found else "timed_out"), None
        except Exception as exc:
            status, error = "failed", (str(exc).strip().splitlines() or [""])[0][:200]
        return {"source": name, "status": status, "found": found, "error": error,
                "seconds": round(time.monotonic() - started, 1)}

    return list(await asyncio.gather(*(one(n) for n in names)))


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="swissjobhunter-admin", description="Manage users and tokens.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    user = sub.add_parser("user").add_subparsers(dest="action", required=True)
    p = user.add_parser("add")
    p.add_argument("name")
    p.add_argument("--no-token", action="store_true")
    p.add_argument("--label")
    p = user.add_parser("invite")
    p.add_argument("name")
    p.add_argument("--days", type=int)
    user.add_parser("invites").add_argument("name", nargs="?")
    user.add_parser("signout").add_argument("name")
    user.add_parser("list")
    for action in ("disable", "enable"):
        user.add_parser(action).add_argument("name")
    p = user.add_parser("rename")
    p.add_argument("old")
    p.add_argument("new")
    p = user.add_parser("delete")
    p.add_argument("name")
    p.add_argument("--yes", action="store_true", help="really delete everything of this user")

    token = sub.add_parser("token").add_subparsers(dest="action", required=True)
    p = token.add_parser("create")
    p.add_argument("name")
    p.add_argument("--label")
    token.add_parser("list").add_argument("name", nargs="?")
    token.add_parser("revoke").add_argument("id", type=int)

    p = sub.add_parser("probe-sources")
    p.add_argument("--keyword", default="software engineer")
    p.add_argument("--location", default="Zürich")
    p.add_argument("--sources", nargs="*")
    p.add_argument("--timeout", type=float, default=60.0)
    p.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)

    if args.cmd == "probe-sources":
        results = asyncio.run(_probe(args.keyword, args.location, args.sources, args.timeout))
        if args.json:
            print(json.dumps(results, indent=2))
        else:
            for r in results:
                line = f"{r['status']:<10} {r['source']:<22} {r['found']} job(s) in {r['seconds']}s"
                print(line + (f"  {r['error']}" if r["error"] else ""))
        return 0 if all(r["status"] in ("ok", "empty") for r in results) else 1

    init_db()
    try:
        if args.cmd == "user":
            if args.action == "add":
                u = users.create_user(args.name)
                print(f"Created user {u.name} (id {u.id}).")
                if not args.no_token:
                    _print_token(*users.create_token(u.name, args.label))
            elif args.action == "invite":
                from .config import settings
                from .oauth import create_invite
                code, expires = create_invite(args.name, args.days)
                print(f"Invite code for {users.normalize_user_name(args.name)}, valid once until "
                      f"{expires:%Y-%m-%d %H:%M} UTC:\n\n    {code}\n")
                where = f"{settings.public_url.rstrip('/')}/mcp" if settings.public_url else "<server URL>/mcp"
                print(f"In Claude: Settings → Connectors → Add custom connector → {where}\n"
                      "then enter this code on the sign-in page.")
                if not settings.public_url:
                    print("\nwarning: PUBLIC_URL is not set, so the server has no sign-in page yet.",
                          file=sys.stderr)
            elif args.action == "invites":
                from .oauth import list_invites
                rows = list_invites(args.name)
                if not rows:
                    print("No invites.")
                for r in rows:
                    used = f"  used {r['used']:%Y-%m-%d %H:%M}" if r["used"] else ""
                    print(f"{r['id']:>4}  {r['user']:<24} created {r['created']:%Y-%m-%d %H:%M}  "
                          f"expires {r['expires']:%Y-%m-%d %H:%M}  {r['state']}{used}")
            elif args.action == "signout":
                from .oauth import sign_out_user
                n = sign_out_user(users.get_user(args.name).id)
                print(f"Revoked {n} OAuth token(s) of {args.name}.")
            elif args.action == "list":
                for u in users.list_users():
                    flag = " (disabled)" if u["disabled"] else ""
                    terms = (f"terms v{u['terms_version']} {u['terms_accepted'][:10]}"
                             if u["terms_version"] else "terms not accepted")
                    print(f"{u['id']:>4}  {u['name']:<24} {u['jobs']:>5} jobs  "
                          f"{u['active_tokens']} active token(s)  {terms}{flag}")
            elif args.action in ("disable", "enable"):
                users.set_disabled(args.name, args.action == "disable")
                print(f"User {args.name} {args.action}d.")
            elif args.action == "rename":
                users.rename_user(args.old, args.new)
                print(f"Renamed {args.old} → {args.new}.")
            elif args.action == "delete":
                if not args.yes:
                    print("This deletes the user's jobs, tokens and CV files for good. Add --yes.",
                          file=sys.stderr)
                    return 2
                counts = users.delete_user(args.name)
                print(f"Deleted {args.name}: {counts['jobs']} jobs, {counts['tokens']} tokens, CV files.")
        elif args.cmd == "token":
            if args.action == "create":
                _print_token(*users.create_token(args.name, args.label))
            elif args.action == "list":
                for t in users.list_tokens(args.name):
                    state = "revoked" if t.revoked else f"last used {t.last_used_at or 'never'}"
                    print(f"{t.id:>4}  {t.user:<24} {t.prefix:<14} {t.label or '':<20} {state}")
            elif args.action == "revoke":
                users.revoke_token(args.id)
                print(f"Token {args.id} revoked.")
    except users.UserError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
