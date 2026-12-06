"""Carry one unreviewed desktop plan in the private session runtime."""
import os
from pathlib import Path
from secrets import token_hex

from profile_record import read_private_json, write_private_json


MAX_INSTRUCTIONS = 512


def draft_path():
    return Path(os.environ['XDG_RUNTIME_DIR']) / 'assistant-plan-draft.json'


def valid_instructions(text):
    return (isinstance(text, str) and 0 < len(text) <= MAX_INSTRUCTIONS
            and text == text.strip() and text.isprintable())


def send_draft(text):
    instructions = text.strip().removeprefix('>>').strip()
    if not valid_instructions(instructions):
        raise ValueError('Enter a single line of desktop instructions.')
    write_private_json(draft_path(), dict(version=1, id=token_hex(16), instructions=instructions))


def read_draft():
    try:
        value = read_private_json(draft_path(), 8192)
        if (isinstance(value, dict) and value.get('version') == 1
                and valid_instructions(value.get('instructions'))
                and isinstance(identity := value.get('id'), str) and len(identity) == 32
                and all(char in '0123456789abcdef' for char in identity)):
            return identity, value['instructions']
    except (OSError, ValueError, RecursionError):
        pass
    return None
