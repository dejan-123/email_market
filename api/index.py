"""Vercel serverless entry point — exposes the Flask WSGI app."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import app  # noqa: E402  (import after sys.path fix)
