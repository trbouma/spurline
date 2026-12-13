from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path

import uvicorn
from stroma import RelayError

from .config import Settings
from .main import create_app
from .commissioning import CommissioningError
from .service import ServiceCommissioning
from .witness import WitnessAuthorization
from .pq import DEFAULT_WITNESS_ALGORITHM


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a local Nostr relay.")
    parser.add_argument("--host", help="Host interface to bind.")
    parser.add_argument("--port", type=int, help="Port to bind.")
    parser.add_argument(
        "--database",
        type=Path,
        help="SQLite database path.",
    )
    parser.add_argument(
        "--no-verify-signatures",
        action="store_true", default=None,
        help="Accept events without Schnorr signature verification.",
    )
    parser.add_argument(
        "--public-url",
        help="Externally visible ws:// or wss:// relay URL.",
    )
    commands = parser.add_subparsers(dest="command")
    storage = commands.add_parser('storage', help='Offline SQLite snapshot and PostgreSQL migration.')
    storage_actions = storage.add_subparsers(dest='storage_action', required=True)
    snapshot = storage_actions.add_parser('snapshot', help='Create a consistent, upgraded SQLite copy; never modify the source.')
    snapshot.add_argument('--source', type=Path, required=True)
    snapshot.add_argument('--output', type=Path, required=True, help='New file; existing files are never overwritten.')
    for action in ('import-postgres', 'compare-postgres'):
        command = storage_actions.add_parser(action, help='Use SPURLINE_DATABASE_URL as the offline target.')
        command.add_argument('--source', type=Path, required=True, help='Prepared SQLite snapshot.')
        command.add_argument('--offline', action='store_true', required=True,
                             help='Confirm all relay processes using the target are stopped.')
        command.add_argument('--liboqs-path', type=Path, help='Trusted liboqs required when source contains PQ events.')
        command.add_argument('--filter-samples', type=int, default=100,
                             help='Evenly sampled events for supplementary author/tag/time filters; all bodies and ID visibility are checked.')
        command.add_argument('--filters-file', type=Path, help='JSON list of additional filter sets, e.g. [[{"kinds":[1418]}]].')
        command.add_argument('--statement-timeout-ms', type=int, default=300000,
                             help='Per-statement PostgreSQL timeout, default 300000, maximum 3600000; not total import duration.')
    pq_key = commands.add_parser("pq-keygen", help="Create a private PQ witness key file.")
    pq_key.add_argument("--file", type=Path, required=True)
    pq_key.add_argument("--liboqs-path", type=Path, required=True)
    from .pq import PQ_PROFILES
    pq_key.add_argument("--algorithm", choices=list(PQ_PROFILES), default=DEFAULT_WITNESS_ALGORITHM)
    operator = commands.add_parser("operator", help="Offline signing with an external operator key.")
    signing = operator.add_subparsers(dest="operator_action", required=True)
    for name in ("sign-commissioning", "sign-witness"):
        command = signing.add_parser(name, help="Validate, review and sign using a hidden private-key prompt.")
        command.add_argument("--file", type=Path, required=True, help="Signed request JSON or request-command output.")
        command.add_argument("--service-npub", required=True, help="Independently confirmed service npub or hex pubkey.")
        if name == "sign-witness":
            command.add_argument("--history-file", type=Path, help="Required for renewals: complete service witness show output.")
            command.add_argument("--commissioning-file", type=Path, required=True, help="Complete service show evidence JSON.")
            command.add_argument("--policy", type=Path, required=True, help="Exact UTF-8 approved policy bytes.")
    service = commands.add_parser("service", help="Locally administer service commissioning.")
    actions = service.add_subparsers(dest="action", required=True)
    request = actions.add_parser("request", help="Sign a request to the specified operator.")
    request.add_argument("operator_npub")
    commission = actions.add_parser("commission", help="Accept an operator attestation JSON from stdin.")
    commission.add_argument("--file", type=Path, help="Read attestation JSON from a file instead.")
    actions.add_parser("show", help="Show retained public evidence.")
    actions.add_parser("verify", help="Verify the complete retained evidence chain.")
    publish = actions.add_parser("publish", help="Publish retained evidence to specified relays.")
    publish.add_argument("--relay", action="append", required=True)
    publish.add_argument("--timeout", type=float, default=10)
    witness = actions.add_parser("witness", help="Request and retain operator authorization to witness.")
    witness_actions = witness.add_subparsers(dest="witness_action", required=True)
    witness_request = witness_actions.add_parser("request", help="Request authorization under a public policy.")
    witness_request.add_argument("--policy", type=Path, required=True, help="UTF-8 policy file; retained and publicly exposed.")
    duration = witness_request.add_mutually_exclusive_group(required=True)
    duration.add_argument("--valid-for", type=int, help="Authorization duration in seconds, at most one year.")
    duration.add_argument("--until-revoked", action="store_true", help="Explicitly request authorization without automatic expiry.")
    witness_request.add_argument("--kind", type=int, action="append", help="Repeat to select subject kinds (0..65535 except 1418); default: SPURLINE_WITNESS_KINDS.")
    renewal = witness_actions.add_parser("renew", help="Request a signed renewal referencing the lifecycle head.")
    renewal.add_argument("--policy", type=Path, required=True)
    duration = renewal.add_mutually_exclusive_group(required=True)
    duration.add_argument("--valid-for", type=int)
    duration.add_argument("--until-revoked", action="store_true")
    renewal.add_argument("--kind", type=int, action="append", help="Repeat to select subject kinds; default: SPURLINE_WITNESS_KINDS.")
    authorize = witness_actions.add_parser("authorize", help="Import the commissioned operator's signed authorization.")
    authorize.add_argument("--file", type=Path)
    revoke_request = witness_actions.add_parser("revocation-request", help="Prepare an unsigned operator revocation template.")
    revoke_request.add_argument("--reason", required=True, help="Public signed reason.")
    revoke = witness_actions.add_parser("revoke", help="Import an operator-signed revocation.")
    revoke.add_argument("--file", type=Path)
    for action in ("suspend", "resume"):
        control = witness_actions.add_parser(action, help=f"Locally {action} witness permission; never changes signed authority.")
        control.add_argument("--reason", required=True, help="Local audit reason, not published.")
    witness_actions.add_parser("history", help="Show all verified lifecycle evidence and local audit controls.")
    witness_actions.add_parser("show")
    witness_actions.add_parser("verify", help="Verify evidence and report its current validity state.")
    witness_publish = witness_actions.add_parser("publish", help="Publish retained witness request and authorization.")
    witness_publish.add_argument("--relay", action="append", required=True)
    witness_publish.add_argument("--timeout", type=float, default=10)
    return parser


async def publish_evidence(evidence, relays, timeout, *, names=None):
    from stroma import Event, RelayPool
    pool = RelayPool(relays, timeout=timeout)
    published = []
    for name in names or ("commissioning_request", "operator_attestation", "service_descriptor"):
        event = Event.load(evidence[name], validate=True)
        results = await pool.publish(event, require=len(set(relays)))
        published.append({"event_id": event.id, "relays": [result.relay for result in results]})
    return {"state": "published", "events": published}


def read_signed_event(path):
    if path:
        with path.open(encoding="utf-8") as stream:
            raw = stream.read(1024 * 1024 + 1)
    else:
        raw = sys.stdin.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise CommissioningError("attestation exceeds 1 MiB")
    event = json.loads(raw)
    return event["event"] if isinstance(event, dict) and "event" in event else event


def witness_command(args, settings):
    witness = WitnessAuthorization(settings)
    if args.witness_action in ("request", "renew"):
        return witness.request(args.policy, valid_for=args.valid_for, kinds=args.kind or list(settings.witness_kinds),
                               renew=args.witness_action == "renew", until_revoked=args.until_revoked)
    if args.witness_action == "authorize":
        return witness.authorize(read_signed_event(args.file))
    if args.witness_action == "revocation-request":
        return witness.revocation_request(args.reason)
    if args.witness_action == "revoke":
        return witness.revoke(read_signed_event(args.file))
    if args.witness_action in ("suspend", "resume"):
        return witness.control(args.witness_action, args.reason)
    if args.witness_action == "verify":
        return witness.verify()
    if args.witness_action == "publish":
        status = witness.verify()
        evidence = {}
        for index, entry in enumerate(status["history"]):
            for name in ("request", "authorization", "revocation"):
                if name in entry:
                    evidence[f"{index}:{name}"] = entry[name]
        return asyncio.run(publish_evidence(evidence, args.relay, args.timeout,
                                           names=tuple(evidence)))
    return witness.show()


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if args.command == 'storage':
        from .migration import migrate, snapshot
        from .pq import load_backend
        import os
        try:
            if args.storage_action == 'snapshot':
                result = snapshot(args.source, args.output)
            else:
                filters = json.loads(args.filters_file.read_text()) if args.filters_file else []
                if not isinstance(filters, list) or any(not isinstance(item, list) for item in filters):
                    raise ValueError('filters-file must contain a list of filter sets')
                result = migrate(args.source, os.getenv('SPURLINE_DATABASE_URL'),
                                 import_data=args.storage_action == 'import-postgres',
                                 backend=load_backend(args.liboqs_path) if args.liboqs_path else None,
                                 filter_samples=args.filter_samples, filters=filters,
                                 statement_timeout_ms=args.statement_timeout_ms)
        except Exception as exc:
            # Driver diagnostics can contain connection details. Do not print a DSN
            # or event contents; a failed import never reports successful completion.
            from .migration import MigrationError
            detail = str(exc) if isinstance(exc, MigrationError) else type(exc).__name__
            import psycopg
            if isinstance(exc, psycopg.errors.OutOfMemory):
                if exc.diag.message_primary == 'out of shared memory':
                    detail = ('PostgreSQL shared-memory exhaustion (SQLSTATE 53200); '
                              'inspect database logs and lock usage, not just container RAM')
                else:
                    detail = 'PostgreSQL memory exhaustion (SQLSTATE 53200); inspect database logs'
            parser.exit(1, f'Migration failed: {detail}. No successful import confirmed.\n')
        print(json.dumps(result, indent=2))
        return
    if args.command == "pq-keygen":
        from .pq import generate_witness_key, load_backend
        try:
            result = generate_witness_key(args.file, load_backend(args.liboqs_path), algorithm=args.algorithm)
        except (OSError, ValueError, RuntimeError) as exc:
            parser.exit(1, f"Error: {exc}\n")
        print(json.dumps(result, indent=2))
        return
    if args.command == "operator":
        from .operator_signing import sign
        try:
            result = sign(args)
        except (CommissioningError, OSError, ValueError, EOFError, KeyboardInterrupt) as exc:
            parser.exit(1, f"Error: {exc or 'signing cancelled'}\n")
        print(json.dumps(result, indent=2))
        return
    settings = Settings.from_env()
    overrides = {key: value for key, value in {
        "host": args.host, "port": args.port, "database_path": args.database,
        "verify_signatures": False if args.no_verify_signatures else None,
        "public_url": args.public_url,
    }.items() if value is not None}
    settings = replace(settings, **overrides)
    if args.command == "service":
        service = ServiceCommissioning(settings)
        try:
            if args.action == "witness":
                result = witness_command(args, settings)
            elif args.action == "request":
                result = service.request(args.operator_npub)
            elif args.action == "commission":
                result = service.commission(read_signed_event(args.file))
            elif args.action == "verify":
                result = service.verify()
            elif args.action == "publish":
                service.verify()
                result = asyncio.run(publish_evidence(service.show()["evidence"], args.relay, args.timeout))
            else:
                result = service.show()
        except (CommissioningError, OSError, ValueError, sqlite3.Error, RelayError) as exc:
            parser.exit(1, f"Error: {exc}\n")
        print(json.dumps(result, indent=2))
        return
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port)
