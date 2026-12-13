"""Experimental observation receipt wire checks, not witness trust evaluation.

Signing and automatic issuance are implemented separately in automatic_witness.
"""

from __future__ import annotations

import hashlib
import json

from .commissioning import CommissioningError, canonical_json
from .events import validate_event
from .pq import CLASSICAL_PROFILE, event_profile, policy_allows_key
from stroma.event_algorithms import select_algorithm
from .config import is_witness_kind
from .namespaces import author_reference, normalized_tag

WITNESS_KIND = 1418  # Experimental local allocation, not a registered NIP.
RECEIPT_SCHEMA = "org.spurline.observation-receipt"
RECEIPT_MARKER = "spurline-observation-receipt-v1"
SUBJECT_PROFILE = "nostr-schnorr-secp256k1-v1"
DOMAIN = b"spurline.observed-signed-event.v1\x00"
MAX_SAFE_INTEGER = 2**53 - 1


def signed_event_digest(subject, *, pq_backend=None):
    """Commit to a verified event ID AND its exact classical or PQ signature."""
    validate_event(subject, verify_signature=True, pq_backend=pq_backend)
    for name in ("kind", "created_at"):
        value = subject[name]
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= MAX_SAFE_INTEGER:
            raise CommissioningError("subject kind and time must be nonnegative integers")
    return hashlib.sha256(DOMAIN + bytes.fromhex(subject["id"]) + bytes.fromhex(subject["sig"])).hexdigest()


def receipt_tags(subject, version=1, algorithm='ML-DSA-44'):
    if type(version) is not int or version not in (1, 2, 3, 4, 5):
        raise CommissioningError("unsupported receipt version")
    author = author_reference(select_algorithm(subject['pubkey'], subject['tags']), subject['pubkey'])
    tags = [["e", subject["id"]], ["p", author],
            ["k", str(subject["kind"])], ["t", f"spurline-observation-receipt-v{version}"]]
    if version == 4:
        tags.append(['alg', algorithm])
    return tags


def verify_receipt(receipt, subject, *, pq_backend=None):
    """Return a structurally/cryptographically valid body; does NOT accept its time.

    Callers must separately validate commissioning, complete lifecycle evidence,
    policy, time bounds and their recognition of the commissioning authority.
    """
    validate_event(receipt, verify_signature=True, pq_backend=pq_backend)
    digest = signed_event_digest(subject, pq_backend=pq_backend)
    if not isinstance(receipt["kind"], int) or isinstance(receipt["kind"], bool) or receipt["kind"] != WITNESS_KIND:
        raise CommissioningError("unsupported receipt kind")
    if not is_witness_kind(subject["kind"]):
        raise CommissioningError("unsupported receipt subject kind")
    try:
        body = json.loads(receipt["content"])
    except (TypeError, ValueError) as exc:
        raise CommissioningError("invalid receipt JSON") from exc
    fields = {"schema", "schema_version", "subject_profile", "event_id", "signed_event_digest",
              "observed_at_ms", "issued_at_ms", "clock_uncertainty_ms", "validation",
              "observation_mode", "witness_policy_digest", "authorization_event_id"}
    if not isinstance(body, dict):
        raise CommissioningError("receipt body must be an object")
    version = body.get("schema_version")
    if type(version) is not int or version not in (1, 2, 3, 4, 5):
        raise CommissioningError("unsupported receipt version")
    if version in (2, 3):
        fields |= {"clock_accuracy", "clock_basis"}
    if version in (4, 5):
        fields |= {"receipt_profile", "witness_service_pubkey", "clock_mode"}
        if ((version == 4 and event_profile(receipt) == CLASSICAL_PROFILE) or body.get("receipt_profile") != event_profile(receipt)
                or body.get("clock_mode") not in ("bounded", "operational", "system")):
            raise CommissioningError("receipt signing profile or explicit clock mode is invalid")
        public = body.get("witness_service_pubkey")
        if not isinstance(public, str) or len(public) != 64 or any(c not in '0123456789abcdef' for c in public):
            raise CommissioningError("invalid classical service binding")
        if version == 5 and (event_profile(receipt) != CLASSICAL_PROFILE or public != receipt['pubkey']):
            raise CommissioningError('v5 requires the classical service signer')
    elif event_profile(receipt) != CLASSICAL_PROFILE or event_profile(subject) != CLASSICAL_PROFILE:
        raise CommissioningError("PQ subjects require version 4 or 5; PQ receipts require version 4")
    if set(body) != fields or canonical_json(body) != receipt["content"]:
        raise CommissioningError("receipt fields or canonical encoding do not match profile")
    if (body["schema"] != RECEIPT_SCHEMA or type(body["schema_version"]) is not int
            or body["subject_profile"] != event_profile(subject)
            or body["validation"] != "event-id-and-signature"
            or body["observation_mode"] not in ("live", "backfill")):
        raise CommissioningError("unsupported receipt profile")
    for name in ("observed_at_ms", "issued_at_ms"):
        if type(body[name]) is not int or not 0 <= body[name] <= MAX_SAFE_INTEGER:
            raise CommissioningError("receipt times must be nonnegative safe integers")
    uncertainty = body['clock_uncertainty_ms']
    if version == 1 or (version in (4, 5) and body['clock_mode'] == 'bounded'):
        if type(uncertainty) is not int or not 0 <= uncertainty <= MAX_SAFE_INTEGER:
            raise CommissioningError("v1 requires a numeric clock uncertainty")
        if body['observed_at_ms'] + uncertainty > MAX_SAFE_INTEGER:
            raise CommissioningError("inconsistent receipt times")
    elif version in (4, 5):
        if uncertainty is not None:
            raise CommissioningError("operational/system receipts require unspecified clock uncertainty")
    elif (uncertainty is not None or body['clock_accuracy'] != 'unspecified'
          or body['clock_basis'] != ('system-clock' if version == 3 else 'ntp-synchronized-system-clock')):
        raise CommissioningError("receipt requires explicit unspecified accuracy and matching clock basis")
    if (body["observed_at_ms"] > body["issued_at_ms"]
            or not isinstance(receipt["created_at"], int) or isinstance(receipt["created_at"], bool)
            or receipt["created_at"] != body["issued_at_ms"] // 1000):
        raise CommissioningError("inconsistent receipt times")
    for name in ("witness_policy_digest", "authorization_event_id"):
        value = body[name]
        if not isinstance(value, str) or len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value):
            raise CommissioningError("invalid receipt evidence reference")
    algorithm = select_algorithm(receipt['pubkey'], receipt['tags'])
    expected_tags = receipt_tags(subject, version, algorithm)
    # Compare the permitted bare ML-DSA-44 reference alias without changing
    # signed bytes. New receipts always emit qualified PQ references.
    comparable_tags = [[tag[0], normalized_tag('p', tag[1]), *tag[2:]]
                       if len(tag) >= 2 and tag[0] == 'p' else tag for tag in receipt['tags']]
    if (body["event_id"] != subject["id"] or body["signed_event_digest"] != digest
            or comparable_tags != expected_tags):
        raise CommissioningError("receipt does not bind this exact signed subject")
    return body


def verify_pq_policy_binding(receipt, subject, *, policy, service_pubkey, pq_backend):
    """Check key/policy linkage AFTER the caller verifies the authorization chain.

    This helper does not establish the authority of the supplied service key.
    """
    body = verify_receipt(receipt, subject, pq_backend=pq_backend)
    if (body['schema_version'] != 4 or body['witness_service_pubkey'] != service_pubkey
            or hashlib.sha256(policy.encode('utf-8')).hexdigest() != body['witness_policy_digest']
            or not policy_allows_key(policy, receipt['pubkey'], select_algorithm(receipt['pubkey'], receipt['tags']))):
        raise CommissioningError('PQ receipt is not bound to this approved policy and service')
    return body
