"""Server-rendered public home page for a Spurline relay."""

from __future__ import annotations

from html import escape
from datetime import datetime, timezone
import json
import hashlib
from urllib.parse import urlsplit

from stroma import Keys

from .events import validate_event
from .storage import StorageError
from .pq import PQ_PROFILES
from .receipts import WITNESS_KIND
from .statistics import disclosure_notice


def render_pq(*, verification_enabled=False, public_key=None, algorithm=None,
              issuing=False):
    rows = [('PQ event verification', 'Enabled' if verification_enabled else 'Disabled'),
            ('PQ witness receipt issuance', 'Enabled' if issuing else 'Not issuing')]
    key_details = '<p>No active PQ witness signing key is loaded.</p>'
    if public_key and algorithm:
        fingerprint = hashlib.sha256(bytes.fromhex(public_key)).hexdigest()
        rows.extend([('Signing algorithm', algorithm),
                     ('Signing profile', PQ_PROFILES[algorithm]),
                     ('Public key size', f'{len(public_key) // 2:,} bytes'),
                     ('Public key fingerprint (SHA-256)', fingerprint)])
        key_details = f'''<details class="pq-key"><summary>View full public signing key</summary>
          <p><code>{escape(public_key)}</code></p></details>'''
    details = ''.join(f'<div class="row"><dt>{escape(name)}</dt><dd>{escape(value)}</dd></div>'
                      for name, value in rows)
    return f'''<section class="operator" aria-labelledby="pq-heading">
      <h2 id="pq-heading">Post-quantum capabilities</h2>
      <p>Spurline supports verification of PQ-signed records and issuance of PQ-signed
      witness receipts. These are separate capabilities; their current status is shown below.</p>
      <dl>{details}</dl>{key_details}
      <p class="operator-note">The key above signs kind 1418 witness receipts, not the original records.
      Its fingerprint identifies the public key; it is not a substitute for checking the signed
      witness authorization and policy. Private signing keys are never displayed.</p>
      <a href="v1/witness-authorization">View authorization and signing-key policy</a>
    </section>'''


async def operator_profile(store, npub):
    """Use only the newest locally retained, signed operator metadata event."""
    try:
        public = Keys(pub_k=npub).public_key_hex()
        events = await store.query([{'kinds': [0], 'authors': [public], 'limit': 1}])
        if not events:
            return None
        event = events[0].to_dict()
        validate_event(event, verify_signature=True)
        if event['pubkey'] != public or event['kind'] != 0:
            return None
        data = json.loads(event['content'])
        if not isinstance(data, dict):
            return None
        return {key: data[key][:limit] for key, limit in
                [('display_name', 120), ('name', 120), ('about', 1000), ('picture', 2048), ('website', 2048)]
                if isinstance(data.get(key), str) and data[key].strip()}
    except (ValueError, TypeError, StorageError):
        return None


def safe_profile_url(value):
    try:
        url = urlsplit(value)
        if (url.scheme == 'https' and url.hostname and not url.username and not url.password
                and not any(ord(c) < 33 for c in value) and '\\' not in value):
            return escape(value, quote=True)
    except ValueError:
        pass
    return None


def render_operator(npub, profile):
    profile = profile or {}
    name = escape(profile.get('display_name') or profile.get('name') or 'Relay operator')
    about = escape(profile.get('about', ''))
    picture = safe_profile_url(profile.get('picture', ''))
    website = safe_profile_url(profile.get('website', ''))
    avatar = (f'<img class="operator-avatar" src="{picture}" alt="Operator profile image" '
              'loading="lazy" referrerpolicy="no-referrer">') if picture else ''
    link = f'<a href="{website}" rel="noopener noreferrer">Website</a>' if website else ''
    note = 'Self-published Nostr profile, stored on this relay.' if profile else 'No public profile is stored on this relay.'
    return f'''<section class="operator" aria-labelledby="operator-heading">
      <p class="online">Operator relationship verified</p>
      <h2 id="operator-heading">Operator authorization</h2>
      <div class="operator-person">{avatar}<div><h3>{name}</h3>
      <a href="nostr:{escape(npub)}"><code>{escape(npub)}</code></a>
      <p class="operator-about">{about}</p>{link}</div></div>
      <p class="operator-note">{note} Commissioning establishes the signed service/operator relationship,
      not the operator's real-world identity or separate witness permission. This evidence does not
      establish a formal security assessment, acceptance of residual risk, or Government of Canada
      authority to operate.</p>
      <a href="v1/service-identity">View operator authorization evidence</a>
    </section>'''


def render_witness(status, *, enabled=False, pq_enabled=False, policy_matches=False,
                   configured_kinds=None, signing_algorithm=None, configured_algorithm='auto'):
    status = status or {}
    state = status.get('state', 'not-authorized')
    permitted = state == 'authorized' and status.get('witnessing_permitted') is True
    indefinite = status.get('validity') == 'until-revoked' and status.get('not_after') is None
    label = 'Authorized until revoked' if permitted and indefinite else {
        'authorized': 'Authorized', 'expired': 'Expired', 'revoked': 'Revoked',
        'suspended': 'Suspended', 'pending': 'Awaiting operator approval',
        'not-yet-valid': 'Not yet valid', 'request-expired': 'Request expired',
    }.get(state, 'Not authorized')
    end = status.get('not_after')
    duration = 'Until revoked (no automatic expiry)' if indefinite else 'Not authorized'
    if type(end) is int:
        try:
            duration = datetime.fromtimestamp(end, timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        except (ValueError, OverflowError, OSError):
            duration = 'Invalid expiry'
    pq = 'Disabled'
    if pq_enabled:
        pq = 'Enabled' if enabled and permitted and policy_matches else 'Configured; not issuing'
    policy = status.get('evidence', {}).get('policy', '')
    profiles = [line.removeprefix('Spurline-Receipt-Profile:').strip()
                for line in policy.splitlines() if line.startswith('Spurline-Receipt-Profile:')]
    authorized_profile = (profiles[0] if len(profiles) == 1 else
                          'Classical (Schnorr)' if policy and not profiles else 'Not confirmed')
    rows = [('Authorization', label), ('Grant duration', duration),
            ('Authorized signing profile', authorized_profile),
            ('Automatic witnessing', 'Enabled' if enabled else 'Disabled'),
            ('PQ witnessing', pq),
            ('Policy and signing key', 'Match' if policy_matches else 'Not confirmed'),
            ('Authorized subject kinds', ', '.join(str(k) for k in status.get('subject_kinds', [])) or 'None'),
            ('Witness receipt kind', '1418 (experimental)')]
    if configured_kinds is not None:
        selected = set(configured_kinds)
        authorized = set(status.get('subject_kinds', []))
        eligible = sorted(selected & authorized) if permitted and enabled and policy_matches and signing_algorithm else []
        rows.extend([('Configured subject kinds', ', '.join(map(str, configured_kinds))),
                     ('Configured algorithm', configured_algorithm),
                     ('Loaded signing algorithm', signing_algorithm or 'Not loaded'),
                     ('Authorized but not selected', ', '.join(map(str, sorted(authorized - selected))) or 'None'),
                     ('Selected but not authorized', ', '.join(map(str, sorted(selected - authorized))) or 'None'),
                     ('Effective subject kinds', ', '.join(map(str, eligible)) or 'None'),
                     ('Issuance configuration', 'Ready; per-event safeguards apply' if eligible else 'Not ready')])
    details = ''.join(f'<div class="row"><dt>{escape(name)}</dt><dd>{escape(value)}</dd></div>' for name, value in rows)
    return f'''<section class="operator" aria-labelledby="witness-heading">
      <h2 id="witness-heading">Witness authorization</h2><dl>{details}</dl>
      <p class="operator-note">Operator authorization sets the permitted scope. Local configuration
      selects what this relay uses within that scope. Effective kinds require both, a loaded signer,
      and a matching policy. The configured algorithm selects the signer; auto follows the loaded key.</p>
      <p class="operator-note">Receipts report observation, not approval of a record's contents.
      Clock and issuance safeguards still apply; this status does not guarantee a receipt for every event.</p>
      <a href="v1/witness-authorization">View witness authorization evidence</a></section>'''


def render_homepage(
    *,
    info: dict,
    witness_page: bool = False,
    version: str,
    relay_url: str,
    verify_signatures: bool,
    supported_nips: list[int],
    service_npub: str | None,
    service_fips_ipv6_address: str | None,
    service_management: str,
    service_state: str,
    operator_npub: str | None = None,
    profile: dict | None = None,
    witness_status: dict | None = None,
    witness_enabled: bool = False,
    pq_witness_enabled: bool = False,
    witness_policy_matches: bool = False,
    pq_verification_enabled: bool = False,
    pq_public_key: str | None = None,
    pq_algorithm: str | None = None,
    witness_kinds: tuple[int, ...] | None = None,
    witness_algorithm: str | None = None,
    configured_witness_algorithm: str = 'auto',
    stored_events: int | None = None,
    protected_total: int | None = None,
    statistics_updated: str = 'Awaiting first summary',
    kind_counts: dict[int, int] | None = None,
) -> str:
    """Render a browser-facing relay overview with escaped configuration."""

    values = {
        "version": escape(version),
        "relay_url": escape(relay_url),
        "signature_status": "Enabled" if verify_signatures else "Disabled",
        "supported_nips": escape(", ".join(f"NIP-{nip:02d}" for nip in supported_nips)),
        "service_npub": escape(service_npub or "Not configured"),
        "service_fips_ipv6_address": escape(
            service_fips_ipv6_address or "Not configured"
        ),
        "service_management": escape(service_management),
        "service_state": escape(service_state),
    }

    operator = render_operator(operator_npub, profile) if service_state == 'commissioned' and operator_npub else ''
    witness = render_witness(witness_status, enabled=witness_enabled,
                             pq_enabled=pq_witness_enabled, policy_matches=witness_policy_matches,
                             configured_kinds=witness_kinds, signing_algorithm=witness_algorithm,
                             configured_algorithm=configured_witness_algorithm)
    status = witness_status or {}
    pq = render_pq(verification_enabled=pq_verification_enabled,
                   public_key=pq_public_key, algorithm=pq_algorithm,
                   issuing=bool(pq_public_key and pq_witness_enabled and witness_enabled
                                and witness_policy_matches and status.get('state') == 'authorized'
                                and status.get('witnessing_permitted') is True))
    header = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="description" content="Spurline local-first Nostr relay">
  <meta name="color-scheme" content="light dark">
  <link rel="icon" href="assets/spurline-logo.svg" type="image/svg+xml">
  <title>{'Witness details' if witness_page else 'Relay overview'} | Spurline</title>
  <style>
    :root {{
      color-scheme: light;
      --page: #f4f7fb;
      --surface: #ffffff;
      --surface-soft: #eaf0fb;
      --ink: #101d3c;
      --muted: #59667e;
      --line: #d7deeb;
      --navy: #162a63;
      --blue: #1c65d8;
      --amber: #d99021;
      --green: #237a4b;
      --shadow: 0 18px 45px rgba(22, 42, 99, 0.09);
    }}

    * {{ box-sizing: border-box; }}

    body {{
      margin: 0;
      min-height: 100vh;
      background: var(--page);
      color: var(--ink);
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont,
        "Segoe UI", sans-serif;
      letter-spacing: 0;
    }}

    a {{ color: var(--navy); }}

    .shell {{
      width: min(100% - 2rem, 68rem);
      margin: 0 auto;
      padding: 1.25rem 0 3rem;
    }}

    .topbar {{
      display: flex;
      min-height: 2.75rem;
      align-items: center;
      justify-content: space-between;
      gap: 1rem;
      margin-bottom: 1rem;
    }}

    .brand {{
      display: flex;
      align-items: center;
      gap: 0.7rem;
      color: var(--navy);
      font-size: 0.82rem;
      font-weight: 760;
      text-transform: uppercase;
    }}

    .brand svg {{ width: 2rem; height: 2rem; flex: 0 0 auto; }}

    .online {{
      display: inline-flex;
      align-items: center;
      gap: 0.45rem;
      color: var(--green);
      font-size: 0.82rem;
      font-weight: 720;
    }}

    .online::before {{
      width: 0.55rem;
      height: 0.55rem;
      border-radius: 50%;
      background: var(--green);
      content: "";
      box-shadow: 0 0 0 0.22rem rgba(35, 122, 75, 0.12);
    }}

    .hero {{
      display: grid;
      grid-template-columns: minmax(0, 1.35fr) minmax(17rem, 0.65fr);
      gap: 1.5rem;
      align-items: stretch;
      padding: clamp(1.5rem, 5vw, 3.5rem);
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--surface);
      box-shadow: var(--shadow);
    }}

    .eyebrow {{
      margin: 0 0 0.8rem;
      color: var(--amber);
      font-size: 0.78rem;
      font-weight: 800;
      text-transform: uppercase;
    }}

    h1 {{
      margin: 0;
      color: var(--navy);
      font-size: clamp(3rem, 8vw, 5.4rem);
      line-height: 0.98;
      overflow-wrap: anywhere;
    }}

    .lede {{
      max-width: 39rem;
      margin: 1.2rem 0 1.5rem;
      color: var(--muted);
      font-size: clamp(1rem, 2vw, 1.18rem);
      line-height: 1.65;
    }}

    .relay-address {{
      display: flex;
      max-width: 40rem;
      align-items: center;
      gap: 0.75rem;
      padding: 0.7rem 0.75rem 0.7rem 1rem;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: var(--surface-soft);
    }}

    .relay-address code {{
      min-width: 0;
      flex: 1;
      overflow-wrap: anywhere;
      color: var(--navy);
      font-size: 0.86rem;
    }}

    button {{
      flex: 0 0 auto;
      min-height: 2.35rem;
      padding: 0.55rem 0.8rem;
      border: 0;
      border-radius: 5px;
      background: var(--navy);
      color: #ffffff;
      cursor: pointer;
      font: inherit;
      font-size: 0.78rem;
      font-weight: 720;
    }}

    button:focus-visible, a:focus-visible {{
      outline: 3px solid rgba(217, 144, 33, 0.48);
      outline-offset: 3px;
    }}

    .signal {{
      display: grid;
      min-height: 18rem;
      place-items: center;
      align-content: center;
      gap: 1rem;
      border-left: 1px solid var(--line);
      text-align: center;
    }}

    .signal svg {{ width: min(12rem, 65%); height: auto; }}
    .signal strong {{ display: block; color: var(--navy); font-size: 1.1rem; }}
    .signal span {{ display: block; margin-top: 0.25rem; color: var(--muted); font-size: 0.84rem; }}

    .grid {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 1rem;
      margin-top: 1rem;
    }}

    .panel {{
      padding: 1.35rem;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--surface);
    }}

    .panel h2 {{ margin: 0 0 1rem; color: var(--navy); font-size: 1rem; }}
    dl {{ margin: 0; }}

    .row {{
      display: grid;
      grid-template-columns: minmax(7.5rem, 0.4fr) minmax(0, 1fr);
      gap: 1rem;
      padding: 0.72rem 0;
      border-top: 1px solid var(--line);
    }}

    .row:first-child {{ padding-top: 0; border-top: 0; }}
    dt {{ color: var(--muted); font-size: 0.82rem; }}
    dd {{ margin: 0; overflow-wrap: anywhere; font-size: 0.86rem; font-weight: 650; }}
    .pq-key {{ margin-top: 1rem; min-width: 0; }}
    .pq-key summary {{ cursor: pointer; }}
    .pq-key code {{ overflow-wrap: anywhere; white-space: normal; font-size: 0.8rem; }}

    .features {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 0.7rem;
      margin: 0;
      padding: 0;
      list-style: none;
    }}

    .features li {{
      display: flex;
      align-items: flex-start;
      gap: 0.55rem;
      color: var(--muted);
      font-size: 0.84rem;
      line-height: 1.45;
    }}

    .features li::before {{ color: var(--green); content: "\\2713"; font-weight: 850; }}

    .about {{
      margin-top: 1rem;
      padding: 1.2rem 1.35rem;
      border-left: 0.28rem solid var(--amber);
      background: #fff8ec;
      color: #5f4b29;
      font-size: 0.9rem;
      line-height: 1.6;
    }}

    .links {{
      display: flex;
      flex-wrap: wrap;
      gap: 0.85rem 1.25rem;
      margin-top: 1rem;
      padding: 0 0.2rem;
      font-size: 0.82rem;
    }}

    .links a {{ font-weight: 680; text-decoration-thickness: 1px; }}
    .operator {{ padding: 1.5rem 0; border-bottom: 1px solid var(--line); overflow-wrap: anywhere; }}
    .operator h2 {{ font-size: 1.2rem; margin: 0 0 1rem; }}
    .operator h3 {{ font-size: 1rem; margin: 0 0 0.5rem; }}
    .operator-person {{ display: flex; align-items: flex-start; gap: 1rem; }}
    .operator-person > div {{ min-width: 0; }}
    .operator-avatar {{ width: 4rem; height: 4rem; object-fit: cover; border-radius: 8px; flex: none; }}
    .operator-about {{ white-space: pre-wrap; line-height: 1.5; }}
    .operator-note {{ color: var(--muted); font-size: 0.85rem; line-height: 1.5; }}
    .links .version {{ margin-left: auto; color: var(--muted); }}

    @media (max-width: 47rem) {{
      .shell {{ width: min(100% - 1.2rem, 68rem); }}
      .hero {{ grid-template-columns: 1fr; padding: 1.4rem; }}
      .signal {{ min-height: auto; padding-top: 1.5rem; border-top: 1px solid var(--line); border-left: 0; }}
      .signal svg {{ width: 7rem; }}
      .grid {{ grid-template-columns: 1fr; }}
      .relay-address {{ align-items: stretch; flex-direction: column; }}
      button {{ width: 100%; }}
      .links .version {{ width: 100%; margin-left: 0; }}
    }}

    @media (prefers-color-scheme: dark) {{
      :root {{
        color-scheme: dark;
        --page: #0d1322;
        --surface: #151e34;
        --surface-soft: #1d2945;
        --ink: #eef3ff;
        --muted: #afbdd8;
        --line: #33415e;
        --navy: #94b7ff;
        --amber: #efb756;
        --green: #76c794;
        --shadow: none;
      }}
      .about {{ background: #2a2318; color: #ead5ae; }}
      button {{ background: #94b7ff; color: #101a31; }}
    }}
  </style>
</head>
<body>
  <main class="shell">
    <header class="topbar">
      <div class="brand">
        {_spurline_logo()}
        <span>Spurline relay</span>
      </div>
      <div class="online">Online</div>
    </header>
    <nav class="links" aria-label="Relay dashboard">
      <a href="./">Overview</a><a href="witness">Witness details</a>
      <a href="statistics">Statistics</a><a href="info">Relay information (JSON)</a>
    </nav>"""

    if witness_page:
        receipt = info['automatic_witness']
        def count_row(label, kind):
            count = f'{kind_counts.get(kind, 0):,}' if kind_counts is not None else 'Pending'
            return f'<div class="row"><dt>{label} (kind {int(kind)})</dt><dd>{count}</dd></div>'

        subjects = ''.join(count_row('Subject', kind) for kind in witness_kinds or ())
        return header + f"""<h1>Witness details</h1>{witness}
        <section class="panel"><h2>Stored events by kind</h2><dl>
        {subjects}
        {count_row('Witness receipts', WITNESS_KIND)}
        <div class="row"><dt>Statistics updated</dt><dd>{escape(statistics_updated)}</dd></div>
        </dl><p class="operator-note">Counts include all stored events of these kinds,
        not just records witnessed or receipts issued by this relay.</p></section>
        <section class="panel"><h2>Observation receipts</h2><dl>
        <div class="row"><dt>Clock mode</dt><dd>{escape(receipt['clock_mode'])}</dd></div>
        <div class="row"><dt>Publication</dt><dd>{escape(receipt['publication'])}</dd></div>
        <div class="row"><dt>Receipt version</dt><dd>{int(receipt['receipt_version'])}</dd></div>
        <div class="row"><dt>PQ subject receipt version</dt><dd>{int(receipt['pq_subject_receipt_version'])}</dd></div>
        <div class="row"><dt>Status lookup</dt><dd><code>{escape(receipt['status_url'])}</code></dd></div>
        </dl></section>{pq}</main></body></html>"""

    access = info['spurline_access']
    labels = {37375: 'Acorn private records', 37376: 'Acorn catalog and wallet state',
              39991: 'Synthetic test record'}
    kinds = ''.join(f"<li><strong>{int(rule['kind'])}</strong> · {labels.get(rule['kind'], 'Record')}"
                    f" — read: {escape(rule['read'])}; authentication: {escape(rule['authentication'])}</li>"
                    for rule in access['protected_kinds'])
    limits = info['limitation']
    return header + f"""

    <section class="hero">
      <div>
        <p class="eyebrow">Local-first Nostr infrastructure</p>
        <h1>Spurline</h1>
        <p class="lede">
          A lightweight relay that keeps important events close while remaining
          connected to the wider Nostr network.
        </p>
        <div class="relay-address">
          <code id="relay-url">{values['relay_url']}</code>
          <button id="copy-relay" type="button" aria-label="Copy relay URL">
            Copy relay URL
          </button>
        </div>
      </div>
      <div class="signal" aria-label="Relay identity">
        {_spurline_logo()}
        <div>
          <strong>Nostr relay</strong>
          <span>WebSocket event service</span>
        </div>
      </div>
    </section>

    <div class="grid">
      <section class="panel">
        <h2>Relay details</h2>
        <dl>
          <div class="row"><dt>Status</dt><dd>Online</dd></div>
          <div class="row"><dt>Protocol</dt><dd>Nostr over WebSockets</dd></div>
          <div class="row"><dt>Stored events{' (public kinds)' if len(access['protected_kinds']) == 1 else ''}</dt><dd>{format(stored_events, ',') if stored_events is not None else 'Unavailable'}</dd></div>
          {f'<div class="row"><dt>Protected events (combined)</dt><dd>{protected_total:,}</dd></div>' if protected_total is not None else ''}
          <div class="row"><dt>Statistics updated</dt><dd>{escape(statistics_updated)}</dd></div>
          <div class="row"><dt>Supported NIPs</dt><dd>{values['supported_nips']}</dd></div>
          <div class="row"><dt>Signatures</dt><dd>{values['signature_status']}</dd></div>
          <div class="row"><dt>Service identity</dt><dd><code>{values['service_npub']}</code></dd></div>
          <div class="row"><dt>FIPS IPv6 address</dt><dd><code>{values['service_fips_ipv6_address']}</code></dd></div>
          <div class="row"><dt>Management</dt><dd>{values['service_management']}</dd></div>
          <div class="row"><dt>Identity state</dt><dd>{values['service_state']}</dd></div>
        </dl>
      </section>

      <section class="panel">
        <h2>Access and protected kinds</h2>
        <dl>
          <div class="row"><dt>Protected reads</dt><dd>{escape(access['enforcement'])}</dd></div>
          <div class="row"><dt>Challenge on connect</dt><dd>{'Yes' if access['challenge_on_connect'] else 'No'}</dd></div>
          <div class="row"><dt>Relay-wide authentication required</dt><dd>{'Yes' if limits['auth_required'] else 'No'}</dd></div>
          <div class="row"><dt>Payment required</dt><dd>{'Yes' if limits['payment_required'] else 'No'}</dd></div>
          <div class="row"><dt>Restricted writes</dt><dd>{'Yes' if limits['restricted_writes'] else 'No'}</dd></div>
        </dl>
        <h3>Protected event kinds</h3>
        {('<p>The numbers below are kind IDs, not event counts. ' + disclosure_notice(len(access['protected_kinds'])) + ' Only the authenticated author can read their events through this relay.</p><ul>' + kinds + '</ul>') if kinds else '<p>No kinds are protected on this relay.</p>'}
      </section>
    </div>
    {operator}
    <section class="panel"><h2>Witness and signature capabilities</h2><dl>
      <div class="row"><dt>Automatic witnessing</dt><dd>{'Enabled' if witness_enabled else 'Disabled'}</dd></div>
      <div class="row"><dt>Witness authorization</dt><dd>{escape(status.get('state', 'not-authorized'))}</dd></div>
      <div class="row"><dt>PQ event verification</dt><dd>{'Enabled' if pq_verification_enabled else 'Disabled'}</dd></div>
    </dl><a href="witness">View witness scope, receipt settings and public signing key</a></section>

    <aside class="about">
      Spurline is local-first, not local-only. It gives individuals,
      applications and communities a durable nearby relay while standard Nostr
      events preserve interoperability with other relays and future mesh
      synchronization.
    </aside>

    <nav class="links" aria-label="Relay resources">
      <a href="info">Relay information</a>
      <a href="health">Health</a>
      <a href="statistics">Statistics</a>
      <a href="https://trbouma.github.io/spurline/">Docs</a>
      <span class="version">Spurline {values['version']}</span>
    </nav>
  </main>
  <script>
    const button = document.getElementById("copy-relay");
    button.addEventListener("click", async () => {{
      try {{
        const relayUrl = document.getElementById("relay-url").textContent;
        await navigator.clipboard.writeText(relayUrl);
        button.textContent = "Copied";
      }} catch (_error) {{
        button.textContent = "Select URL to copy";
      }}
      window.setTimeout(() => {{ button.textContent = "Copy relay URL"; }}, 1800);
    }});
  </script>
</body>
</html>"""


def _spurline_logo() -> str:
    return """<svg viewBox="0 0 512 512" role="img" aria-label="Spurline">
      <defs>
        <linearGradient id="spur-body" x1="92" y1="70" x2="374" y2="430" gradientUnits="userSpaceOnUse">
          <stop offset="0" stop-color="#162a63"/><stop offset="1" stop-color="#07112e"/>
        </linearGradient>
        <linearGradient id="spur-blue" x1="218" y1="108" x2="404" y2="206" gradientUnits="userSpaceOnUse">
          <stop offset="0" stop-color="#1c65d8"/><stop offset="1" stop-color="#0f3c94"/>
        </linearGradient>
      </defs>
      <path fill="url(#spur-body)" d="M96 132c0-42 34-76 76-76h110c14 0 26 12 26 26v30c0 14-12 26-26 26H172c-22 0-40 18-40 40v54c0 22 18 40 40 40h172c42 0 76 34 76 76v82c0 14-12 26-26 26h-36c-14 0-26-12-26-26v-72c0-12-10-22-22-22H172c-42 0-76-34-76-76z"/>
      <path fill="url(#spur-body)" d="M96 354c0-14 12-26 26-26h110c14 0 26 12 26 26v48c0 14-12 26-26 26H122c-14 0-26-12-26-26z"/>
      <path fill="url(#spur-blue)" d="M210 142c0-14 12-26 26-26h128v-34c0-14 12-26 26-26h36c14 0 26 12 26 26v126c0 14-12 26-26 26H236c-14 0-26-12-26-26z"/>
      <rect x="292" y="342" width="68" height="86" rx="16" fill="#d99021"/>
    </svg>"""
