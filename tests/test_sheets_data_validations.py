"""sheets.base.data_validations: the field mask must be one the Sheets API accepts.

Requesting ``dataValidationRule`` (not a CellData field) made the API answer 400
"invalid argument", which aborted every native [INVENTORY MOVEMENT] ledger booking.
"""

from truesight_dao_client.server.sheets import base


class _Req:
    def __init__(self, resp):
        self._resp = resp

    def execute(self):
        return self._resp


class _Spreadsheets:
    def __init__(self, resp, calls):
        self._resp = resp
        self._calls = calls

    def get(self, **kwargs):
        self._calls.append(kwargs)
        return _Req(self._resp)


class _Service:
    def __init__(self, resp, calls):
        self._s = _Spreadsheets(resp, calls)

    def spreadsheets(self):
        return self._s


def _patch(monkeypatch, resp):
    calls = []
    monkeypatch.setattr(base, "sheets_service", lambda key_path=None: _Service(resp, calls))
    return calls


def test_requests_only_the_valid_celldata_field(monkeypatch):
    calls = _patch(monkeypatch, {})
    assert base.data_validations("sid", "Transactions") == {}
    assert calls[0]["fields"] == "sheets.data.rowData.values.dataValidation"
    assert "dataValidationRule" not in calls[0]["fields"]
    assert calls[0]["ranges"] == ["'Transactions'!A1:F2"]
    assert calls[0]["includeGridData"] is True


def test_first_row_with_a_rule_wins_per_column(monkeypatch):
    header_rule = {"condition": {"type": "ONE_OF_LIST"}, "strict": False}
    data_rule = {"condition": {"type": "ONE_OF_RANGE"}, "strict": True}
    resp = {
        "sheets": [
            {
                "data": [
                    {
                        "rowData": [
                            {"values": [{}, {"dataValidation": header_rule}]},
                            {
                                "values": [
                                    {"dataValidation": data_rule},
                                    {"dataValidation": data_rule},
                                ]
                            },
                            {},
                        ]
                    }
                ]
            }
        ]
    }
    _patch(monkeypatch, resp)
    assert base.data_validations("sid", "Transactions") == {1: data_rule, 2: header_rule}
