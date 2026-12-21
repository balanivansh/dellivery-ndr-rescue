"""Only address tokens can be restored, and only from the current local vault."""
import re

_PHONE = re.compile(
    r"(?<!\d)(?:(?:\+?91|0)[\s().-]*)?[6-9६-९௬-௯](?:[\s().-]*\d){9}(?!\d)"
)
_TOKEN = re.compile(r"\[ADDR_LINE_\d+\]")
_START = (
    r"(?:flat|apartment|apt|unit|building|house|h\.?\s*no|plot|door|block|sector|"
    r"makaan|makan|ghar|gali|मकान|घर|फ्लैट|प्लॉट|गली|வீடு|கதவு|மனை|எண்)"
    r"\s*(?:number|no|num|नंबर|नं|संख्या|எண்)?[\s.#:/-]*[a-z]?[\s/-]*\d"
    r"|(?:address|pata|पता|முகவரி)\s*(?:[:=-]|is\b|hai\b|है)\s*"
    r"|[a-z][-/]\d{1,5}\b|#\s*\d{1,5}\b"
    r"|(?:[^\W\d_]+[ \t]+){1,4}(?:street|road|lane|marg|nagar|apartments?|society|colony|सड़क|தெரு)(?!\w)"
    r"|(?:#\s*)?\d{1,5}[a-z]?(?:[-/]\w+)?[ ,]+(?=[^\n,]{1,60}"
    r"(?:street|road|lane|marg|nagar|apartments?|society|colony|gali|सड़क|தெரு))"
)
_END = (
    r"(?=[ ,;.-]*(?:\b(?:near|opposite|behind|beside|landmark|opp|pin(?:code)?|"
    r"pincode|paas|phone|mobile|contact)\b|के पास|नज़दीक|पिनकोड|அருகில்|"
    r"அஞ்சல்|அடையாளம்|\d{6}(?!\d)|\[PHONE_|\n|$))"
)
_ADDRESS = re.compile(r"(?<!\w)(?:" + _START + r").*?" + _END, re.I)


def mask_text(text: str, known_phone=None, known_address=None) -> tuple[str, dict[str, str]]:
    vault = {}
    count = 0

    def phone(match):
        nonlocal count
        count += 1
        return f"[PHONE_{count}]"

    def address(match):
        token = f"[ADDR_LINE_{len(vault) + 1}]"
        vault[token] = match.group()
        return token

    text = _PHONE.sub(phone, text)
    if known_phone:
        text = re.sub(re.escape(str(known_phone)), phone, text)
    pattern = _ADDRESS
    if known_address:
        literal = r"\s+".join(map(re.escape, known_address.strip().split()))
        if literal:
            pattern = re.compile(literal + "|" + _ADDRESS.pattern, re.I)
    return pattern.sub(address, text), vault


def unmask_for_customer_or_tms(text: str, vault: dict[str, str]) -> str:
    return _TOKEN.sub(lambda match: vault.get(match.group(), match.group()), text)


def assert_no_raw_pii(text: str, known_phone=None, known_address=None) -> None:
    if mask_text(text, known_phone, known_address)[0] != text:
        raise AssertionError("Raw PII detected")
