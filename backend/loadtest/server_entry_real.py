"""
server_entry_real.py — Boots `main:app` against LIVE PostgreSQL, LIVE Supabase Auth,
LIVE Redis, and LIVE Gemini via loadtest/bootstrap_real.py (zero stubs).

Run from backend/:
  .venv/Scripts/python.exe -m loadtest.server_entry_real [port]
"""
import sys

from loadtest import bootstrap_real  # noqa: E402,F401

import uvicorn  # noqa: E402


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8802
    uvicorn.run("main:app", host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
