"""Saved aggregate statistics; never scan events on an HTTP request."""
import asyncio
from datetime import datetime, timezone
from html import escape
import logging
import time

from .storage import StorageError

logger = logging.getLogger(__name__)


def make_snapshot(collected, counts):
    return {'collected_at': collected, 'total': sum(n for _, n in counts),
            'kinds': [{'kind': kind, 'count': n} for kind, n in counts]}


def is_due(snapshot, interval):
    return time.time() - snapshot['collected_at'] >= interval


def public_snapshot(snapshot, protected_kinds):
    """Strip protected rows; release a combined count only for multiple kinds."""
    if not snapshot or not protected_kinds:
        return snapshot
    result = make_snapshot(snapshot['collected_at'],
                         [(row['kind'], row['count']) for row in snapshot['kinds']
                          if row['kind'] not in protected_kinds])
    if len(set(protected_kinds)) >= 2:
        result['protected_total'] = snapshot['total'] - result['total']
        result['total'] = snapshot['total']
    return result


def disclosure_notice(protected_count):
    if protected_count == 1:
        return 'Only public kinds are counted. An overall total would reveal the count for the single protected kind.'
    if protected_count > 1:
        return 'Protected events are included in the overall total but are not broken down by kind.'
    return 'All retained events, including replacement history, deletion-hidden records and witness receipts.'


def updated_label(snapshot):
    if not snapshot:
        return 'Awaiting first summary'
    return datetime.fromtimestamp(snapshot['collected_at'], timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')


class StatisticsWorker:
    def __init__(self, store, interval, timeout):
        self.store, self.interval, self.timeout = store, interval, timeout
        self.snapshot = None
        self.stopping = asyncio.Event()

    async def run(self):
        if not callable(getattr(self.store, 'read_statistics', None)):
            return
        while not self.stopping.is_set():
            delay = self.interval
            try:
                self.snapshot = await self.store.read_statistics()
                if not self.snapshot or is_due(self.snapshot, self.interval):
                    started = time.monotonic()
                    await self.store.refresh_statistics(self.interval, self.timeout)
                    self.snapshot = await self.store.read_statistics()
                    logger.info('Statistics refresh finished in %.2fs', time.monotonic() - started)
                if self.snapshot:
                    delay = max(60, self.interval - (time.time() - self.snapshot['collected_at']))
            except StorageError:
                logger.warning('Statistics refresh unavailable; retaining the last summary')
            try:
                await asyncio.wait_for(self.stopping.wait(), timeout=delay)
            except TimeoutError:
                pass


def render_statistics(snapshot, interval, *, protected_count=0):
    from .homepage import _spurline_logo
    colors = ['#2864c5', '#b34a32', '#27816e', '#9366ae', '#b08019', '#428dba', '#a64578', '#637529', '#737373']
    total = snapshot['total'] if snapshot else None
    counts = snapshot['kinds'] if snapshot else []
    chart_rows = [(str(r['kind']), r['count']) for r in counts[:8]]
    if len(counts) > 8:
        chart_rows.append(('Other', sum(r['count'] for r in counts[8:])))
    combined = snapshot.get('protected_total') if snapshot else None
    if combined:
        chart_rows.append(('Protected events (combined)', combined))
    segments, legend, start = [], [], 0
    for index, (kind, count) in enumerate(chart_rows):
        end = start + count / total * 100 if total else start
        color = colors[index % len(colors)] if kind != 'Protected events (combined)' else '#596271'
        segments.append(f'{color} {start:.8f}% {end:.8f}%')
        legend.append(f'<li><span class="swatch" style="background:{color}"></span>'
                      f'{"Kind " if kind.isdigit() else ""}{kind}: {count:,} ({count / total:.2%})</li>')
        start = end
    chart = (f'<div class="pie" role="img" aria-label="Stored events by kind; values in adjacent legend and table" '
             f'style="background:conic-gradient({",".join(segments)})"></div>') if total else '<p>No stored events.</p>' if snapshot else '<p>Statistics are not available yet.</p>'
    rows = ''.join(f'<tr><th scope="row">{r["kind"]}</th><td>{r["count"]:,}</td><td>{r["count"]/total:.2%}</td></tr>' for r in counts)
    if combined is not None:
        rows += f'<tr><th scope="row">Protected events (combined)</th><td>{combined:,}</td><td>{combined / total if total else 0:.2%}</td></tr>'
    stale = bool(snapshot and is_due(snapshot, interval))
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Statistics | Spurline</title><link rel="icon" href="/assets/spurline-logo.svg">
<style>
* {{box-sizing:border-box;letter-spacing:0}} body {{margin:0;font:16px/1.6 system-ui,sans-serif;background:#f5f7fa;color:#182329}}
main {{max-width:1050px;margin:auto;padding:24px}} header {{display:flex;align-items:center;gap:14px;flex-wrap:wrap;border-bottom:1px solid #ccd3dc;padding-bottom:16px}}
header svg {{width:40px;height:40px}} a {{color:#225cb0}} header a {{margin-left:auto}} h1 {{font-size:30px;line-height:1.2;margin-bottom:8px}} h2 {{font-size:21px}}
.summary {{margin:24px 0}} .total {{font-size:32px;font-weight:700}} .muted {{color:#52636c}} .distribution {{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:32px;align-items:center;padding:24px 0;border-block:1px solid #ccd3dc}}
.pie {{width:100%;max-width:320px;aspect-ratio:1;border-radius:50%;margin:auto}} ul {{list-style:none;padding:0}} li {{display:flex;align-items:baseline;gap:10px;margin:8px 0;overflow-wrap:anywhere}}
.swatch {{display:inline-block;flex:0 0 12px;width:12px;height:12px}} table {{width:100%;border-collapse:collapse}} th,td {{text-align:right;padding:10px;border-bottom:1px solid #ccd3dc;font-variant-numeric:tabular-nums}} th:first-child {{text-align:left}} .table-scroll {{overflow-x:auto}}
@media(max-width:600px) {{main {{padding:18px}} .distribution {{grid-template-columns:minmax(0,1fr);gap:12px}} h1 {{font-size:26px}} .pie {{max-width:260px}}}}
@media(prefers-color-scheme:dark) {{body {{background:#171c20;color:#edf2f4}} .muted {{color:#aebbc3}} a {{color:#95bcff}}}}
</style></head><body><main>
<header>{_spurline_logo()}<strong>Spurline relay</strong><a href="/">Relay home</a></header>
<h1>Event statistics</h1><p class="muted">{disclosure_notice(protected_count)}</p>
<section class="summary"><div>{'Stored events (public kinds)' if protected_count == 1 else 'Total stored events'}</div><div class="total">{format(total, ',') if total is not None else 'Unavailable'}</div>
<div>Last updated: {escape(updated_label(snapshot))}</div>
<div class="muted">Refresh interval: {interval // 60:,} minutes.{' Summary is overdue; showing the last saved results.' if stale else ''}</div></section>
<section><h2>Distribution by kind</h2><div class="distribution">{chart}<ul>{''.join(legend)}</ul></div></section>
<section><h2>Public kinds{' and protected aggregate' if protected_count > 1 else ''}</h2><div class="table-scroll"><table><thead><tr><th scope="col">Kind or group</th><th scope="col">Events</th><th scope="col">Share</th></tr></thead><tbody>{rows}</tbody></table></div></section>
</main></body></html>'''
