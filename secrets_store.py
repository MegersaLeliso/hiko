"""Read the shared job-portal password from the macOS Keychain (never from profile.json, never logged).

Store it once yourself (you type the password; it is not echoed or saved in shell history):
    security add-generic-password -U -s freshman-intern-bot-portal -a your-email@example.com -w
"""
import subprocess

SERVICE = "freshman-intern-bot-portal"


def portal_password(account: str) -> str | None:
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", SERVICE, "-a", account, "-w"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    pw = r.stdout.rstrip("\n")
    return pw if r.returncode == 0 and pw else None


if __name__ == "__main__":
    import json
    from config import PROFILE_PATH
    email = json.loads(PROFILE_PATH.read_text())["personal"]["email"]
    print("portal password in Keychain:", "FOUND" if portal_password(email) else "MISSING")
