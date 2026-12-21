"""Offline search over the session application's catalog."""
from functools import lru_cache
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


@lru_cache(maxsize=1024)
def indexed_fields(name, generic_name, keywords, desktop_id, comment):
    name = search_text(name)
    aliases = tuple(search_text(alias) for alias in (generic_name, *keywords) if alias)
    return name, tuple(name.split()), aliases, search_text(desktop_id), search_text(comment)


def match_rank(query, terms, name, words, aliases, desktop_id, comment):
    if not query or query == name or query == desktop_id:
        return 0
    if name.startswith(query):
        return 1
    if all(any(word.startswith(term) for word in words) for term in terms):
        return 2
    if all(term in name for term in terms):
        return 3
    primary = (name, *aliases)
    if all(any(term in field for field in primary) for term in terms):
        return 4
    fields = (*primary, desktop_id, comment)
    if all(any(term in field for field in fields) for term in terms):
        return 5
    return None


@lru_cache(maxsize=1024)
def pronunciation_aliases(pronunciation):
    full, initials = set(), set()
    for spelling, abbreviated, alternate in pronunciation:
        for variant in filter(None, (spelling, alternate)):
            normalized = search_text(variant)
            full.update((normalized, normalized.replace(' ', '')))
        normalized = search_text(abbreviated)
        initials.update((*normalized.split(), normalized.replace(' ', '')))
    return full, initials


def pronunciation_rank(query, terms, fields, pronunciation):
    if not pronunciation or not query.isascii():
        return None
    full, initials = pronunciation_aliases(pronunciation)
    if query in full:
        return 6
    name, _, aliases, _, _ = fields
    searchable = (name, *aliases, *full)
    remaining = [term for term in terms if not any(term in field for field in searchable)]
    if not remaining:
        return 7
    if all(len(term) >= 2 and any(word.startswith(term) for word in initials) for term in remaining):
        return 8
    return None


def ranked_entries(entries, query, *, pins=()):
    query = search_text(query)
    terms = tuple(dict.fromkeys(query.split()))
    matches = []
    for entry in entries:
        aliases = (*entry.get('keywords', ()), *entry.get('chinese_names', ()))
        fields = indexed_fields(entry['name'], entry.get('generic_name', ''), aliases,
                                entry['desktop_id'], entry.get('comment', ''))
        rank = match_rank(query, terms, *fields)
        if rank is None:
            rank = pronunciation_rank(query, terms, fields, tuple(map(tuple, entry.get('pronunciation', ()))))
        if rank is not None:
            name_matches = sum(term in fields[0] for term in terms)
            matches.append((rank, -name_matches, fields[0], entry['desktop_id'], entry))
    matches.sort(key=lambda item: item[:-1])
    if not query and pins:
        order = {desktop_id: index for index, desktop_id in enumerate(pins)}
        matches.sort(key=lambda item: order.get(item[3], len(order)))
    return [entry for _, _, _, _, entry in matches]
