"""One-time Google Drive authorization.

Usage:
    python scripts/drive_auth.py "path\\to\\client_secret_....json"

Opens a browser, asks you to approve access to Drive, then prints a compact JSON
blob. Paste that blob into the GDRIVE_TOKEN_JSON secret on the host.
"""
import json
import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/drive.file"]


def main():
    if len(sys.argv) < 2:
        print("usage: python scripts/drive_auth.py <client_secret.json>")
        raise SystemExit(1)
    client = Path(sys.argv[1]).expanduser()
    flow = InstalledAppFlow.from_client_secrets_file(str(client), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")
    token = {
        "token": creds.token,
        "refresh_token": creds.refresh_token,
        "token_uri": creds.token_uri,
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
        "scopes": creds.scopes,
        "universe_domain": "googleapis.com",
        "account": "",
        "expiry": creds.expiry.isoformat() + "Z" if creds.expiry else "",
    }
    out = Path("token.json")
    out.write_text(json.dumps(token, indent=2), encoding="utf-8")
    print("\nSaved token.json\n")
    print("Paste this as GDRIVE_TOKEN_JSON:\n")
    print(json.dumps(token, separators=(",", ":")))


if __name__ == "__main__":
    main()
