from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse

from . import __version__
from .config import Settings
from .events import EventValidationError, StoredEvent, validate_event
from .filters import FilterValidationError, matches_any_filter, normalize_filters
from .homepage import render_homepage, operator_profile
from .identity import bind_service_identity
from .service import ServiceCommissioning
from .witness import WitnessAuthorization
from .automatic_witness import AutomaticWitness
from .storage import EventStorage, SQLiteStorage, StorageError
from .statistics import StatisticsWorker, public_snapshot, render_statistics, updated_label
from .pq import PQ_PROFILE, PQ_PROFILES, load_backend
from .replacement import is_replaceable
from .retention import RetentionWorker, expired
from .access import ReadScope, AUTH_KIND, relay_url

logger = logging.getLogger(__name__)

SubscriptionMap = dict[str, list[dict[str, Any]]]


class VerificationAdmissionRejected(Exception):
    pass


class RelayService:
    def __init__(self, store: EventStorage, *, verify_signatures: bool = True,
                 pq_backend=None, max_message_bytes=1048576, verification_concurrency=4,
                 verification_queue_limit=64, verification_wait_seconds=5.0,
                 gift_wrap_retention_days=30, protected_kinds=(), public_url=None) -> None:
        self.store = store
        self.gift_wrap_retention_days = gift_wrap_retention_days
        configure_retention = getattr(store, 'configure_retention', None)
        if callable(configure_retention):
            configure_retention(gift_wrap_retention_days)
        elif gift_wrap_retention_days != 30:
            raise ValueError('Storage backend does not support configurable retention')
        self.verify_signatures = verify_signatures
        self.witness = None
        self.pq_backend = pq_backend
        self.max_message_bytes = max_message_bytes
        self.verifications = asyncio.Semaphore(verification_concurrency)
        self.verification_queue_limit = verification_queue_limit
        self.verification_wait_seconds = verification_wait_seconds
        self.verification_waiters = 0
        self.connections: dict[WebSocket, SubscriptionMap] = {}
        self.protected_kinds = protected_kinds
        self.public_url = relay_url(public_url) if protected_kinds else None
        self.authentication = {}
        self.read_scopes = {}

    @asynccontextmanager
    async def verification_slot(self):
        if self.verifications.locked():
            if self.verification_waiters >= self.verification_queue_limit:
                raise VerificationAdmissionRejected("queue full")
            self.verification_waiters += 1
            try:
                # Timeout covers admission only, never native work or a write.
                async with asyncio.timeout(self.verification_wait_seconds):
                    await self.verifications.acquire()
            except TimeoutError:
                raise VerificationAdmissionRejected("wait timed out") from None
            finally:
                self.verification_waiters -= 1
        else:
            await self.verifications.acquire()
        try:
            yield
        finally:
            self.verifications.release()

    async def _native_work(self, function, *args, **kwargs):
        task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Repeated cancellation must not release capacity while a thread
            # still verifies or persists an event. Consume its eventual error.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()
            raise

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        self.connections[websocket] = {}
        if self.protected_kinds:
            self.authentication[websocket] = {'challenge': secrets.token_hex(32), 'keys': set(), 'attempts': 0}
            self.read_scopes[websocket] = {}
            try:
                await websocket.send_json(['AUTH', self.authentication[websocket]['challenge']])
            except BaseException:
                self.disconnect(websocket)
                raise

    def disconnect(self, websocket: WebSocket) -> None:
        self.connections.pop(websocket, None)
        self.authentication.pop(websocket, None)
        self.read_scopes.pop(websocket, None)

    async def handle_message(self, websocket: WebSocket, message: str) -> None:
        if len(message) > self.max_message_bytes or len(message.encode('utf-8')) > self.max_message_bytes:
            await websocket.close(code=1009)
            raise WebSocketDisconnect(code=1009)
        try:
            payload = json.loads(message)
        except json.JSONDecodeError:
            await websocket.send_json(["NOTICE", "invalid JSON"])
            return

        if not isinstance(payload, list) or not payload or not isinstance(payload[0], str):
            await websocket.send_json(["NOTICE", "message must be a Nostr array"])
            return

        match payload[0]:
            case "AUTH" if self.protected_kinds:
                await self._handle_auth(websocket, payload)
            case "EVENT":
                await self._handle_event(websocket, payload)
            case "REQ":
                await self._handle_req(websocket, payload)
            case "CLOSE":
                await self._handle_close(websocket, payload)
            case _:
                await websocket.send_json(["NOTICE", f"unsupported command: {payload[0]}"])

    async def _handle_auth(self, websocket, payload):
        state = self.authentication[websocket]
        state['attempts'] += 1
        raw = payload[1] if len(payload) == 2 and isinstance(payload[1], dict) else {}
        event_id = raw.get('id', '')
        if not isinstance(event_id, str) or len(event_id) != 64:
            event_id = ''
        if state['attempts'] > 8:
            await websocket.send_json(['OK', event_id, False, 'rate-limited: AUTH attempt limit'])
            await websocket.close(code=1008)
            raise WebSocketDisconnect(code=1008)
        try:
            if len(json.dumps(raw).encode()) > 8192 or raw.get('kind') != AUTH_KIND:
                raise ValueError('invalid AUTH')
            # AUTH remains classical and always verified, independently of PQ
            # event acceptance and any ordinary verification configuration.
            async with self.verification_slot():
                event = await self._native_work(validate_event, raw, verify_signature=True)
            if abs(int(time.time()) - event.created_at) > 300:
                raise ValueError('AUTH timestamp outside window')
            challenges = [tag for tag in event.tags if tag and tag[0] == 'challenge']
            relays = [tag for tag in event.tags if tag and tag[0] == 'relay']
            if challenges != [['challenge', state['challenge']]] or len(relays) != 1 or len(relays[0]) != 2:
                raise ValueError('AUTH binding mismatch')
            if relay_url(relays[0][1]) != self.public_url:
                raise ValueError('AUTH relay mismatch')
            if event.pubkey not in state['keys'] and len(state['keys']) >= 4:
                raise ValueError('AUTH principal limit')
        except VerificationAdmissionRejected:
            await websocket.send_json(['OK', event_id, False, 'rate-limited: AUTH verification capacity'])
            return
        except (ValueError, TypeError, RuntimeError):
            await websocket.send_json(['OK', event_id, False, 'invalid: authentication proof rejected'])
            return
        state['keys'].add(event.pubkey)
        await websocket.send_json(['OK', event.id, True, ''])

    async def _handle_event(self, websocket: WebSocket, payload: list[Any]) -> None:
        if len(payload) != 2:
            await websocket.send_json(["NOTICE", "EVENT expects one event object"])
            return

        raw_event = payload[1]
        event_id = raw_event.get("id") if isinstance(raw_event, dict) else ""
        if isinstance(raw_event, dict) and raw_event.get('kind') == AUTH_KIND:
            await websocket.send_json(['OK', event_id, False, 'blocked: AUTH proofs are not published events'])
            return

        try:
            async with self.verification_slot():
                event = await self._native_work(validate_event, raw_event,
                    verify_signature=self.verify_signatures, pq_backend=self.pq_backend)
                if expired(event, gift_wrap_days=self.gift_wrap_retention_days):
                    await websocket.send_json(['OK', event.id, False, 'blocked: event is outside relay retention window'])
                    return
                if self.witness:
                    inserted = await self._native_work(self.witness.accept, event)
        except VerificationAdmissionRejected as exc:
            await websocket.send_json(["OK", event_id, False,
                                       f"rate-limited: verification capacity reached ({exc})"])
            return
        except EventValidationError as exc:
            await websocket.send_json(["OK", event_id, False, f"invalid: {exc}"])
            return
        except (StorageError, sqlite3.Error, OverflowError):
            logger.exception("Witness storage failed")
            await websocket.send_json(["OK", event_id, False, "error: storage could not confirm publication"])
            return
        except RuntimeError:
            logger.exception("Signature backend failed")
            await websocket.send_json(["OK", event_id, False, "error: signature backend unavailable"])
            return

        try:
            if not self.witness:
                inserted = await self.store.save(event)
        except (StorageError, sqlite3.Error, OverflowError):
            logger.exception("Event storage failed")
            await websocket.send_json(["OK", event.id, False, "error: storage could not confirm publication"])
            return
        if not inserted:
            await websocket.send_json(["OK", event.id, True, "duplicate: already have event"])
            return

        await websocket.send_json(["OK", event.id, True, ""])
        await self.broadcast(event)

    async def _handle_req(self, websocket: WebSocket, payload: list[Any]) -> None:
        if len(payload) < 3 or not isinstance(payload[1], str):
            await websocket.send_json(["NOTICE", "REQ expects a subscription id and filters"])
            return

        subscription_id = payload[1]
        if subscription_id not in self.connections[websocket] and len(self.connections[websocket]) >= 64:
            await websocket.send_json(["CLOSED", subscription_id, "rate-limited: subscription limit reached"])
            return
        self.connections[websocket].pop(subscription_id, None)
        if self.protected_kinds:
            self.read_scopes[websocket].pop(subscription_id, None)
        try:
            filters = normalize_filters(payload[2:])
        except FilterValidationError as exc:
            await websocket.send_json(["CLOSED", subscription_id, f"invalid: {exc}"])
            return
        scope = None
        if self.protected_kinds:
            keys = frozenset(self.authentication[websocket]['keys'])
            if not keys and any(set(f.get('kinds', ())) & set(self.protected_kinds) for f in filters):
                await websocket.send_json(['CLOSED', subscription_id, 'auth-required: protected kind requires author authentication'])
                return
            scope = ReadScope(self.protected_kinds, keys)
            self.read_scopes[websocket][subscription_id] = scope
        self.connections[websocket][subscription_id] = filters

        try:
            events = await self.store.query(filters, read_scope=scope) if scope else await self.store.query(filters)
        except StorageError:
            logger.exception("Subscription query failed")
            self.connections[websocket].pop(subscription_id, None)
            if self.protected_kinds:
                self.read_scopes[websocket].pop(subscription_id, None)
            await websocket.send_json(["CLOSED", subscription_id, "error: storage query failed"])
            return
        for event in events:
            if (event.kind != AUTH_KIND and not expired(event, gift_wrap_days=self.gift_wrap_retention_days)
                    and (scope is None or scope.allows(event))):
                await websocket.send_json(["EVENT", subscription_id, event.to_dict()])
        await websocket.send_json(["EOSE", subscription_id])

    async def _handle_close(self, websocket: WebSocket, payload: list[Any]) -> None:
        if len(payload) != 2 or not isinstance(payload[1], str):
            await websocket.send_json(["NOTICE", "CLOSE expects a subscription id"])
            return
        self.connections[websocket].pop(payload[1], None)
        if self.protected_kinds:
            self.read_scopes[websocket].pop(payload[1], None)

    async def broadcast(self, event: StoredEvent) -> None:
        if event.kind == AUTH_KIND:
            return
        if expired(event, gift_wrap_days=self.gift_wrap_retention_days):
            return
        if is_replaceable(event.kind):
            try:
                if not await self.store.query([{"ids": [event.id]}]):
                    return
            except StorageError:
                logger.exception("Could not check replacement visibility for broadcast")
                return
        sends = []
        for websocket, subscriptions in list(self.connections.items()):
            for subscription_id, filters in subscriptions.items():
                scope = self.read_scopes.get(websocket, {}).get(subscription_id)
                permitted = (not self.protected_kinds or (scope is not None and scope.allows(event)))
                if permitted and matches_any_filter(event, filters):
                    sends.append(websocket.send_json(["EVENT", subscription_id, event.to_dict()]))
        if sends:
            await asyncio.gather(*sends, return_exceptions=True)


def create_app(settings: Settings | None = None, *, store: EventStorage | None = None) -> FastAPI:
    configured = settings or Settings.from_env()
    pq_backend = load_backend(configured.pq_liboqs_path) if configured.pq_enabled else None
    if store is None:
        if configured.database_url:
            from .postgres import PostgreSQLStorage
            store = PostgreSQLStorage(configured.database_url,
                pool_size=configured.postgres_pool_size, timeout=configured.postgres_timeout_seconds,
                statement_timeout_ms=configured.postgres_statement_timeout_ms)
        else:
            store = SQLiteStorage(configured.database_path)
    relay = RelayService(store, verify_signatures=configured.verify_signatures, pq_backend=pq_backend,
                         max_message_bytes=configured.max_message_bytes,
                         verification_concurrency=configured.verification_concurrency,
                         verification_queue_limit=configured.verification_queue_limit,
                         verification_wait_seconds=configured.verification_wait_seconds,
                         gift_wrap_retention_days=configured.gift_wrap_retention_days,
                         protected_kinds=configured.protected_kinds, public_url=configured.public_url)
    if configured.witness_enabled:
        witness_store = getattr(store, 'witness_store', None)
        if witness_store is None:
            raise ValueError("automatic witnessing requires a witness-capable storage backend")
        try:
            relay.witness = AutomaticWitness(configured, witness_store, pq_backend=pq_backend)
        except Exception:
            witness_store.close()
            raise

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        worker = None
        statistics_task = None
        retention_task = None
        try:
            bind_service_identity(
                configured.database_path, npub=configured.service_npub
            )
            await asyncio.to_thread(ServiceCommissioning(configured).show)
            await asyncio.to_thread(WitnessAuthorization(configured).show)
            if relay.witness:
                worker = asyncio.create_task(relay.witness.run(relay.broadcast))
            statistics_task = asyncio.create_task(statistics.run())
            retention_task = asyncio.create_task(retention.run())
            yield
        finally:
            retention.stopping.set()
            if retention_task:
                await retention_task
            statistics.stopping.set()
            if statistics_task:
                await statistics_task
            if worker:
                relay.witness.stopping.set()
                await worker
            await app.state.store.close()

    app = FastAPI(
        title="Spurline",
        description="A local-first relay for individuals and communities.",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.settings = configured
    app.state.store = store
    app.state.relay = relay
    statistics = StatisticsWorker(store, configured.statistics_interval_seconds, configured.statistics_timeout_seconds)
    app.state.statistics = statistics
    retention = RetentionWorker(store, gift_wrap_days=configured.gift_wrap_retention_days)
    app.state.retention = retention
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "OPTIONS"],
        allow_headers=["*"],
        max_age=86400,
    )

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Access-Control-Allow-Origin", "*")
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        return response

    @app.get("/", response_model=None)
    async def root(request: Request):
        info = await asyncio.to_thread(relay_info, configured,
            witness_algorithm=relay.witness.signing_algorithm if relay.witness else None)
        if "text/html" in request.headers.get("accept", "").lower():
            return await dashboard(info)
        return info

    @app.get("/witness", response_class=HTMLResponse)
    async def witness_page():
        info = await asyncio.to_thread(relay_info, configured,
            witness_algorithm=relay.witness.signing_algorithm if relay.witness else None)
        return await dashboard(info, witness_page=True)

    async def dashboard(info, *, witness_page=False):
        snapshot = public_snapshot(statistics.snapshot, configured.protected_kinds)
        identity = info["service_identity"]
        witness_status = await asyncio.to_thread(WitnessAuthorization(configured).show)
        policy_matches = bool(relay.witness and relay.witness._policy_allows_mode(witness_status))
        pq_key = relay.witness.pq_key if relay.witness else None
        profile = None
        if not witness_page and identity['state'] == 'commissioned' and identity['operator']:
            profile = await operator_profile(store, identity['operator'])
        return HTMLResponse(
            render_homepage(
                info=info, witness_page=witness_page,
                version=__version__,
                stored_events=snapshot['total'] if snapshot else None,
                protected_total=snapshot.get('protected_total') if snapshot else None,
                statistics_updated=updated_label(snapshot),
                kind_counts={row['kind']: row['count'] for row in snapshot['kinds']}
                            if witness_page and snapshot else None,
                relay_url=info["relay"]["websocket_url"],
                verify_signatures=configured.verify_signatures,
                supported_nips=info["supported_nips"],
                service_npub=configured.service_npub,
                service_fips_ipv6_address=(
                    configured.service_fips_ipv6_address
                ),
                service_management=identity["management"],
                service_state=identity["state"],
                operator_npub=identity['operator'],
                profile=profile,
                witness_status=witness_status,
                witness_enabled=bool(relay.witness),
                pq_witness_enabled=bool(relay.pq_backend and configured.pq_witness_key_file),
                witness_policy_matches=policy_matches,
                pq_verification_enabled=bool(relay.pq_backend and configured.verify_signatures),
                pq_public_key=pq_key.public_key if pq_key else None,
                pq_algorithm=pq_key.algorithm if pq_key else None,
                witness_kinds=configured.witness_kinds,
                configured_witness_algorithm=configured.witness_algorithm,
                witness_algorithm=relay.witness.signing_algorithm if relay.witness else None,
            )
        )

    @app.get("/statistics", response_class=HTMLResponse)
    async def statistics_page():
        return render_statistics(public_snapshot(statistics.snapshot, configured.protected_kinds),
                                 configured.statistics_interval_seconds, protected_count=len(set(configured.protected_kinds)))

    @app.get("/health")
    async def health():
        return {"status": "ok", "service": "spurline", "version": __version__}

    @app.get("/assets/spurline-logo.svg", include_in_schema=False)
    async def spurline_logo():
        return FileResponse(
            Path(__file__).with_name("assets") / "spurline-logo.svg",
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/info")
    async def info():
        return await asyncio.to_thread(relay_info, configured,
            witness_algorithm=relay.witness.signing_algorithm if relay.witness else None)

    @app.get("/v1/service-identity")
    async def service_identity():
        status = await asyncio.to_thread(ServiceCommissioning(configured).show)
        info = await asyncio.to_thread(relay_info, configured, status=status)
        return {"service_identity": info["service_identity"], "evidence": status["evidence"]}

    @app.get("/v1/witness-authorization")
    async def witness_authorization():
        status = await asyncio.to_thread(WitnessAuthorization(configured).show)
        return {key: value for key, value in status.items() if key != "local_controls"}

    @app.get("/v1/witness-status/{digest}")
    async def witness_status(digest: str):
        if len(digest) != 64 or any(ch not in '0123456789abcdef' for ch in digest):
            return {"state": "invalid-digest"}
        if not relay.witness:
            return {"state": "disabled", "receipt_event_id": None}
        return await asyncio.to_thread(relay.witness.status, digest)

    @app.get("/.well-known/nostr.json")
    async def well_known_info():
        return await asyncio.to_thread(relay_info, configured,
            witness_algorithm=relay.witness.signing_algorithm if relay.witness else None)

    @app.websocket("/")
    async def nostr_relay(websocket: WebSocket):
        await relay.connect(websocket)
        try:
            while True:
                message = await websocket.receive_text()
                await relay.handle_message(websocket, message)
        except WebSocketDisconnect:
            pass
        finally:
            relay.disconnect(websocket)

    return app


def relay_info(settings: Settings, *, status: dict[str, Any] | None = None,
               witness_algorithm: str | None = None) -> dict[str, Any]:
    if status is None:
        status = ServiceCommissioning(settings).show()
    witness = WitnessAuthorization(settings).show()
    return {
        "name": "Spurline",
        "description": "A local-first relay for individuals and communities.",
        "software": "spurline",
        "version": __version__,
        "post_quantum": {"enabled": settings.pq_enabled, "profile": PQ_PROFILE,
                         "profiles": list(PQ_PROFILES.values()),
                         "algorithm_selection": "signed-alg-tag-or-legacy-inference",
                         "nonstandard_extension": True,
                         "witness_signing": bool(settings.pq_witness_key_file)},
        "automatic_witness": {"configured": settings.witness_enabled,
                              "configured_algorithm": settings.witness_algorithm,
                              "signing_algorithm": witness_algorithm,
                              "configured_subject_kinds": list(settings.witness_kinds),
                              "authorized_subject_kinds": witness.get('subject_kinds', []),
                              "eligible_subject_kinds": sorted(set(settings.witness_kinds).intersection(witness.get('subject_kinds', [])))
                                  if settings.witness_enabled and witness.get('witnessing_permitted') else [],
                              "clock_mode": settings.witness_clock_mode,
                              "receipt_version": settings.witness_receipt_version,
                              "pq_subject_receipt_version": 4 if settings.pq_witness_key_file else 5,
                              "publication": "local", "receipt_kind": 1418,
                              "status_url": "/v1/witness-status/{signed_event_digest}",
                              "clock_health_required": settings.witness_clock_mode != 'system'},
        "witness_authorization": {key: value for key, value in witness.items()
                                  if key not in {"evidence", "history", "pending", "pending_status", "local_controls"}},
        "service_identity": {
            "npub": settings.service_npub,
            "fips_ipv6_address": settings.service_fips_ipv6_address,
            "type": "nostr-relay",
            "management": settings.service_management,
            "state": status["state"],
            "descriptor_event_id": status.get("service_descriptor_event_id"),
            "operator": status.get("operator_npub"),
        },
        "supported_nips": [1, 42] if settings.protected_kinds else [1],
        "spurline_access": {
            "version": 1,
            "enforcement": "enforced" if settings.protected_kinds else "off",
            "challenge_on_connect": bool(settings.protected_kinds),
            "protected_kinds": [{"kind": kind, "read": "author", "authentication": "nip42"}
                                for kind in settings.protected_kinds],
        },
        "contact": "",
        "pubkey": "",
        "limitation": {
            "payment_required": False,
            "auth_required": False,
            "restricted_writes": False,
        },
        "relay": {
            "websocket_url": settings.public_url or f"ws://{settings.host}:{settings.port}",
            "health_url": "/health",
            "info_url": "/info",
        },
    }
