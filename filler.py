"""Placeholder text generators used by the mock model provider."""

from __future__ import annotations

import random

LOREM_WORDS = (
    "lorem", "ipsum", "dolor", "sit", "amet", "consectetur", "adipiscing", "elit",
    "sed", "do", "eiusmod", "tempor", "incididunt", "ut", "labore", "et", "dolore",
    "magna", "aliqua", "enim", "ad", "minim", "veniam", "quis", "nostrud",
    "exercitation", "ullamco", "laboris", "nisi", "aliquip", "ex", "ea", "commodo",
    "consequat", "duis", "aute", "irure", "in", "reprehenderit", "voluptate",
    "velit", "esse", "cillum", "eu", "fugiat", "nulla", "pariatur", "excepteur",
    "sint", "occaecat", "cupidatat", "non", "proident", "sunt", "culpa", "qui",
    "officia", "deserunt", "mollit", "anim", "id", "est", "laborum", "curabitur",
    "pretium", "tincidunt", "lacinia", "nulla", "vitae", "congue", "viverra",
)

# Common Chinese characters used by random-text ("乱数假文") generators.
ZH_CHARS = (
    "的一是了我不人在他有这个上们来到时大地为子中你说生国年着就那和要她出也得里后自以会家可下过"
    "而天去能对小多然于心学么之都好看起发当没成只如事把还用第样道想作种开美总从无情己面最女但现"
    "前些所同日手又行意动方期它头经长儿回位分爱老因很给名法间斯知世什两次使身者被高已亲其进此话"
    "常与活正感"
)


def _lorem(length: int) -> str:
    opener = "Lorem ipsum dolor sit amet, consectetur adipiscing elit."
    if length <= len(opener):
        cut = opener[:length]
        space = cut.rfind(" ")
        if space >= max(0, length // 2):
            cut = cut[:space]
        return cut or opener[:length]

    pieces = [opener]
    size = len(opener)
    while size < length:
        word_count = random.randint(6, 14)
        words = random.choices(LOREM_WORDS, k=word_count)
        words[0] = words[0].capitalize()
        if word_count > 5 and random.random() < 0.6:
            words[word_count // 2] += ","
        sentence = " ".join(words) + random.choice((".", ".", "?", "!"))
        pieces.append(sentence)
        size += len(sentence) + 1

    text = " ".join(pieces)
    if len(text) > length:
        cut = text[:length]
        space = cut.rfind(" ")
        if space >= max(0, length - 24):
            cut = cut[:space]
        text = cut.rstrip(" ,")
    return text


def _chinese(length: int) -> str:
    pieces: list[str] = []
    size = 0
    while size < length:
        sentence_len = random.randint(6, 16)
        chars = random.choices(ZH_CHARS, k=sentence_len)
        if sentence_len >= 10 and random.random() < 0.55:
            split = random.randint(4, sentence_len - 3)
            sentence = "".join(chars[:split]) + "，" + "".join(chars[split:])
        else:
            sentence = "".join(chars)
        sentence += random.choice(("。", "。", "。", "！", "？"))
        pieces.append(sentence)
        size += len(sentence)
    return "".join(pieces)[:length]


def generate_filler(filler_type: str, length: int) -> str:
    """Generate at least approximately ``length`` characters of placeholder text."""
    length = max(1, int(length))
    if filler_type == "lorem":
        return _lorem(length)
    if filler_type == "chinese":
        return _chinese(length)
    raise ValueError(f"Unsupported filler type: {filler_type}")
