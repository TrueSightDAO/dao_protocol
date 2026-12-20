# Native Flow Access Audit (KAN-281 PR 4)

**Status:** evidence gathered 2026-12-21 (pre-flight for KAN-282..KAN-300).
**GATE:** Gary grants any missing sheet shares listed in §5.

Every native flow reads and writes Google Sheets through a **service account (SA)**. A flow that
works on a developer machine can still 403 on the Edgar host, because the SA that can see a tab is
not necessarily an SA the host holds credentials for. This document is the inventory of that gap,
taken by probing the real ledgers — not by reading code.

---

## 1. Credentials actually present on the Edgar host

`ls /home/ubuntu/dao_protocol/config/google/` on `dao_protocol` returns exactly four files:

| File | Identity | Role |
|---|---|---|
| `cypher_defense_gdrive_key.json` | `cypher_defense` | **default Sheets client** — holds the Main Ledger |
| `agroverse_qr_code_gdrive_key.json` | `agroverse_qr_code_manager` | the **Agroverse QR codes** tab |
| `edgar_dapp_listener_key.json` | `edgar_dapp_listener` | Edgar ingest side |
| `admin_gmail_token.json` | — | Gmail OAuth token, **not** a Sheets identity |

The autopilot box can reach **six** SAs: `cypher_defense` (default), `tdg_scoring`, `upc_barcode`,
`edgar_dapp_listener`, `agroverse_qr_code_manager`, `agroverse_market_research`.

> **Trap to watch.** `tdg_scoring`, `upc_barcode` and `agroverse_market_research` are **not on
the Edgar host**. A native flow whose target tab is only shared with one of those will read fine
from the autopilot box and **403 at runtime on Edgar**. "It works for me" is not evidence of
access. Every flow ticket must name the SA it needs and that SA must be one of the four above,
or a new key must be deployed.

---

## 2. Ledger resolution: one share does not cover the family

Every ledger is resolved through the **`Shipment Ledger Listing`** tab of the Main Ledger
(`1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU`), column 27 **`Resolved URL`**.

Each resolved URL points at **that ledger's own spreadsheet**. `AGL4` is not a tab in the Main
Ledger; it is a different file with a different ID. So **a share on the Main Ledger is not a share
on the AGL family** — access has to be verified ledger by ledger, which is what §3 does.

---

## 3. Access probe — all 20 ledger rows

Probed with `cypher_defense` (the default client) reading `A1:B1` on each resolved spreadsheet:

| Ledger | Updated | Resolved spreadsheet | Probe result |
|---|---|---|---|
| AGL1 | 7/16/2025 | `1iCUDf0ZmWCD5KjzmNVKWEOyBR8JpvfjBIgPok4EMios` | OK — `batch #1 - transactions` |
| AGL2 | 7/16/2025 | `1DTTTly1VEGoXc4XGa3F9z1ul1_1Pd9kwer81qhy07n8` | OK — `balance` |
| AGL3 | 7/16/2025 | `1ji-p9z6fMhb0A30lsW2r0hryzJGsDRBgM3vRnn9tCiU` | OK — `Inventory planning` |
| AGL4 | 7/16/2025 | `1Uo5p3nzWsD6HIw98tCiNYSBmSjXeGkdmopsXpket1Mc` | OK |
| AGL5 | 7/16/2025 | `1OlKC7XZHXdZ83vAie6CJn4h3mY1CdW07Tkh2vCL_YO4` | OK — `Balance` |
| AGL6 | 7/16/2025 | `186vHg-baSaT9BlueDYMB58Cq6HIETgf3hu1GaOGAJvE` | OK — `Balance` |
| AGL7 | 7/16/2025 | `1gJKOXf2qE2LwqtxjS-_1KerrKer20Zi1GTppZpB5n1k` | OK — `Unit Costing Economics` |
| AGL8 | 7/16/2025 | `1pdI1lMChyD2-3mEaQr8krkzQUeFQ60JMz57IbfO-qLE` | OK — `Unit Costing Economics` |
| AGL9 | 7/24/2025 | `1ToGXiMZmJnx1XkslDes9Bc7lMosSH4NZuD9setPRiHc` | OK — `Unit Costing Economics` |
| AGL10 | 7/16/2025 | `13BbbbfcVApCEAjh92o5ATLBxrHxTDDYHOKfQZNl_v7w` | OK — `Unit Costing Economics` |
| AGL13 | 9/14/2025 | `1w3D0y9iPMu7kR9SuS6WNmIAym6FGUql9vUL2pD_qGR4` | OK — `Unit Costing Economics` |
| AGL14 | 9/21/2025 | `18ZfEddlEwcNYTc6H0FHtfG948yZ8xCWMY_FmSsIv8cc` | OK — `Unit Costing Economics` |
| AGL15 | 2/16/2026 | `1tXgDss-AAdAFgBWVcW4ESRzRTodRmXyp7JxwBb0A-fE` | OK — accessible (tab name differs from `Unit Costing Economics`) |
| AGL16 | — | `1xesQdwcNt9lBxAUgtdqNwHE83n13wDyRxZIN4Ae6ijg` | **403 — caller has no permission** |
| AGL0 | 7/16/2025 | *(blank — no Resolved URL)* | **n/a — row has no resolved URL** |
| SEF1 | 8/31/2025 | `1KDGSrveZWj635aEDMUyVagTA_y_TVjeQbqlQF-GQq5g` | OK — `Transactions` |
| PP1 | 8/31/2025 | `1vzo_2QF42nCMjt6aeZ2D7tuucgRHike4Ws_pebJxGik` | OK — `Transactions` |
| TBM | — | `1rNwXIpARVb06Opn5gYuiNTG6ZSdA-8AgANt0Mm39oX4` | OK — accessible (tab name differs) |
| BEC | 6/2/2026 | `19CDo-Pdu6tClb_dux42IkFzGwNT_sGvEYIKmLnmp3aY` | OK — accessible (tab name differs) |
| MAIN | 2026-08-22 | `1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU` | OK — the Main Ledger itself |

Reached directly (not via col 27, referenced from `truesight_dao_client/server/sheets/`):

| Sheet | ID | Probe result | Used by |
|---|---|---|---|
| ops sheet | `1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ` | OK — `Telegram Chat Logs` | `telegram_raw_log.py`, `inventory_movements.py`, `transactions.py` |

**Result: 19 of 20 ledger rows readable; 1 is a genuine missing share; 1 has no resolved URL.**

---

## 4. Two known holes this audit surfaced

1. **AGL16 is not shared with `cypher_defense`.** It is the newest ledger in the listing (row
   registered 2026-08, empty `Updated Date`) and the only one that 403s. Any native flow that
   books into AGL16 — including the managed-ledger sales stage (KAN-291) — will fail at runtime
   until the share is granted.
2. **AGL0 has no `Resolved URL`.** Any resolver that assumes column 27 is populated will crash on
   this row. `native/` resolvers must handle a blank resolved URL explicitly (skip with a reason),
   not assume a string.

---

## 5. Missing-share requests — THIS LIST IS THE GATE

> Nothing in this section is granted. These are requests for Gary; the doc records the gap, not a
> resolution.

| # | Request | Why |
|---|---|---|
| 1 | Share the **AGL16** spreadsheet `1xesQdwcNt9lBxAUgtdqNwHE83n13wDyRxZIN4Ae6ijg` with `cypher_defense` (read/write) | only ledger that 403s; blocks any flow booking into AGL16 |
| 2 | Populate (or explicitly retire) **AGL0**'s `Resolved URL` in `Shipment Ledger Listing` col 27 | a blank cell a resolver cannot distinguish from a bug |
| 3 | If any KAN-282..291 flow needs `tdg_scoring`, `upc_barcode` or `agroverse_market_research` on Edgar: deploy that key file to `/home/ubuntu/dao_protocol/config/google/` **or** re-share the tab with `cypher_defense` | those three SAs are absent from the host |

---

## 6. Per-flow target map

| Ticket | Flow | Target sheet / tab | SA required | Status |
|---|---|---|---|---|
| KAN-282 | QR CODE UPDATE EVENT | **Agroverse QR codes** tab, Main Ledger `1GE7PUq…` | `cypher_defense` (or `agroverse_qr_code_manager`) | **OK — no new share needed** |
| KAN-283..285 | ledger transaction routes | resolved ledger per §3 | `cypher_defense` | OK except **AGL16 (403)** |
| KAN-286 | payout registration | resolved ledger | `cypher_defense` | OK except AGL16 |
| KAN-287 | payout event | resolved ledger | `cypher_defense` | OK except AGL16 |
| KAN-288 | plot financing | resolved ledger | `cypher_defense` | OK except AGL16 |
| KAN-289..291 | sales booking (incl. managed ledger) | resolved ledger, may include **AGL16** | `cypher_defense` | **blocked on AGL16 share** |

KAN-282 is the one flow ticket in the epic that is **already unblocked on access**: the `Agroverse QR
codes` tab lives in the Main Ledger
(`truesight_dao_client/server/sheets/qr_codes.py` — `SPREADSHEET_ID = 1GE7PUq…`, `SHEET =
"Agroverse QR codes"`), which the default client already holds. The `agroverse_qr_code_manager` key is
additionally on the host.

---

## 7. Carry-forward constraints from the KAN-280 governor rules

- **Keyed-hash parity is a prerequisite for PII flows.** Before KAN-286..291 (or any PII-bearing
  flow) enters shadow, `parity.compare` must compare **keyed hashes — HMAC with a server-side
  pepper — not masks**. Masks make two different emails on the same domain match (`***@gmail.com`),
  so a mask-based diff can report MATCH on genuinely divergent rows. The masking already merged in
  PR 3 stays as a **log/redaction** mechanism; it is not a valid parity comparator for PII.
  KAN-282..285 can proceed as-is. The keyed-hash unit lands **after KAN-282/293, before KAN-286**.
- **GAS freeze (Gary, 2026-12-20 amendment).** No new Apps Script projects, functions, triggers
  or web-app deployments. `clasp push` only for a fix that keeps production correct until that
  path is migrated. This audit changes nothing in GAS.
- **Gate C is delegated to Envoy** and happens per path, only after the Edgar replacement is live
  and parity-verified. Nothing is switched off before its replacement runs.

---

## 8. Method / how to re-run this audit

1. `read_google_sheet` on `1GE7PUq…` range `'Shipment Ledger Listing'!A1:A60` → ledger ids.
2. `read_google_sheet` on `1GE7PUq…` range `'Shipment Ledger Listing'!AA1:AB60` → `Updated Date` +
   `Resolved URL` per row (col 27).
3. For each resolved URL, `read_google_sheet` on the extracted spreadsheet id, `A1:B1`. A `403
   "The caller does not have permission"` is the missing-share signal; an empty `values` means the
   file is shared but the guessed tab name is wrong.
4. `ssh_run(host='dao_protocol', command='ls -1 /home/ubuntu/dao_protocol/config/google/')` for the
   credential set the host actually holds.

Re-run this after any new ledger row is added to `Shipment Ledger Listing`.
