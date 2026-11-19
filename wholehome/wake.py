import re

# Exact Chinese wake name, plus the indistinguishable spoken homophone.
WAKE = re.compile(r"^\s*(?:[，,。.!！?？:：、]\s*)*小[方芳]\s*[，,。.!！?？:：、\s]*")


def wake_command(text):
    if not isinstance(text, str):
        return None
    match = WAKE.match(text)
    return text[match.end():].strip() if match else None
