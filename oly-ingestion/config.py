# config.py
"""
Thin shim — Settings is defined in shared/config.py and re-exported here
so that all ingestion modules can continue using `from config import Settings`
without any changes.
"""

from shared.config import Settings

__all__ = ["Settings"]
