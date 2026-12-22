"""Only address tokens can be restored, and only from the current local vault."""
import re

_PHONE = re.compile(
    r"(?<!\d)(?:(?:\+?91|0)[\s().-]*)?[6-9६-९௬-௯](?:[\s().-]*\d){9}(?!\d)"
)
_TOKEN = re.compile(r"\[ADDR_LINE_\d+\]")
_START = (
    r"(?:f[ \t]*lat|apartment|apt|unit|building|house|h\.?\s*no|plot|door|block|sector|"
    r"makaan|makan|ghar|gali|मकान|घर|फ्लैट|प्लॉट|गली|வீடு|கதவு|மனை|எண்)"
    r"\s*(?:number|no|num|नंबर|नं|संख्या|எண்)?[\s.#:/-]*[a-z]?[\s/-]*\d"
    r"|(?:address|pata|पता|முகவரி)\s*(?:[:=-]|is\b|hai\b|है)\s*"
    r"|[a-z][-/]\d{1,5}\b|#\s*\d{1,5}\b"
    r"|(?:\A|(?<=[:;\n]))[ \t]*\d{1,5}(?:[a-z]|[-/]\w+)?[ \t]*,(?=[ \t]*[^\W\d_])"
    r"|\d{1,5}(?:[a-z]|[-/]\w+)[ \t]+(?=[^\W\d_][^,;\n]{0,80}[,;])"
    r"|(?:[^\W\d_]+[ \t]+){1,4}(?:street|road|lane|marg|nagar|apartments?|society|colony|सड़क|தெரு)(?!\w)"
    r"|(?:#\s*)?\d{1,5}[a-z]?(?:[-/]\w+)?[ \t]+(?=[^\n,]{1,60}"
    r"(?:street|road|lane|marg|nagar|apartments?|society|colony|gali|सड़क|தெரு))"
)
_END = (
    # Postpositions follow the landmark name. Keep the preceding delimited clause intact.
    r"(?=[,;][ \t]*[^,;\n]{1,100}?(?:\b(?:ke[ \t]+paas|paas)\b|के[ \t]+पास))"
    r"|(?=[ \t,;:.-]*(?:\b(?:landmark|near|opp(?:osite)?|behind|next[ \t]+to|beside|"
    r"ke[ \t]+paas|paas|pin(?:[ \t]*code)?|phone|mobile|contact)\b|के[ \t]+पास|"
    r"नज़दीक|पिनकोड|அருகில்|அஞ்சல்|அடையாளம்|\b[1-9][0-9]{5}\b|\[PHONE_|\n|$))"
)
_ADDRESS = re.compile(r"(?<![\w/-])(?:" + _START + r").*?(?:" + _END + r")", re.I)


def mask_text(text: str, known_phone=None, known_address=None, *,
              detect_addresses=True) -> tuple[str, dict[str, str]]:
    vault = {}
    count = 0

    def phone(match):
        nonlocal count
        count += 1
        return f"[PHONE_{count}]"

    text = _PHONE.sub(phone, text)
    if known_phone:
        text = re.sub(re.escape(str(known_phone)), phone, text)
    spans = [match.span() for match in _ADDRESS.finditer(text)] if detect_addresses else []
    if known_address:
        literal = r"\s+".join(map(re.escape, known_address.strip().split()))
        if literal:
            spans.extend(match.span() for match in re.finditer(literal, text, re.I))

    # A saved address can be a prefix of a more complete address typed in chat.
    merged = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    pieces, offset = [], 0
    for index, (start, end) in enumerate(merged, start=1):
        token = f"[ADDR_LINE_{index}]"
        vault[token] = text[start:end]
        pieces.extend((text[offset:start], token))
        offset = end
    pieces.append(text[offset:])
    return "".join(pieces), vault


def unmask_for_customer_or_tms(text: str, vault: dict[str, str]) -> str:
    return _TOKEN.sub(lambda match: vault.get(match.group(), match.group()), text)


def assert_no_raw_pii(text: str, known_phone=None, known_address=None) -> None:
    if mask_text(text, known_phone, known_address)[0] != text:
        raise AssertionError("Raw PII detected")
