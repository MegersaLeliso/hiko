"""SMS opt-out and optional-phone rules (uses the example profile only — no personal data)."""
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import answers

P = json.loads((Path(__file__).resolve().parent.parent / "data" / "profile.example.json").read_text())
fails = 0


def F(label, kind="checkbox", req=False, value="", options=None):
    return {"label": label, "kind": kind, "required": req, "value": value, "options": options or [], "bid": "t"}


def check(f, action, contains=None, prof=P):
    global fails
    a = answers.resolve(f, prof)
    ok = a.action == action and (contains is None or contains in str(a.value))
    if not ok:
        fails += 1
        print(f"FAIL {f['label'][:60]!r} req={f['required']} -> {a.action} {str(a.value)[:60]!r} (want {action} {contains or ''})")


def picks(f, want):
    global fails
    a = answers.resolve(f, P)
    got = answers.pick_option(f["options"], a.value) if a.action == "choice" else None
    if got != want:
        fails += 1
        print(f"FAIL {f['label'][:60]!r} picked {got!r} (want {want!r})")


# SMS consent boxes: never ticked; pre-ticked ones unticked; required ones -> Needs Me (bundled noted)
check(F("I agree to receive text messages about my application"), "skip")
check(F("I agree to receive text messages about my application", value="on"), "uncheck")
check(F("By checking this box you consent to receive recruiting texts. Msg & data rates may apply. Reply STOP to cancel."), "skip")
check(F("I agree to receive text messages about my application", req=True), "block", "opted out of SMS")
check(F("I agree to the Terms and Privacy Policy and consent to receive SMS updates", req=True), "block", "bundled")
check(F("I agree to the Terms of Service and Privacy Policy", req=True), "check")          # plain terms box unaffected
# SMS questions with options: No / opt out, even when required
picks(F("Can we text you about your application?", "radio", True, options=["Yes", "No"]), "No")
picks(F("Would you like to receive SMS notifications?", "select", False, options=["Yes, opt in", "No, opt out"]), "No, opt out")
picks(F("SMS opt-in", "yesno", True, options=["Yes", "No"]), "No")
picks(F("Do you want to receive texts?", "select", True, options=["I consent", "I do not consent"]), "I do not consent")
# contact-method questions prefer email
picks(F("Preferred method of contact", "select", True, options=["Phone call", "Text message", "Email"]), "Email")
picks(F("How would you like to receive updates?", "radio", True, options=["Text/SMS", "Email", "Both"]), "Email")
# phone fields: optional -> blank / cleared; required -> filled
check(F("Phone", "text"), "skip")
check(F("Phone", "text", value="(555) 555-0100"), "clear")
check(F("Phone", "text", True), "text", P["personal"]["phone_formatted"])
check(F("Mobile Phone Number", "text", True), "text", P["personal"]["phone_formatted"])
check(F("Phone Device Type", "select", False, options=["Mobile"]), "skip")
check(F("Country Phone Code", "combobox", False), "skip")
check(F("Area code", "text"), "skip")
check(F("Phone Device Type", "select", True, options=["Landline", "Mobile"]), "choice")
check(F("Country Phone Code", "combobox", True), "choice")
# not SMS questions
check(F("Write a short text about yourself", "textarea"), "skip", "unrecognized")
check(F("Describe the context you worked in", "textarea"), "skip", "unrecognized")
# preference off -> old behaviour (fill optional phone)
P2 = json.loads(json.dumps(P)); P2["form_preferences"]["skip_optional_phone"] = False
check(F("Phone", "text"), "text", P["personal"]["phone_formatted"], prof=P2)

print(f"test_sms_phone: {'OK' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
