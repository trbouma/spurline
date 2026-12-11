"""Relay retention policy and bounded, restartable background cleanup."""
import asyncio
import logging
import time

EPHEMERAL_SECONDS = 600
GIFT_WRAP_SECONDS = 30 * 24 * 60 * 60
POLICIES = ((20000, 29999, EPHEMERAL_SECONDS), (1059, 1059, GIFT_WRAP_SECONDS))
logger = logging.getLogger('uvicorn.error.retention')


def policies(gift_wrap_days=30):
    if type(gift_wrap_days) is not int or not 1 <= gift_wrap_days <= 36500:
        raise ValueError('SPURLINE_GIFT_WRAP_RETENTION_DAYS must be an integer from 1 to 36500')
    return ((20000, 29999, EPHEMERAL_SECONDS), (1059, 1059, gift_wrap_days * 86400))


def expired(event, now=None, *, gift_wrap_days=30):
    now = int(time.time()) if now is None else now
    return any(low <= event.kind <= high and event.created_at < now - age
               for low, high, age in policies(gift_wrap_days))


def visibility_sql(prefix, placeholder, now, gift_wrap_days=30):
    """Apply retention before sorting/limiting, not after selecting expired rows."""
    clauses, params = [], []
    for low, high, age in policies(gift_wrap_days):
        clauses.append(f'NOT ({prefix}kind BETWEEN {low} AND {high} AND {prefix}created_at < {placeholder})')
        params.append(now - age)
    return clauses, params


class RetentionWorker:
    def __init__(self, store, interval=60, batch_size=500, *, gift_wrap_days=30):
        policies(gift_wrap_days)
        self.gift_wrap_days = gift_wrap_days
        self.store, self.interval, self.batch_size = store, interval, batch_size
        self.stopping = asyncio.Event()

    async def run(self):
        from .storage import StorageError
        if not callable(getattr(self.store, 'prune_events', None)):
            return
        logger.info('Event retention enabled: ephemeral=600s, kind 1059=%d days', self.gift_wrap_days)
        while not self.stopping.is_set():
            delay = self.interval
            try:
                count = await self.store.prune_events(int(time.time()), self.batch_size)
                if count:
                    logger.info('Event retention deleted %d expired events', count)
                    # Yield between transactions while draining the historical backlog.
                    delay = 1
            except StorageError:
                logger.warning('Event retention batch failed; retrying next interval', exc_info=True)
            try:
                await asyncio.wait_for(self.stopping.wait(), timeout=delay)
            except TimeoutError:
                pass
