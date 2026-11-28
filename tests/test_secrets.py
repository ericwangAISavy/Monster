"""Stored passwords: models see placeholders, only the physical input carries the value."""

from monster.context.secrets import Secrets
from monster.providers.ollama import CONTEXT_GUIDE

SHEET = "Job site accounts\nEmail: thomas@example.com\nPassword: Tony@19941120\nNotes: none\n"


def test_redact_hides_the_password_and_keeps_the_rest():
    secrets = Secrets()
    text = secrets.redact(SHEET)
    assert "Tony@19941120" not in text
    assert "Password: {{password}}" in text and "Email: thomas@example.com" in text
    assert "{{password}}" in secrets.note()


def test_a_snippet_that_cut_the_label_is_still_redacted_once_learned():
    secrets = Secrets()
    secrets.collect(SHEET)
    assert secrets.redact("...com Tony@19941120 Notes") == "...com {{password}} Notes"


def test_reveal_only_touches_typed_text():
    secrets = Secrets()
    secrets.collect(SHEET)
    assert secrets.reveal({"op": "text", "text": "{{password}}"}) == {"op": "text", "text": "Tony@19941120"}
    click = {"op": "click", "x": 1, "y": 2}
    assert secrets.reveal(click) is click
    plain = {"op": "text", "text": "hello"}
    assert secrets.reveal(plain) is plain


def test_several_passwords_get_their_own_placeholders():
    secrets = Secrets()
    text = secrets.redact("Workday password: aaa111\nLever pwd = bbb222\n")
    assert "{{password}}" in text and "{{password_2}}" in text
    assert secrets.reveal({"op": "text", "text": "{{password_2}}"})["text"] == "bbb222"


def test_clear_forgets_everything():
    secrets = Secrets()
    secrets.collect(SHEET)
    secrets.clear()
    assert secrets.note() == "" and secrets.reveal({"op": "text", "text": "{{password}}"})["text"] == "{{password}}"


def test_guides_plan_sign_in_with_the_stored_account():
    assert "never stop for it" in CONTEXT_GUIDE and "{{password}}" in CONTEXT_GUIDE
