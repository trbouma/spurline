from __future__ import annotations

import os
import math
from dataclasses import dataclass, field
from pathlib import Path

from .identity import fips_ipv6_address, service_npub
from stroma.event_algorithms import ALGORITHMS

SERVICE_MANAGEMENT_MODES = {"independent", "mainstay-managed"}


def is_witness_kind(kind):
    # Receipts must never trigger further receipts.
    return type(kind) is int and 0 <= kind <= 65535 and kind != 1418


def _witness_kinds(value, setting='SPURLINE_WITNESS_KINDS'):
    try:
        kinds = tuple(int(part.strip()) for part in value.split(','))
    except ValueError:
        raise ValueError(f'{setting} must be comma-separated integers') from None
    return tuple(sorted(set(kinds)))


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 8080
    database_path: Path = Path("spurline.sqlite3")
    database_url: str | None = field(default=None, repr=False)
    postgres_pool_size: int = 4
    postgres_timeout_seconds: float = 5.0
    postgres_statement_timeout_ms: int = 30000
    statistics_interval_seconds: int = 3600
    statistics_timeout_seconds: int = 60
    gift_wrap_retention_days: int = 30
    verify_signatures: bool = True
    public_url: str | None = None
    protected_kinds: tuple[int, ...] = ()
    service_nsec: str | None = None
    service_management: str = "independent"
    witness_enabled: bool = False
    witness_algorithm: str = "auto"
    witness_kinds: tuple[int, ...] = (1415, 1416)
    witness_clock_file: Path | None = None
    witness_clock_mode: str = "bounded"
    witness_queue_limit: int = 1000
    witness_max_delay_seconds: int = 60
    pq_enabled: bool = False
    pq_liboqs_path: Path | None = None
    pq_witness_key_file: Path | None = None
    max_message_bytes: int = 1048576
    verification_concurrency: int = 4
    verification_queue_limit: int = 64
    verification_wait_seconds: float = 5.0

    def __post_init__(self) -> None:
        from .access import PROTECTABLE_KINDS, relay_url
        if (not isinstance(self.protected_kinds, tuple)
                or any(type(kind) is not int or kind not in PROTECTABLE_KINDS for kind in self.protected_kinds)
                or len(set(self.protected_kinds)) != len(self.protected_kinds)):
            raise ValueError('Only kinds 37375, 37376 and 39991 may be protected; proof kinds are excluded')
        if self.protected_kinds:
            relay_url(self.public_url)
            if not self.verify_signatures:
                raise ValueError('Protected kinds require signature verification')
            if set(self.protected_kinds) & set(self.witness_kinds):
                raise ValueError('Protected kinds cannot be automatically witnessed')
        from .retention import policies
        policies(self.gift_wrap_retention_days)
        if (type(self.statistics_interval_seconds) is not int or self.statistics_interval_seconds < 60
                or type(self.statistics_timeout_seconds) is not int or not 1 <= self.statistics_timeout_seconds <= 3600):
            raise ValueError('Statistics interval must be at least 60 seconds; timeout must be 1..3600 seconds')
        if self.database_url and not self.database_url.startswith(('postgresql://', 'postgres://')):
            raise ValueError('SPURLINE_DATABASE_URL must be a PostgreSQL connection URL')
        if (type(self.postgres_pool_size) is not int or not 1 <= self.postgres_pool_size <= 64
                or not math.isfinite(self.postgres_timeout_seconds) or self.postgres_timeout_seconds <= 0
                or type(self.postgres_statement_timeout_ms) is not int or self.postgres_statement_timeout_ms < 1):
            raise ValueError('PostgreSQL pool size must be 1..64; timeouts must be positive and finite')
        if self.witness_algorithm not in {'auto', 'classical', *ALGORITHMS}:
            raise ValueError('SPURLINE_WITNESS_ALGORITHM must be auto, classical, schnorr, or an exact PQ algorithm name')
        if (not isinstance(self.witness_kinds, tuple) or not self.witness_kinds
                or any(not is_witness_kind(kind) for kind in self.witness_kinds)
                or len(set(self.witness_kinds)) != len(self.witness_kinds)):
            raise ValueError('witness kinds must be unique integers 0..65535, excluding receipt kind 1418')
        if self.witness_algorithm in {'classical', 'schnorr'} and self.pq_witness_key_file:
            raise ValueError('classical witnessing requires SPURLINE_PQ_WITNESS_KEY_FILE to be unset')
        if self.witness_algorithm not in {'auto', 'classical', 'schnorr'} and not self.pq_witness_key_file:
            raise ValueError('explicit PQ witnessing requires SPURLINE_PQ_WITNESS_KEY_FILE')
        if self.pq_enabled and (not self.verify_signatures or not self.pq_liboqs_path):
            raise ValueError("PQ requires signature verification and SPURLINE_PQ_LIBOQS_PATH")
        if self.pq_witness_key_file and (not self.pq_enabled or not self.witness_enabled):
            raise ValueError("PQ witness signing requires PQ and witnessing enabled")
        if self.max_message_bytes < 16384 or self.verification_concurrency < 1:
            raise ValueError("message limit must be >= 16384 and verification concurrency positive")
        if type(self.verification_queue_limit) is not int or self.verification_queue_limit < 0:
            raise ValueError("SPURLINE_VERIFICATION_QUEUE_LIMIT must be a nonnegative integer")
        if not math.isfinite(self.verification_wait_seconds) or self.verification_wait_seconds <= 0:
            raise ValueError("SPURLINE_VERIFICATION_WAIT_SECONDS must be finite and positive")
        if self.witness_clock_mode not in {"bounded", "operational", "system"}:
            raise ValueError("SPURLINE_WITNESS_CLOCK_MODE must be bounded, operational or system")
        if self.witness_enabled and not self.service_nsec:
            raise ValueError("witnessing requires a service key")
        if self.witness_enabled and self.witness_clock_mode != "system" and not self.witness_clock_file:
            raise ValueError("monitored witnessing requires SPURLINE_WITNESS_CLOCK_FILE")
        if self.witness_queue_limit < 1 or self.witness_max_delay_seconds < 1:
            raise ValueError("witness queue and delay limits must be positive")
        if self.service_management not in SERVICE_MANAGEMENT_MODES:
            raise ValueError("unsupported Spurline service management mode")
        if self.service_management == "mainstay-managed" and not self.service_nsec:
            raise ValueError("mainstay-managed Spurline requires SPURLINE_SERVICE_NSEC")
        if self.service_nsec:
            service_npub(self.service_nsec)

    @property
    def witness_receipt_version(self) -> int:
        if self.pq_witness_key_file:
            return 4
        return {"bounded": 1, "operational": 2, "system": 3}[self.witness_clock_mode]

    @property
    def service_npub(self) -> str | None:
        return service_npub(self.service_nsec) if self.service_nsec else None

    @property
    def service_fips_ipv6_address(self) -> str | None:
        return fips_ipv6_address(self.service_npub) if self.service_npub else None

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            protected_kinds=_witness_kinds(os.getenv('SPURLINE_PROTECTED_KINDS', ''), 'SPURLINE_PROTECTED_KINDS')
                if os.getenv('SPURLINE_PROTECTED_KINDS', '').strip() else (),
            database_url=os.getenv('SPURLINE_DATABASE_URL') or None,
            postgres_pool_size=int(os.getenv('SPURLINE_POSTGRES_POOL_SIZE', '4')),
            postgres_timeout_seconds=float(os.getenv('SPURLINE_POSTGRES_TIMEOUT_SECONDS', '5')),
            postgres_statement_timeout_ms=int(os.getenv('SPURLINE_POSTGRES_STATEMENT_TIMEOUT_MS', '30000')),
            statistics_interval_seconds=int(os.getenv('SPURLINE_STATISTICS_INTERVAL_SECONDS', '3600')),
            statistics_timeout_seconds=int(os.getenv('SPURLINE_STATISTICS_TIMEOUT_SECONDS', '60')),
            gift_wrap_retention_days=int(os.getenv('SPURLINE_GIFT_WRAP_RETENTION_DAYS', '30')),
            witness_algorithm=os.getenv('SPURLINE_WITNESS_ALGORITHM') or 'auto',
            witness_kinds=_witness_kinds(os.getenv('SPURLINE_WITNESS_KINDS', '1415,1416')),
            pq_enabled=_env_bool("SPURLINE_PQ_ENABLED", default=False),
            pq_liboqs_path=Path(os.environ["SPURLINE_PQ_LIBOQS_PATH"]) if os.getenv("SPURLINE_PQ_LIBOQS_PATH") else None,
            pq_witness_key_file=Path(os.environ["SPURLINE_PQ_WITNESS_KEY_FILE"]) if os.getenv("SPURLINE_PQ_WITNESS_KEY_FILE") else None,
            max_message_bytes=int(os.getenv("SPURLINE_MAX_MESSAGE_BYTES", "1048576")),
            verification_concurrency=int(os.getenv("SPURLINE_VERIFICATION_CONCURRENCY", "4")),
            verification_queue_limit=int(os.getenv("SPURLINE_VERIFICATION_QUEUE_LIMIT", "64")),
            verification_wait_seconds=float(os.getenv("SPURLINE_VERIFICATION_WAIT_SECONDS", "5")),
            witness_enabled=_env_bool("SPURLINE_WITNESS_ENABLED", default=False),
            witness_clock_mode=os.getenv("SPURLINE_WITNESS_CLOCK_MODE", "bounded"),
            witness_clock_file=Path(os.environ["SPURLINE_WITNESS_CLOCK_FILE"]) if os.getenv("SPURLINE_WITNESS_CLOCK_FILE") else None,
            witness_queue_limit=int(os.getenv("SPURLINE_WITNESS_QUEUE_LIMIT", "1000")),
            witness_max_delay_seconds=int(os.getenv("SPURLINE_WITNESS_MAX_DELAY_SECONDS", "60")),
            host=os.getenv("SPURLINE_HOST", "127.0.0.1"),
            port=int(os.getenv("SPURLINE_PORT", "8080")),
            database_path=Path(os.getenv("SPURLINE_DATABASE", "spurline.sqlite3")),
            verify_signatures=_env_bool("SPURLINE_VERIFY_SIGNATURES", default=True),
            public_url=os.getenv("SPURLINE_PUBLIC_URL") or None,
            service_nsec=os.getenv("SPURLINE_SERVICE_NSEC") or None,
            service_management=os.getenv(
                "SPURLINE_SERVICE_MANAGEMENT", "independent"
            ),
        )


def _env_bool(name: str, *, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.lower() not in {"0", "false", "no", "off"}
