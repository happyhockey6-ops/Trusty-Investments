"""Manage the security master from locally stored evidence."""

import argparse
import sys

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from ibi.core.maintenance import maintenance
from ibi.db.base import get_session_factory, session_scope
from ibi.db.models import Issuer
from ibi.securities.sync import check, sync
from ibi.securities.tiers import change_base, effective_tier


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    sync_parser = commands.add_parser("sync")
    mode = sync_parser.add_mutually_exclusive_group()
    mode.add_argument("--rebuild", action="store_true")
    mode.add_argument("--check", action="store_true")
    tiers = commands.add_parser("tier").add_subparsers(dest="action", required=True)
    listing = tiers.add_parser("list")
    listing.add_argument("--tier", choices=("T1", "T2", "T3"))
    for action in ("set", "clear"):
        command = tiers.add_parser(action)
        command.add_argument("identifier")
        if action == "set":
            command.add_argument("tier", choices=("T1", "T2"))
        command.add_argument("--reason", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "tier" and args.action == "list":
            with get_session_factory()() as session:
                tier = effective_tier()
                statement = (
                    select(Issuer.issuer_id, tier)
                    .where(tier == args.tier if args.tier else tier != "T0")
                    .order_by(Issuer.issuer_id)
                )
                for identity, tier_name in session.execute(statement):
                    print(identity, tier_name)
            return 0
        with maintenance(timeout=0), session_scope() as session:
            if args.command == "tier":
                message = change_base(
                    session, args.identifier, getattr(args, "tier", None), args.reason
                )
            elif args.check:
                return check(session, report=print)
            else:
                result = sync(session, rebuild=args.rebuild)
                message = " ".join(f"{key}={value}" for key, value in result.items())
        if message:
            print(message)
        return 0
    except TimeoutError:
        print("Maintenance lock busy", file=sys.stderr)
        return 75
    except ValueError as error:
        print(
            "Invalid security master evidence" if args.command == "sync" else str(error),
            file=sys.stderr,
        )
        return 1 if args.command == "sync" else 2
    except (OSError, SQLAlchemyError):
        print("Cannot access the maintenance lock or database", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
