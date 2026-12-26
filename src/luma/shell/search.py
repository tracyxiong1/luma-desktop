"""Search text normalization shared by the launcher and file index."""
from unicodedata import category, name as character_name, normalize


def search_text(value):
    if value.isascii():
        return ' '.join(value.lower().split())
    value = normalize('NFKD', normalize('NFKC', value).casefold())
    folded = []
    latin = False
    for char in value:
        if category(char).startswith('M'):
            if latin:
                continue
        else:
            latin = character_name(char, '').startswith('LATIN ')
        folded.append(char)
    return ' '.join(normalize('NFC', ''.join(folded)).split())
