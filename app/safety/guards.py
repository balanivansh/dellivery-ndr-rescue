import re
import unicodedata


def is_stop_opt_out(text: str) -> bool:
    # Match a complete command so "stop" inside a complaint stays a conversation turn.
    command = " ".join(unicodedata.normalize("NFKC", text).split()).strip(" .,!?।").casefold()
    return bool(re.fullmatch(
        r"(?:please\s+)?(?:stop(?:\s+(?:all\s+)?(?:messages|messaging|texting|sms)(?: me)?)?"
        r"|unsubscribe(?: me)?|opt[ -]?out|(?:do not|don't) (?:contact|message|text) me"
        r"|messages? band karo|मैसेज बंद करो|संदेश बंद करें|செய்திகளை நிறுத்தவும்)(?: please)?",
        command,
    ))


def contains_forbidden_promise(reply_text: str) -> bool:
    return bool(re.search(
        r"%\s*off|percent\s+off|discount|refund|cash[\s-]*back|free[\s-]*(?:shipping|delivery)"
        r"|delivery (?:is |will be )?free|money back|paise wapas|muft delivery"
        r"|\b(?:we|i) (?:can |will )?guarantee (?:your )?delivery\b"
        r"|\b(?:express delivery|delivery time) (?:is |has been )?(?:guaranteed|confirmed)\b"
        r"|\b(?:we|i) (?:can|will) (?:arrange|provide|schedule) express delivery\b"
        r"|छूट|रिफ़?ंड|कैशबैक|पैसे वापस|मुफ़?्त|தள்ளுபடி|இலவச|பணத்தைத் திருப்ப|கேஷ்பேக்",
        unicodedata.normalize("NFKC", reply_text), re.I,
    ))
