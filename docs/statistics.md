# Relay statistics

The relay home page links to `/statistics`. Its pie chart shows the eight most
frequent event kinds, grouping remaining kinds as **Other**. The accompanying
table lists every stored kind, its count and percentage. The home-page total and
chart use the same saved summary, with a UTC collection timestamp.

The [witness page](relay-api.md) at `/witness` uses that summary for each
subject kind in `SPURLINE_WITNESS_KINDS` (default `1415,1416`) and receipt
kind 1418. A count is pending until the first summary, then zero if no events
of that kind were stored. These totals describe storage, not witness coverage
or the number of receipts issued by this particular relay.

These are retained records, including replacement history, deletion-hidden events
and witness receipts. They are not current traffic, unique users, visible query
results or witness-job counts. Counts are exact for the collection snapshot, not
live; events published afterwards appear in a later summary.

[Retention cleanup](event-retention.md) removes ephemeral events older than ten
minutes and kind-1059 gift wraps beyond the configured window (thirty days by
default). Those removals appear in
the next summary, not immediately. A cleanup backlog may temporarily contribute
expired records to the stored-event count even though replay excludes them.

## Configuration

```dotenv
# Hourly (default). Use 86400 for daily.
SPURLINE_STATISTICS_INTERVAL_SECONDS=3600
# Maximum PostgreSQL statement / SQLite scan time, in seconds.
SPURLINE_STATISTICS_TIMEOUT_SECONDS=60
```

The interval must be at least 60 seconds; timeout must be 1..3600 seconds.
Compose passes these values to the relay. Changing them requires recreating the
relay container. No external cron job or separate scheduler service is needed.

## Refresh lifecycle

At startup a background worker loads the persisted summary. If missing or due,
it groups events by kind and atomically saves the new summary. Startup does not
wait for aggregation, and page requests never initiate it. Before the first
summary is ready, the page shows an unavailable state, not a false zero.
Fresh saved results survive restarts; restarting does not force another scan.

Only one PostgreSQL refresh runs at a time across cooperating processes. The
worker waits for each refresh before scheduling another. PostgreSQL uses a
nonblocking advisory lock; another worker holding it causes the refresh to skip.
The single-relay-process deployment restriction still applies to subscriptions.

If a query times out or the database is unavailable, the old summary is retained
and retried after the configured interval. Overdue results are labeled on the
statistics page. Shutdown waits for in-flight database work before closing the
store, so a refresh can extend shutdown up to its timeout plus connection waits.
PostgreSQL pool acquisition retains its configured timeout. SQLite's existing
connection lock means aggregation can temporarily delay publications.

## Cost and monitoring

The grouped query scans events or an appropriate index. It consumes database CPU
and I/O even though visitor requests are inexpensive. PostgreSQL applies the
statistics timeout locally to this transaction, without changing publication
timeouts. SQLite uses a VM progress deadline. Neither path adds an event index
or rewrites signed events. Schema initialization adds only a small summary table.

Inspect relay logs for `Statistics refresh finished` and `Statistics refresh
unavailable`. Measure actual runtime before increasing the timeout. Daily refresh
is reasonable if hourly work causes noticeable contention. These aggregates do
not replace backup verification, load testing or operational monitoring.
