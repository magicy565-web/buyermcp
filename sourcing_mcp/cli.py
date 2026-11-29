"""
Admin commands (run with DATABASE_URL set):
  python -m sourcing_mcp.cli migrate
  python -m sourcing_mcp.cli create-site <slug> "<name>" [--webhook-url URL]
  python -m sourcing_mcp.cli rotate-site-token <slug>
  python -m sourcing_mcp.cli create-ops-user <email> "<name>" [--admin]      (password read from OPS_PASSWORD or prompt)
  python -m sourcing_mcp.cli import-suppliers <file.csv>
  python -m sourcing_mcp.cli create-network <operator-reviewed.json>
  python -m sourcing_mcp.cli enroll-merchant <operator-reviewed.json>
  python -m sourcing_mcp.cli verify-buyer-contact <operator-reviewed.json>
  python -m sourcing_mcp.cli authorize-case <operator-reviewed.json>
  python -m sourcing_mcp.cli revoke-case-mandate <operator-reviewed.json>
Secrets are printed once and never stored in plain text, except the webhook secret the core needs to sign pushes.
"""
import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from .core import db, security, suppliers, network_admin
from .core.events import AgentError

NETWORK_COMMANDS = {
    "create-network": network_admin.create_network,
    "enroll-merchant": network_admin.enroll_merchant,
    "verify-buyer-contact": network_admin.verify_buyer_contact,
    "authorize-case": network_admin.authorize_case,
    "revoke-case-mandate": network_admin.revoke_case_mandate,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sourcing_mcp.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate")
    site = commands.add_parser("create-site")
    site.add_argument("slug")
    site.add_argument("name")
    site.add_argument("--webhook-url")
    rotate = commands.add_parser("rotate-site-token")
    rotate.add_argument("slug")
    user = commands.add_parser("create-ops-user")
    user.add_argument("email")
    user.add_argument("name")
    user.add_argument("--admin", action="store_true")
    imported = commands.add_parser("import-suppliers")
    imported.add_argument("file")
    for name in NETWORK_COMMANDS:
        command = commands.add_parser(name, help="Record an operator-reviewed network/authorization JSON file")
        command.add_argument("file")
        command.add_argument("--actor", required=True, help="Auditable operator identity, for example desk@example.test")
    args = parser.parse_args(argv)

    if args.command == "migrate":
        print("Applied:", ", ".join(db.migrate()) or "nothing new")
        return 0
    if args.command in NETWORK_COMMANDS:
        try:
            data_file = Path(args.file)
            if data_file.stat().st_size > 65536:
                raise AgentError(422, "PROVISIONING_TOO_LARGE", "The operator input must not exceed 64 KiB.")
            data = json.loads(data_file.read_text(encoding="utf-8"))
            if not args.actor.strip() or len(args.actor) > 200:
                raise AgentError(422, "INVALID_OPERATOR", "Provide a bounded operator identity for the audit trail.")
            with db.connect() as conn, conn.cursor() as cur:
                result = NETWORK_COMMANDS[args.command](cur, data, args.actor.strip())
            print(json.dumps(result, ensure_ascii=False))
            return 0
        except (OSError, UnicodeError, json.JSONDecodeError):
            print("Could not read a valid UTF-8 operator JSON file.", file=sys.stderr)
            return 1
        except AgentError as exc:
            print(f"{exc.code}: {exc.message}", file=sys.stderr)
            return 1
    with db.connect() as conn, conn.cursor() as cur:
        if args.command == "create-site":
            token, secret = security.new_token(), security.new_token()
            cur.execute("INSERT INTO site (slug, name, service_token_hash, webhook_url, webhook_secret) VALUES (%s, %s, %s, %s, %s)",
                        (args.slug, args.name, security.token_hash(token), args.webhook_url, secret if args.webhook_url else None))
            print(f"BUYERSITE_SOURCING_TOKEN={token}")
            if args.webhook_url:
                print(f"BUYERSITE_AGENT_WEBHOOK_SECRET={secret}")
        elif args.command == "rotate-site-token":
            token = security.new_token()
            cur.execute("UPDATE site SET service_token_hash = %s WHERE slug = %s", (security.token_hash(token), args.slug))
            if cur.rowcount != 1:
                print("No such site", file=sys.stderr)
                return 1
            print(f"BUYERSITE_SOURCING_TOKEN={token}")
        elif args.command == "create-ops-user":
            password = os.environ.get("OPS_PASSWORD") or getpass.getpass("Password: ")
            if len(password) < 12:
                print("Use at least 12 characters.", file=sys.stderr)
                return 1
            cur.execute("INSERT INTO ops_user (email, name, password_hash, role) VALUES (lower(%s), %s, %s, %s)",
                        (args.email, args.name, security.hash_password(password), "admin" if args.admin else "operator"))
            print("Created", args.email)
        elif args.command == "import-suppliers":
            result = suppliers.import_rows(cur, suppliers.parse_csv(Path(args.file).read_text(encoding="utf-8")), "cli")
            print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
