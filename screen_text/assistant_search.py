"""Return bounded, attributed excerpts from explicitly included context."""
import re

from catalog_search import search_text


PASSAGE_LENGTH = 360
PASSAGE_STEP = 288
QUESTION_TERMS = 48
RESULT_LIMIT = 6
WORDS = re.compile(r'[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+')
COMMON = frozenset(('a', 'an', 'and', 'are', 'can', 'could', 'do', 'does', 'for', 'how',
                    'i', 'in', 'is', 'it', 'me', 'of', 'on', 'please', 'tell', 'the', 'to',
                    'was', 'what', 'when', 'where', 'which', 'who', 'will', 'would', 'you',
                    '什么', '么样', '请问', '多少', '是否', '怎么', '如何', '哪个', '哪天'))


def terms(text):
    for word in WORDS.findall(text):
        if len(word) > 1 and '\u3400' <= word[0] <= '\u9fff':
            yield from (word[index:index+2] for index in range(len(word)-1))
        else:
            yield word


def passages(text):
    for line in re.split(r'\n|(?<=[。！？])', text):
        line = line.strip()
        for start in range(0, len(line), PASSAGE_STEP):
            fragment = line[start:start+PASSAGE_LENGTH]
            yield fragment
            if start + PASSAGE_LENGTH >= len(line):
                break


def find_passages(sources, question):
    normalized = search_text(question)
    query = tuple(dict.fromkeys(term for term in terms(normalized) if term not in COMMON))[:QUESTION_TERMS]
    if not query:
        return []
    matches = []
    for index, source in enumerate(sources):
        if not source['included']:
            continue
        seen = set()
        for order, text in enumerate(passages(source['text'])):
            if text in seen:
                continue
            seen.add(text)
            normalized_text = search_text(text)
            words = set(terms(normalized_text))
            hits = sum(term in words for term in query)
            if hits:
                rank = -hits, -(normalized in normalized_text), index, order
                matches.append((rank, dict(source=source['label'], text=text)))
    return [item for _, item in sorted(matches, key=lambda pair: pair[0])[:RESULT_LIMIT]]
