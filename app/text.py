"""Turns informal messages into plain English words for routing and search."""

import re
from difflib import SequenceMatcher

SHORTHAND = {
    "wats": "what", "wat": "what", "whats": "what", "u": "you", "r": "are", "pls": "please",
    "plz": "please", "net": "internet", "txt": "text", "txts": "text", "msg": "message",
    "msgs": "messages", "bal": "balance", "nite": "night", "slo": "slow", "topup": "top up",
    "wi": "wifi", "fi": "", "diff": "difference", "nvm": "",
    "cant": "cannot", "dont": "not", "doesnt": "not", "isnt": "not", "wont": "not",
    "didnt": "not", "arent": "not", "aint": "not", "wasnt": "not",
}

# Hindi in Latin letters, mixed with English. Sample language: confirm which
# languages are needed, then add one table for each.
HINDI = {
    "mera": "my", "meri": "my", "mere": "my", "kitna": "how much", "kitni": "how much",
    "kitne": "how much", "bacha": "left", "bachi": "left", "baki": "left", "paisa": "money",
    "paise": "money", "wapas": "back", "milega": "get", "milegi": "get", "kyu": "why",
    "kyun": "why", "kyon": "why", "zyada": "high", "jyada": "high", "itna": "so", "itni": "so",
    "nahi": "not", "nahin": "not", "nai": "not", "chal": "working", "chalta": "working",
    "chalu": "active", "band": "stop", "chahiye": "need", "chaiye": "need", "baat": "talk",
    "kisi": "someone", "insaan": "human", "kaise": "how", "kese": "how", "kab": "when",
    "kya": "what", "kaunsa": "which", "kaunsi": "which", "konsa": "which", "sasta": "cheapest",
    "sabse": "", "kho": "lost", "gaya": "", "gayi": "", "dusra": "second", "doosra": "second",
    "pehla": "first", "dikhao": "show", "dikha": "show", "bhejo": "send", "batao": "tell",
    "aur": "and", "haan": "yes", "dheere": "slow", "pichla": "previous", "pichle": "previous",
    "mahina": "month", "mahine": "month", "gaana": "music", "khatam": "finished", "toh": "then",
    "bhi": "also", "mujhe": "me", "muje": "me", "hai": "", "hain": "", "ho": "", "raha": "",
    "rahi": "", "rahe": "", "ka": "", "ki": "", "ke": "", "ko": "", "se": "", "mein": "",
    "karo": "", "kardo": "", "karna": "", "karni": "", "aa": "", "aaya": "",
}
WORDS = {**HINDI, **SHORTHAND}

STOPWORDS = set(
    "a about all also am an and any are as at be been but by can cannot could did do does for "
    "from get give go going got had has have hello hey hi how i if im in is it its just know like many "
    "me much my need no not now of ok on or our please show so some tell than thank thanks that the "
    "them then there these they thing this to up us want was we what when where which who why "
    "will with would yes you your "
    # When or how badly it happened, not what it is about.
    "very really since still again today yesterday tonight morning afternoon evening night "
    "make".split()
)

DEVICES = {
    "iphone": "iphone ios",
    "android": "android samsung galaxy pixel oneplus xiaomi redmi oppo vivo motorola",
}
ACCOUNT_TYPES = {"prepaid": "prepaid", "postpaid": "postpaid"}
# Filters handle these, so they say nothing about the subject.
FILTER_WORDS = {w for words in (*DEVICES.values(), *ACCOUNT_TYPES) for w in words.split()}
SIZE = re.compile(r"\d+gb")

FUZZY_RATIO = 0.8


def words(text: str) -> list[str]:
    text = re.sub(r"['’]", "", text.lower())
    text = re.sub(r"\b(pre|post)-paid\b", r"\1paid", text)
    text = re.sub(r"(\d+)\s*(?:gb|gigs?|g)\b", r"\1gb", text)
    return [w for word in re.findall(r"\w+", text) for w in WORDS.get(word, word).split()]


def stem(word: str) -> str:
    for ending in ("ing", "ed", "s"):
        if word.endswith(ending) and len(word) - len(ending) >= 3 and not word.endswith("ss"):
            return word[: -len(ending)]
    return word


def subject(text: str) -> list[str]:
    """The stems that say what a message is about."""
    return [stem(w) for w in words(text) if w not in STOPWORDS and w not in FILTER_WORDS]


def closest(word: str, vocabulary) -> str | None:
    """The known word this one is probably a typo of, if any."""
    if word in vocabulary:
        return word
    if len(word) < 4 or not word.isalpha():
        return None
    # Typos rarely change the first letter, but products do: SIM and eSIM.
    ratio, best = max(
        ((SequenceMatcher(None, word, k).ratio(), k) for k in vocabulary if k[0] == word[0]),
        default=(0, None),
    )
    return best if ratio >= FUZZY_RATIO else None


def find_details(text: str) -> dict[str, str]:
    """Phone, account type and data size, when the message names exactly one."""
    said = words(text)
    options = {
        "device": [k for k, names in DEVICES.items() if set(names.split()) & set(said)],
        "account_type": [k for k in ACCOUNT_TYPES if k in said],
        "size": list(dict.fromkeys(w for w in said if SIZE.fullmatch(w))),
    }
    return {name: found[0] for name, found in options.items() if len(found) == 1}
