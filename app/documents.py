"""Company documents: upload, confirm, download, delete. Routes: CONTRACT.md.

Owned by the `docs` worker. Mounted in app/api.py.
"""
from __future__ import annotations

from fastapi import APIRouter

router = APIRouter()
