"""Submit [CONTRIBUTION REVIEW EVENT] to Edgar.

Browser equivalent: dapp.truesight.me/report_contribution.html review view
(the Review Queue tab).

A review event finalises ONE row of the contribution review queue::

    [CONTRIBUTION REVIEW EVENT]
    - Action: Approve
    - Scoring Hash Key: <key>
    - TDGs Issued: <amount>
    - Contributor Name: <roster name>
    --------
    My Digital Signature: <base64 SPKI public key>
    Request Transaction ID: <base64 RSASSA-PKCS1-v1_5 / SHA-256 signature>

Edgar verifies Sentinel/governor authority, rejects unknown contributor names
(422) and then appends to the Telegram Chat Logs intake ledger, where the GAS
write-back flips the Scored Chatlogs row.

Run::

    python -m truesight_dao_client.modules.report_contribution_review --help
    # or: truesight-dao-report-contribution-review --help
"""

from __future__ import annotations

import argparse
import json
import sys

import requests

from ..edgar_client import DEFAULT_EDGAR_BASE, EdgarClient

EVENT_NAME = "CONTRIBUTION REVIEW EVENT"
VALID_ACTIONS = ("Approve", "Reject", "Skip")
REVIEW_ENDPOINT = "/dao/submit_contribution_review"


def _require_action(action: str) -> str:
    for candidate in VALID_ACTIONS:
        if action.strip().lower() == candidate.lower():
            return candidate
    raise ValueError(
        f"Invalid action {action!r}. Must be one of: {', '.join(VALID_ACTIONS)}."
    )


def build_attributes(
    action: str,
    scoring_hash_key: str,
    tdgs_issued: str | None = None,
    contributor_name: str | None = None,
    rejection_reason: str | None = None,
) -> list[tuple[str, str]]:
    """Build the canonical attribute list for a review event.

    Validation mirrors the server's own checks so an invalid event fails
    locally instead of burning a round-trip:

    * ``Approve`` requires ``TDGs Issued`` and (per the scoring plan) the
      resolved ``Contributor Name`` -- that name decides who receives the TDG.
    * ``Reject`` requires a one-line ``Rejection Reason``.
    * ``Skip`` carries no extra fields.
    """
    action = _require_action(action)
    if not (scoring_hash_key or "").strip():
        raise ValueError("scoring_hash_key is required.")

    attrs: list[tuple[str, str]] = [
        ("Action", action),
        ("Scoring Hash Key", scoring_hash_key.strip()),
    ]

    if action == "Approve":
        if tdgs_issued is None or str(tdgs_issued).strip() == "":
            raise ValueError("Approve requires tdgs_issued.")
        try:
            amount = float(str(tdgs_issued).strip())
        except ValueError:
            raise ValueError(
                f"tdgs_issued must be numeric, got {tdgs_issued!r}."
            ) from None
        if amount <= 0:
            raise ValueError(
                "Approve requires a positive tdgs_issued; a provisioned amount of 0 "
                "must be Skipped instead (nothing to transfer)."
            )
        if not (contributor_name or "").strip():
            raise ValueError(
                "Approve requires contributor_name -- it is written to Scored Chatlogs "
                "Col A and decides who receives the TDG. Never submit an approval "
                "without it."
            )
        attrs.append(("TDGs Issued", f"{amount:.2f}"))
        attrs.append(("Contributor Name", contributor_name.strip()))
    elif action == "Reject":
        if not (rejection_reason or "").strip():
            raise ValueError("Reject requires rejection_reason.")
        attrs.append(("Rejection Reason", rejection_reason.strip()))

    return attrs


def submit_review(
    client: EdgarClient,
    attrs: list[tuple[str, str]],
    base_url: str = DEFAULT_EDGAR_BASE,
    timeout: float = 30.0,
) -> requests.Response:
    """Sign ``attrs`` as a review event and POST it to Edgar."""
    _, _, share_text = client.sign(EVENT_NAME, attrs)
    return client.session.post(
        f"{base_url}{REVIEW_ENDPOINT}",
        files={"text": (None, share_text)},
        timeout=timeout,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Submit a [CONTRIBUTION REVIEW EVENT] to Edgar "
            "(one row of the contribution review queue)."
        ),
    )
    parser.add_argument("action", help="Approve | Reject | Skip")
    parser.add_argument(
        "--scoring-hash-key", required=True, help="The row's Scoring Hash Key."
    )
    parser.add_argument(
        "--tdgs-issued", default=None, help="TDG to issue (Approve only)."
    )
    parser.add_argument(
        "--contributor-name",
        default=None,
        help="Resolved roster contributor name (required for Approve).",
    )
    parser.add_argument(
        "--rejection-reason", default=None, help="One-line reason (Reject only)."
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_EDGAR_BASE,
        help=f"Edgar base URL (default {DEFAULT_EDGAR_BASE}). Use the beta URL to rehearse.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the signed event without submitting it.",
    )
    parser.add_argument(
        "--json", action="store_true", help="Emit machine-readable output."
    )
    args = parser.parse_args(argv)

    try:
        attrs = build_attributes(
            action=args.action,
            scoring_hash_key=args.scoring_hash_key,
            tdgs_issued=args.tdgs_issued,
            contributor_name=args.contributor_name,
            rejection_reason=args.rejection_reason,
        )
    except ValueError as exc:
        print(f"[report-contribution-review] {exc}", file=sys.stderr)
        return 2

    client = EdgarClient.from_env()
    _, _, share_text = client.sign(EVENT_NAME, attrs)

    if args.dry_run:
        if args.json:
            print(
                json.dumps(
                    {"status": "dry_run", "attributes": attrs, "text": share_text},
                    indent=2,
                )
            )
        else:
            print(share_text)
        return 0

    resp = client.session.post(
        f"{args.base_url}{REVIEW_ENDPOINT}",
        files={"text": (None, share_text)},
        timeout=30.0,
    )
    try:
        body = resp.json()
    except ValueError:
        body = {"status": "error", "error": resp.text[:500]}

    if args.json:
        print(json.dumps({"http_status": resp.status_code, "response": body}, indent=2))
    else:
        print(
            f"[report-contribution-review] HTTP {resp.status_code}: {json.dumps(body)}"
        )

    return 0 if resp.status_code == 200 and body.get("status") == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
