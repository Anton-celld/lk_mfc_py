"""Opt-in test deployment through university Gateway, not a local login."""
import argparse
import os
from pathlib import Path
from aiohttp import web
from lk.config import load
from portal_run import build_app

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    if not Path(args.config).is_file():
        parser.error("Configuration not found")
    cfg = load(args.config)
    cfg.setdefault("portal", {})["enabled"] = False
    cfg["staff_only"] = False
    cfg["demo"] = False
    cfg.setdefault("gateway", {})["enabled"] = True
    if (not cfg.get("public_url", "").startswith("https://")
            and cfg["host"] not in ("127.0.0.1", "::1", "localhost")
            and os.environ.get("MFC_ALLOW_HTTP") != "true"):
        parser.error("HTTPS required")
    web.run_app(build_app(cfg), host=cfg["host"], port=cfg["port"], access_log=None)

if __name__ == "__main__":
    main()
