"""Offline supply-chain workbench (V2.0-V2.2).

The package is deliberately Streamlit-free.  ``supply_app.py`` is the thin
Chinese UI layer; tests and small CLIs import this package directly.

Three data planes stay separate:

* V2.0 imported operating ledger (SQLite tables ``catalog`` ... ``inventory_moves``)
* V2.1 paired simulation results (``sim_*`` tables; synthetic demand only)
* V2.2 interactive procurement sandbox (``sandboxes`` ...; never a real order)

All timestamps are local UTC ISO strings; all money is integer cents.
"""

__all__ = ["__version__"]
__version__ = "2.2.0"
