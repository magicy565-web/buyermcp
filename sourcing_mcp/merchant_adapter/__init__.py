"""Authenticated merchant-side implementation of buyer-merchant.v1.

Supply a real MerchantBackend; there is deliberately no default catalogue or
price generator. See README.md for deployment and recovery instructions.
"""

from .app import configured_app, create_app
from .service import MerchantBackend, MerchantService, RevisionConflict

__all__ = [
    "MerchantBackend", "MerchantService", "RevisionConflict",
    "configured_app", "create_app",
]
