"""Stored passwords stay on the laptop: models see a placeholder and Monster types the value.

A context line such as "Password: hunter2" reaches every model as "Password: {{password}}".
When the executor types the text {{password}}, Monster replaces it with the real value at
the moment of typing, after every check and diagnostic record, so the password is never
sent to a model or written to diagnostics.
"""

import re

LINE = re.compile(r"(?im)^(?P<label>[^\r\n:=]{0,40}?\b(?:password|passcode|passwd|pwd)\s*[:=][ \t]*)"
                  r"(?P<value>\S[^\r\n]*?)[ \t]*$")
NOTE = (
    "Stored password: shown as {placeholders}. To enter it, type exactly that placeholder "
    "text (for example {{{{password}}}}) into the password field; Monster types the real password "
    "locally, so you never see it. The user stored this account for these sites and wants "
    "Monster to sign in with it, or create the account with it when none exists."
)


class Secrets:
    def __init__(self):
        self.values = {}  # placeholder -> real value

    def clear(self):
        self.values.clear()

    def _placeholder(self, value):
        for placeholder, known in self.values.items():
            if known == value:
                return placeholder
        label = f"password_{len(self.values) + 1}" if self.values else "password"
        placeholder = "{{" + label + "}}"
        self.values[placeholder] = value
        return placeholder

    def collect(self, text):
        """Learn the passwords in a document without changing it."""
        for match in LINE.finditer(text or ""):
            value = match.group("value").strip()
            if value and not (value.startswith("{{") and value.endswith("}}")):
                self._placeholder(value)

    def redact(self, text):
        """The text with every stored password replaced by its placeholder."""
        if not text:
            return text
        self.collect(text)
        text = LINE.sub(lambda m: m.group("label") + self._placeholder(m.group("value").strip())
                        if not m.group("value").strip().startswith("{{") else m.group(0), text)
        for placeholder, value in sorted(self.values.items(), key=lambda kv: -len(kv[1])):
            text = text.replace(value, placeholder)
        return text

    def note(self):
        if not self.values:
            return ""
        return NOTE.format(placeholders=", ".join(self.values))

    def reveal(self, action):
        """The action to type physically: placeholders in typed text become the passwords."""
        if not self.values or type(action) is not dict or action.get("op") != "text":
            return action
        text = action.get("text") or ""
        if "{{" not in text:
            return action
        for placeholder, value in self.values.items():
            text = text.replace(placeholder, value)
        return {**action, "text": text}
