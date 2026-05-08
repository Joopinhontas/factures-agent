"""
One-time Gmail OAuth setup.
Run: docker exec -it factures-agent python -m src.auth_setup
"""

from .gmail_fetcher import run_auth_setup

if __name__ == "__main__":
    run_auth_setup()
