"""One-time local helper to mint a YouTube refresh token.

Run ONCE on your own computer:
    py tools/get_youtube_token.py path/to/client_secret.json

It opens a browser, asks you to approve access to your YouTube channel,
then saves the refresh token to refresh_token.txt in the project root.
Copy that token into the GitHub secret YT_REFRESH_TOKEN, then delete the file.
"""
import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


def main():
    if len(sys.argv) < 2:
        print("Usage: py tools/get_youtube_token.py <client_secret.json>")
        sys.exit(1)

    flow = InstalledAppFlow.from_client_secrets_file(sys.argv[1], SCOPES)
    # access_type=offline + prompt=consent guarantees a refresh token.
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")

    if not creds.refresh_token:
        print("ERROR: no refresh token returned. Revoke the app's access at "
              "myaccount.google.com/permissions and run this again.")
        sys.exit(1)

    out = Path(__file__).resolve().parent.parent / "refresh_token.txt"
    out.write_text(creds.refresh_token, encoding="utf-8")
    print(f"SUCCESS: refresh token saved to {out}")
    print("Open that file, copy the token into GitHub secret YT_REFRESH_TOKEN, "
          "then delete the file.")


if __name__ == "__main__":
    main()