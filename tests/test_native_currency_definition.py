"""KAN-315: [CURRENCY DEFINITION EVENT] native port (currency_definition)."""

from __future__ import annotations

import pytest

from truesight_dao_client.server.native import base as nbase
from truesight_dao_client.server.native import currency_definition as cd
from truesight_dao_client.server.native import intake as nintake

OPS = cd.OPS_SHEET_ID
MAIN = cd.MAIN_LEDGER_ID


def _event(**over):
    fields = {
        "Currency": "Ceremonial Cacao (250g)",
        "Price in USD": "$1,025.50",
        "Serializable": "true",
        "Product Image": "https://img",
        "Landing Page": "https://lp",
        "Ledger": "AGROVERSE",
        "Farm Name": "Fazenda",
        "State": "Bahia",
        "Country": "Brazil",
        "Year": "2026",
        "Unit Weight (grams)": "250",
        "Unit Weight (ounces)": "8.82",
        "SKU Product ID": "sku-1",
        "Tree Charge": "1",
    }
    fields.update(over)
    lines = ["[CURRENCY DEFINITION EVENT]"] + [
        f"- {k}: {v}" for k, v in fields.items() if v is not None
    ]
    lines += ["--------", "", "My Digital Signature: PUBKEY", "", "Request Transaction ID: TX5"]
    return "\n".join(lines)


class FakeSheets:
    def __init__(self):
        self.chat = [["Telegram Update ID"]]
        self.status: dict = {}
        self.currencies = [["Currency"], ["Existing Bar"]]
        self.skus = [
            ["Product ID"],
            ["sku-1", "", "", "", "", "", "", "", "3"],
            ["sku-0", "", "", "", "", "", "", "", "0"],
        ]
        self.sigs = [
            ["Name", "", "", "Status", "Sig"],
            ["Ada", "", "", "ACTIVE", "PUBKEY"],
            ["Old", "", "", "REVOKED", "OLDKEY"],
        ]
        self.appends: list = []

    def get_values(self, sid, rng, key_path=None, **k):
        tab, _, a1 = rng.rpartition("!")
        tab = tab.strip("'")
        if tab == cd.CHAT_LOGS_TAB and a1 == "A2:A":
            return [[r[0]] for r in self.chat[1:]]
        if tab == cd.CHAT_LOGS_TAB and a1 == "A2:J":
            return [
                [r[0]] + [""] * 8 + [self.status.get(i + 2, "")]
                for i, r in enumerate(self.chat[1:])
            ]
        if tab == cd.CHAT_LOGS_TAB and a1.startswith("J"):
            row = int(a1[1:])
            return [[self.status[row]]] if self.status.get(row) else []
        if tab == cd.CURRENCIES_TAB:
            return [[r[0]] for r in self.currencies[1:]]
        if tab == cd.SKUS_TAB:
            return self.skus[1:]
        if tab == cd.SIGNATURES_TAB:
            return self.sigs[1:]
        raise AssertionError(rng)

    def append_row_raw(self, sid, rng, row, key_path=None):
        from truesight_dao_client.server.config import get_settings

        assert key_path == get_settings().google_sa_json_ledger  # protected Currencies tab
        self.appends.append((sid, rng, list(row)))
        self.currencies.append(list(row))
        return {}

    def batch_update(self, sid, data, key_path=None):
        for d in data:
            a1 = d["range"].rpartition("!")[2]
            self.status[int(a1[1:])] = d["values"][0][0]
        return {}

    def intake(self, uid, status=cd.STATUS_CLAIMED):
        self.chat.append([uid])
        self.status[len(self.chat)] = status
        return len(self.chat)


@pytest.fixture
def fs(monkeypatch):
    f = FakeSheets()
    for name in ("get_values", "append_row_raw", "batch_update"):
        monkeypatch.setattr(cd.sheets, name, getattr(f, name))
    monkeypatch.setattr(cd.sheets, "quoted_prefix", lambda t: "'" + t + "'")
    f.sorted = []
    monkeypatch.setattr(cd.asset_receipt, "sort_currencies", lambda: f.sorted.append(1) or 2)
    return f


def _meta(text=None, uid="U1"):
    return nbase.IntakeMeta(text=_event() if text is None else text, update_id=uid, message_id="M1")


def _ctx(text=None, dry=False, intake="default", submitter=None):
    text = _event() if text is None else text
    return nbase.NativeContext(
        text=text,
        flow=cd.FLOW,
        mode="shadow" if dry else "on",
        dry_run=dry,
        intake=_meta(text) if intake == "default" else intake,
        submitter=submitter,
    )


# ------------------------------------------------------------------ parsing


def test_parse_fields():
    d = cd.parse(_event(**{"Raw Request Text": "x", "GTIN": "123", "FDA Product Code": "F1"}))
    assert d.currency == "Ceremonial Cacao (250g)"
    assert (
        d.price_in_usd == 1025.5 and d.unit_weight_grams == 250.0 and d.unit_weight_ounces == 8.82
    )
    assert d.serializable == "TRUE" and d.gtin == "123" and d.fda_product_code == "F1"
    assert d.tree_charge == 1.0 and d.raw_request_text == "x"
    assert d.digital_signature == "PUBKEY" and d.request_transaction_id == "TX5"


def test_parse_empty():
    d = cd.parse(None)
    assert d.currency is None and d.digital_signature is None and d.request_transaction_id is None


def test_dedupe_key():
    assert cd.dedupe_key(_event()) == "TX5" and cd.dedupe_key("") == ""


def test_helpers():
    assert cd._text("=1") == "'=1" and cd._text("a") == "a" and cd._text(2.0) == 2.0
    assert cd._js_float("3 bags") == 3.0 and cd._js_float("x") == 0.0
    assert cd._cell([None], 0) == "" and cd._s(None) == ""


def test_currency_row_defaults():
    row = cd.currency_row(cd.parse("[CURRENCY DEFINITION EVENT]\n- Currency: X"))
    assert row[0] == "X" and row[2] == "TRUE" and row[1] == "" and len(row) == 22


# ------------------------------------------------------------------ lookups


def test_find_contributor_by_signature(fs):
    assert cd.find_contributor_by_signature("PUBKEY") == "Ada"
    assert cd.find_contributor_by_signature("OLDKEY") is None
    assert cd.find_contributor_by_signature("NOPE") is None
    assert cd.find_contributor_by_signature("") is None


def test_resolve_serializable(fs):
    assert cd.resolve_serializable_from_sku_stock("sku-1") is True
    assert cd.resolve_serializable_from_sku_stock("sku-0") is False
    assert cd.resolve_serializable_from_sku_stock("sku-x") is None
    assert cd.resolve_serializable_from_sku_stock(None) is None


def test_record_exists(fs):
    assert cd.currency_definition_record_exists(" existing bar ")
    assert not cd.currency_definition_record_exists("New")
    assert not cd.currency_definition_record_exists("")


def test_none_reads(monkeypatch):
    monkeypatch.setattr(cd.sheets, "get_values", lambda *a, **k: None)
    monkeypatch.setattr(cd.sheets, "quoted_prefix", lambda t: t)
    assert cd.find_contributor_by_signature("K") is None
    assert cd.resolve_serializable_from_sku_stock("s") is None
    assert not cd.currency_definition_record_exists("c")
    assert cd._chat_log_row_for("U") is None
    assert cd._chat_status(3) == ""
    assert cd.open_claims() == []


def test_sort_best_effort(fs, monkeypatch):
    assert cd.sort_currencies_az() is True

    def boom():
        raise RuntimeError("quota")

    monkeypatch.setattr(cd.asset_receipt, "sort_currencies", boom)
    assert cd.sort_currencies_az() is False


# ------------------------------------------------------------------ claim / release / open


def test_claim_writes_nothing(fs):
    assert cd.claim(_meta()) is None
    assert fs.appends == [] and fs.status == {}


def test_claim_declines_without_currency(fs):
    with pytest.raises(nbase.NotApplicable):
        cd.claim(_meta("[CURRENCY DEFINITION EVENT]\n- Price in USD: 5"))


def test_spec_declares_intake_status():
    spec = nbase.REGISTRY[cd.FLOW]
    assert spec.intake_status == cd.STATUS_CLAIMED
    assert spec.replaces_actions == (cd.GAS_ACTION,)
    assert nintake.intake_status((cd.FLOW,)) == cd.STATUS_CLAIMED
    assert nintake.intake_status(("nope",)) is None
    assert nintake.intake_status(()) is None


def test_release_only_our_claim(fs):
    row = fs.intake("U1")
    cd.release(_meta())
    assert fs.status[row] == cd.STATUS_PENDING
    fs.status[row] = cd.STATUS_DONE
    cd.release(_meta())
    assert fs.status[row] == cd.STATUS_DONE


def test_release_missing_row(fs):
    cd.release(_meta(uid="ZZ"))
    assert fs.status == {}


def test_chat_row_for_blank_id(fs):
    assert cd._chat_log_row_for("") is None


def test_open_claims(fs):
    fs.intake("U1")
    fs.intake("U2", status=cd.STATUS_DONE)
    fs.chat.append([""])
    fs.status[len(fs.chat)] = cd.STATUS_CLAIMED
    assert cd.open_claims() == ["U1"]


# ------------------------------------------------------------------ handle


def test_handle_inserts_and_completes(fs):
    row = fs.intake("U1")
    plan = cd.handle(_ctx(submitter=nbase.Submitter(name="Ada", email="")))
    assert plan.outcome == "PROCESSED" and plan.chat_row == row and plan.reporter == "Ada"
    sid, rng, values = fs.appends[0]
    assert sid == MAIN and rng.endswith("!A:V") and values[0] == "Ceremonial Cacao (250g)"
    assert values[1] == 1025.5 and values[2] == "TRUE"
    assert fs.status[row] == cd.STATUS_DONE and fs.sorted == [1]


def test_handle_formula_guard(fs):
    fs.intake("U1")
    text = _event(Currency="=EVIL()")
    cd.handle(_ctx(text, intake=_meta(text)))
    assert fs.appends[0][2][0] == "'=EVIL()"


def test_handle_signature_fallback_and_sku_inference(fs):
    fs.intake("U1")
    text = _event(**{"SKU Product ID": "sku-0"})
    plan = cd.handle(_ctx(text, intake=_meta(text)))
    assert plan.reporter == "Ada" and plan.serializable == "FALSE"


def test_handle_explicit_false_and_unknown_sku(fs):
    fs.intake("U1")
    text = _event(Serializable="FALSE")
    assert cd.handle(_ctx(text, intake=_meta(text))).serializable == "FALSE"
    fs.intake("U2")
    text = _event(**{"SKU Product ID": "sku-x", "Currency": "Other"})
    assert cd.handle(_ctx(text, intake=_meta(text, uid="U2"))).serializable == "TRUE"


def test_handle_no_sku(fs):
    fs.intake("U1")
    text = _event(**{"SKU Product ID": None, "Serializable": None})
    assert cd.handle(_ctx(text, intake=_meta(text))).serializable == "TRUE"


@pytest.mark.parametrize(
    "text,why",
    [
        ("[CURRENCY DEFINITION EVENT]\n- Price in USD: 5", "Currency"),
        ("[CURRENCY DEFINITION EVENT]\n- Currency: New", "Signature"),
        (_event().replace("PUBKEY", "OLDKEY"), "ACTIVE"),
        (_event(Currency="Existing Bar"), "already exists"),
    ],
)
def test_handle_skips_like_gas(fs, text, why):
    with pytest.raises(nbase.NotApplicable, match=why):
        cd.handle(_ctx(text, intake=_meta(text)))
    assert fs.appends == []


def test_handle_dry_run(fs):
    plan = cd.handle(_ctx(dry=True, intake=None))
    assert plan.outcome == "WOULD_INSERT" and plan.values[0] == "Ceremonial Cacao (250g)"
    assert fs.appends == []


def test_handle_needs_intake(fs):
    with pytest.raises(RuntimeError, match="no intake"):
        cd.handle(_ctx(intake=None))


def test_handle_intake_row_missing(fs):
    with pytest.raises(RuntimeError, match="not found"):
        cd.handle(_ctx())


def test_handle_row_not_claimed(fs):
    fs.intake("U1", status=cd.STATUS_PENDING)
    with pytest.raises(RuntimeError, match="not claimed"):
        cd.handle(_ctx())
    assert fs.appends == []


def test_chat_row_for_no_match(fs):
    fs.intake("OTHER")
    assert cd._chat_log_row_for("U1") is None
