"""Read secrets from the macOS Keychain (never from profile.json or a file in the repo, never logged).

Store each once yourself (you paste it at the prompt; it is not echoed or saved in shell history):
    security add-generic-password -U -s freshman-intern-bot-portal -a your-email@example.com -w
    security add-generic-password -U -s hiko-gemini-api-key -a hiko -w        # the Gemini key for the AI helper

The Gemini key is needed in the Keychain because the dashboard runs under launchd, which never reads ~/.zshrc: an
`export GEMINI_API_KEY=...` there only reaches runs started from a terminal. The environment variable still wins
when it is set.
"""
import subprocess

SERVICE = "freshman-intern-bot-portal"
GEMINI_SERVICE, GEMINI_ACCOUNT = "hiko-gemini-api-key", "hiko"


def _keychain(service: str, account: str) -> str | None:
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", service, "-a", account, "-w"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    val = r.stdout.rstrip("\n")
    return val if r.returncode == 0 and val else None


def gemini_api_key() -> str | None:
    return _keychain(GEMINI_SERVICE, GEMINI_ACCOUNT)


def portal_password(account: str) -> str | None:
    return _keychain(SERVICE, account)


if __name__ == "__main__":
    import json
    from config import PROFILE_PATH
    email = json.loads(PROFILE_PATH.read_text())["personal"]["email"]
    print("portal password in Keychain:", "FOUND" if portal_password(email) else "MISSING")
    print("Gemini API key in Keychain:  ", "FOUND" if gemini_api_key() else "MISSING")
