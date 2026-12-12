"""SALES EVENT: 'Owner email' and 'Buyer Name' are OPTIONAL.

Regression guard for KAN-261. Before this, `report_sales.py` declared
`required_labels=['Owner email']`, so the CLI refused to sign a perfectly valid
cash sale whose buyer never gave an address -- even though Edgar's catalog had
never listed Owner email as required. Real-world trigger: a market sale
("John Gorham Anderson") with a name but no email could not be recorded.

The contract these tests lock in:

  * the CLI signs a SALES EVENT carrying ONLY Item + Sales price + Sold by
  * `Buyer Name` is an accepted canonical label
  * 'Owner email' is NOT in required_labels, and Edgar's catalog agrees
"""

import json
import pathlib

import pytest

from truesight_dao_client import edgar_client
from truesight_dao_client.modules import report_sales

CATALOG = (
    pathlib.Path(report_sales.__file__).resolve().parents[1]
    / "server"
    / "data"
    / "events_catalog.json"
)


def _catalog_sales_event():
    with CATALOG.open(encoding="utf-8") as fh:
        return json.load(fh)["events"]["SALES EVENT"]


def test_buyer_name_is_a_canonical_label():
    assert "Buyer Name" in _catalog_sales_event()["canonical_labels"]


def test_owner_email_is_not_required_by_edgar():
    required = _catalog_sales_event()["required_fields"]
    assert "Owner email" not in required
    assert "Buyer Name" not in required


def test_catalog_required_fields_are_the_hard_floor():
    required = _catalog_sales_event()["required_fields"]
    assert required == ["Item", "Sales price", "Sold by"]


def test_cli_signs_sale_without_owner_email(monkeypatch, capsys):
    """A sale with Item + Sales price + Sold by and NO Owner email must sign."""
    signed = {}

    class FakeClient:
        generation_source = "test"

        @classmethod
        def from_env(cls, *a, **kw):
            return cls()

        def sign(self, event_name, attrs, **kwargs):
            signed["event_name"] = event_name
            signed["attrs"] = dict(attrs)
            return "PAYLOAD", "TXN-1", "SHARE"

        def submit(self, event_name, attrs, **kwargs):
            return {"status": "ok"}

    # build_event_cli() closes over edgar_client.EdgarClient, and the Item
    # validator queries the live QR registry -- patch both at the source.
    monkeypatch.setattr(edgar_client, "EdgarClient", FakeClient)
    monkeypatch.setattr(report_sales, "qr_code_registered", lambda v: None)
    rc = report_sales.main(
        [
            "--qr-code",
            "2024OSCAR_20260121_12",
            "--sales-price",
            "17.50",
            "--sold-by",
            "Gergana - The Way Home Shop",
            "--buyer-name",
            "John Gorham Anderson",
            "--dry-run",
        ]
    )
    assert rc == 0, capsys.readouterr().err
    labels = signed.get("attrs", {})
    assert labels.get("Item") == "2024OSCAR_20260121_12"
    assert "Owner email" not in labels


@pytest.mark.parametrize("drop", ["Item", "Sales price", "Sold by"])
def test_cli_rejects_sale_missing_a_true_required_field(monkeypatch, drop):
    """The three catalog-required fields are still enforced -- the relaxation
    of the buyer fields must not have widened into 'anything goes'."""

    class FakeClient:
        @classmethod
        def from_env(cls, *a, **kw):
            return cls()

        def sign(self, event_name, attrs, **kwargs):  # pragma: no cover
            return "PAYLOAD", "TXN", "SHARE"

        def submit(self, event_name, attrs, **kwargs):  # pragma: no cover
            return {"status": "ok"}

    monkeypatch.setattr(edgar_client, "EdgarClient", FakeClient)
    monkeypatch.setattr(report_sales, "qr_code_registered", lambda v: None)
    full = {
        "Item": ["--qr-code", "2024OSCAR_20260121_12"],
        "Sales price": ["--sales-price", "17.50"],
        "Sold by": ["--sold-by", "Gergana - The Way Home Shop"],
    }
    argv = []
    for label, flags in full.items():
        if label != drop:
            argv.extend(flags)
    with pytest.raises(SystemExit):
        report_sales.main(argv)
