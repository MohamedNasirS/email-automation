"""Is this resume plainly from Pakistan, although it never says so?

`resume_nationality` lets a resume in when it does not state a nationality,
whatever its address or phone number. That is for Indians working in the Gulf:
a Dubai address says nothing about where somebody is from. An address in
Pakistan does, because Indians do not live there, so the desk treats that one
country differently (decided 26 December 2026).

Two things have to be true before a resume is refused here:

* the person's own address is in Pakistan, or two different signs point there;
* nothing on the resume is Indian.

One employer, client or reference in Pakistan is therefore never enough, and a
single mention of India, an Indian city or an Indian phone number keeps the
candidate. Turning away an Indian is the expensive mistake, so `_INDIAN` is
deliberately easy to satisfy.
"""
from __future__ import annotations

import re
from typing import List

_CITIES = (
    r"karachi|lahore|islamabad|rawalpindi|faisalabad|peshawar|multan|sialkot|gujranwala|quetta|"
    r"sargodha|bahawalpur|sukkur|larkana|abbottabad|mardan|swabi|mansehra|jhelum|chakwal|attock|"
    r"mianwali|sheikhupura|okara|jhang|vehari|khanewal|hafizabad|gilgit|"
    r"rahim\s+yar\s+khan|dera\s+(?:ghazi|ismail)\s+khan|mandi\s+bahauddin|toba\s+tek\s+singh"
)
# Punjab and Kashmir are left out: both countries have one.
_CITY = re.compile(rf"\b(?:{_CITIES})\b", re.IGNORECASE)
_PLACE = re.compile(
    rf"\b(?:pakistani?|sindh|balochistan|khyber\s+pakhtunkhwa|{_CITIES})\b", re.IGNORECASE)

#: The person's own address. "Company address" and the like do not match. It may
#: start on the line below its label, and one that ends in a comma carries on.
_OWN_ADDRESS = re.compile(
    r"^[ \t•*\-]*(?:(?:present|current|permanent|home|residential|postal|mailing|native)[ \t/&]*)*"
    r"(?:address|residence|domicile|home[ \t]?town)[ \t]*[:\-–—]+[ \t]*"
    r"(?:\r?\n(?![^\r\n]*:)[ \t]*)?"
    r"(?P<value>(?:[^\r\n]*,[ \t]*\r?\n){0,2}[^\r\n]*)",
    re.IGNORECASE | re.MULTILINE,
)
_BIRTHPLACE = re.compile(
    r"(?:place\s+of\s+birth|birth\s*place|\bborn\s+(?:in|at))\s*[:\-–—]?\s*(?P<value>[^\r\n]{0,60})",
    re.IGNORECASE,
)
_PHONE = re.compile(
    r"(?<!\d)(?:(?:\+|00)[ (]*92[\s\-().]*\d{2}"        # +92 300 1234567
    r"|923\d{9}(?!\d)"                                   # 923001234567
    r"|03[0-4]\d[ \-]?\d{3}[ \-]?\d{4}(?!\d))"           # 0300-1234567
)
#: The Pakistani identity card number.
_CNIC = re.compile(r"(?<!\d)\d{5}-\d{7}-\d(?!\d)")

_INDIAN = re.compile(
    r"\b(?:indians?|india|bharat|aadha?ar|"
    r"tamil\s*nadu|kerala|karnataka|andhra|telangana|maharashtra|gujarat|rajasthan|uttar\s+pradesh|"
    r"madhya\s+pradesh|himachal|bihar|jharkhand|west\s+bengal|odisha|orissa|assam|haryana|"
    r"uttarakhand|chhattisgarh|goa|"
    r"delhi|mumbai|bombay|chennai|madras|kolkata|calcutta|bengaluru|bangalore|ahmedabad|pune|jaipur|"
    r"lucknow|kanpur|varanasi|gorakhpur|agra|meerut|noida|gurgaon|gurugram|chandigarh|ludhiana|"
    r"amritsar|jalandhar|patiala|hoshiarpur|gurdaspur|kochi|cochin|ernakulam|trivandrum|"
    r"thiruvananthapuram|kollam|kottayam|thrissur|palakkad|malappuram|kozhikode|calicut|kannur|"
    r"kasaragod|madurai|trichy|tiruchirappalli|coimbatore|tirunelveli|thanjavur|vellore|"
    r"visakhapatnam|vijayawada|guntur|nellore|mysore|mysuru|mangalore|indore|bhopal|patna|siwan|"
    r"gopalganj|ranchi|jamshedpur|dhanbad|guwahati|siliguri|howrah|bhubaneswar|cuttack|surat|"
    r"vadodara|rajkot|nagpur|nashik|panaji|shimla|dehradun|srinagar|jammu|raipur|"
    # Hindi is left out: many Pakistanis in the Gulf list it.
    r"tamil|malayalam|telugu|kannada|marathi|konkani|odia|"
    r"cbse|icse|sslc|iti|pan\s+card)\b"
    r"|\bi\.\s?t\.\s?i\b"
    # There is a Hyderabad in Pakistan too.
    r"|\bhyderabad\b(?!\W{0,3}(?:sindh|pakistan))"
    r"|(?<!\d)(?:\+|00)[ (]*91[\s\-().]*\d"              # +91 98765 43210
    r"|(?<!\d)(?:0|91)?[ \-]?[6-9](?:[ \-]?\d){9}(?!\d)"  # 98765 43210, 987 654 3210
    r"|\b[A-Z]\d{7}\b",                                # an Indian passport: one letter, not two
    re.IGNORECASE,
)


def pakistan_signs(text: str) -> List[str]:
    """Why this resume is from Pakistan, or an empty list to leave it alone.

    The reasons are shown to staff and written to the log, so they name the kind
    of sign and never the address or number itself.
    """
    text = text or ""
    if not _PLACE.search(text) and not _PHONE.search(text) and not _CNIC.search(text):
        return []
    if _INDIAN.search(text):
        return []

    signs: List[str] = []
    own_address = any(_PLACE.search(m.group("value")) for m in _OWN_ADDRESS.finditer(text))
    if own_address:
        signs.append("home address in Pakistan")
    if any(_PLACE.search(m.group("value")) for m in _BIRTHPLACE.finditer(text)):
        signs.append("born in Pakistan")
    if _PHONE.search(text):
        signs.append("Pakistani phone number")
    if _CNIC.search(text):
        signs.append("Pakistani identity card number")

    # What is left once the address and birthplace have been counted. By name,
    # not by mention: the same page is often read twice.
    rest = _BIRTHPLACE.sub(" ", _OWN_ADDRESS.sub(" ", text))
    cities = {" ".join(m.group(0).lower().split()) for m in _CITY.finditer(rest)}
    if len(cities) > 1:
        signs += ["school or work in Pakistan", "more than one city in Pakistan"]
    elif _PLACE.search(rest):
        signs.append("school or work in Pakistan")

    return signs if own_address or len(signs) > 1 else []
