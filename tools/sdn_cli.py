#!/usr/bin/env python3
"""Bench CLI for Somfy SDN motors: runs custom_components/somfy_sdn_rs485/pysomfysdn/cli.py from a checkout.

The protocol package is loaded straight from its folder, as a top-level ``pysomfysdn`` package. Importing
it through the integration would run the integration's __init__.py (which needs Home Assistant), and putting
custom_components/somfy_sdn_rs485/ on sys.path would let the integration's select.py shadow the stdlib module.
Only serialx is needed: pip install "serialx[esphome]".
"""

import importlib.util
from pathlib import Path
import sys

PACKAGE = Path(__file__).resolve().parents[1] / "custom_components" / "somfy_sdn_rs485" / "pysomfysdn"


def _load_package() -> None:
    spec = importlib.util.spec_from_file_location(
        "pysomfysdn", PACKAGE / "__init__.py", submodule_search_locations=[str(PACKAGE)]
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["pysomfysdn"] = module
    spec.loader.exec_module(module)


_load_package()

from pysomfysdn.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
