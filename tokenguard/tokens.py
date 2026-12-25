"""Local token approximation. Neither GPT-6 nor Claude tokenizers are published,
so every number produced here is an estimate."""
_encoder = None


def _load():
    global _encoder
    if _encoder is None:
        try:
            import tiktoken
            _encoder = tiktoken.get_encoding("o200k_base")
        except Exception:
            _encoder = False
    return _encoder


def method():
    return "tiktoken:o200k_base(approx)" if _load() else "bytes/4(approx)"


def count(text):
    enc = _load()
    if enc:
        return len(enc.encode(text, disallowed_special=()))
    return (len(text.encode("utf-8")) + 3) // 4
