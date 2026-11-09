"""One-time local helper to mint a YouTube refresh token.

Run this ONCE on your own computer (not in CI):
    py tools/get_youtube_token.py path/to/client_secret.json

It opens a browser, asks you to approve access to your YouTube channel,
then prints a refresh token. Copy that token into the GitHub secret
YT_REFRESH_TOKEN. Keep the client secret file private (it is gitignored).
"""
import sys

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
        print("No refresh token returned. Revoke the app's access at "
              "myaccount.google.com/permissions and run this again.")
        sys.exit(1)

    print("\n=== COPY THIS INTO GITHUB SECRET YT_REFRESH_TOKEN ===")
    print(creds.refresh_token)
    print("=====================================================\n")


if __name__ == "__main__":
    main()