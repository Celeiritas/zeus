"""The five check words of a registration (design §16.11 step 3): the phone's page and root each make them from the keys
of the sitting, and the owner types the phone's at {{PC}}. The same words mean that root holds the very keys the phone made.

SHA-256 over `zeus-root/words/v1\\n` and the canonical JSON of {"sitting", "keys": [{"action", "alg", "credentialId",
"publicKey", "userId"}, ...]}, the keys in the order of their action ids; five times 11 bits, from the front, each a line of
words.txt (2048 words, the page has the same file).
"""
import hashlib
import pkgutil

from . import canon

COUNT, BITS = 5, 11
FIELDS = ("action", "alg", "credentialId", "publicKey", "userId")


def word_list():
    words = pkgutil.get_data(__package__, "words.txt").decode("ascii").split()
    if len(set(words)) != 1 << BITS or len(words) != 1 << BITS:
        raise RuntimeError("words.txt is not 2048 different words")
    return words


def check_words(sitting, keys):
    """keys: rows with at least FIELDS (base64url text): what the page sent, and the user handle root gave for it, so that
    a gate that changed one on the way shows too."""
    rows = sorted(({f: k[f] for f in FIELDS} for k in keys), key=lambda k: k["action"])
    digest = hashlib.sha256(b"zeus-root/words/v1\n" + canon.canonical({"sitting": sitting, "keys": rows})).digest()
    n, words = int.from_bytes(digest, "big"), word_list()
    return [words[n >> (256 - BITS * (i + 1)) & (1 << BITS) - 1] for i in range(COUNT)]
