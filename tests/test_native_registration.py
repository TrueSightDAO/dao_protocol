"""Every module in ``native/`` that defines a ``SPEC`` must be registered on package import.

KAN-285 merged without its ``native/__init__.py`` import, so the flow never registered and
arming it did nothing. Module-level tests import the module directly and cannot catch that.
"""

from __future__ import annotations

import importlib
import pkgutil

import truesight_dao_client.server.native as native


def test_every_flow_module_is_registered_by_the_package():
    missing = []
    for info in pkgutil.iter_modules(native.__path__):
        module = importlib.import_module(f"{native.__name__}.{info.name}")
        spec = getattr(module, "SPEC", None)
        if spec is not None and native.REGISTRY.get(spec.name) is not spec:
            missing.append(info.name)
    assert missing == [], f"add `from . import <module>` to native/__init__.py for: {missing}"


def test_registration_is_import_order_independent():
    # The package import alone (no direct module import) must register every flow.
    names = set(native.REGISTRY)
    assert {"qr_code_update", "tree_planting", "tree_planting_link"} <= names
