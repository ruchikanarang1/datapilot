
import re


SENSITIVE_NAME_PATTERNS = [
    r"(^|_)(password|passwd|secret|token|api_key)(_|$)",
    r"(^|_)(email|e_mail)(_|$)",
    r"(^|_)(phone|mobile|telephone)(_|$)",
    r"(^|_)(ssn|social_security|passport)(_|$)",
    r"(^|_)(credit_card|card_number|cvv)(_|$)",
    r"(^|_)(bank_account|iban|account_number)(_|$)",
    r"(^|_)(date_of_birth|dob|birth_date)(_|$)",
    r"(^|_)(address|street_address)(_|$)",
    r"(^|_)(first_name|last_name|full_name)(_|$)",
    r"(^|_)(salary|compensation|income)(_|$)",
]

_PATTERNS = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in SENSITIVE_NAME_PATTERNS
]


def is_likely_sensitive(column_name: str) -> bool:
    normalized = column_name.strip().lower()

    return any(
        pattern.search(normalized)
        for pattern in _PATTERNS
    )
