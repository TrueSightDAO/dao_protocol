"""Tests for the QR code shape validator.

Regression guard: the regex previously REQUIRED a farm letter token, which
rejected the no-farm-token batch convention outright and made report_sales.py
unable to submit a sale for those bars at all. There were no validator tests,
which is why the drift went unnoticed.
"""

import pytest

from truesight_dao_client.validators import qr_code_format

# Every convention the batch generator has produced in the wild.
VALID = [
    "2024OSCAR_20260121_32",  # original: farm token + seq
    "2024OSCAR_CC_20260620_2",  # product-type suffix form
    "2025_20261025_8",  # no farm token
    "2024_20261027_33",  # no farm token
    "2024OSR_81PB_20260412_3",  # multi-token farm segment
]

INVALID = [
    "",
    "   ",
    "abc",
    "2024OSCAR_2026012_32",  # 7-digit date
    "2024_2026102_8",  # 7-digit date
    "2024_20261025",  # missing seq
    "OSCAR_20260121_32",  # missing year
    "2024OSCAR_20260121_",  # missing seq
    "2024OSCAR_20260121_x",  # non-numeric seq
]


@pytest.mark.parametrize("code", VALID)
def test_valid_conventions_pass(code):
    qr_code_format(code)  # must not raise


@pytest.mark.parametrize("code", INVALID)
def test_malformed_codes_rejected(code):
    with pytest.raises(ValueError):
        qr_code_format(code)


def test_whitespace_is_stripped():
    qr_code_format("  2025_20261025_8  ")  # must not raise
