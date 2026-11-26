"""Hold results containing credentials or identifiers absent from the PR diff."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass

from columba.config import GuardConfig

EMAIL = re.compile(
    r'(?<![\w.+-])(?:"(?:[^"\\\r\n]|\\[^\r\n])+"|'
    r"\w[\w.!#$%&'*+/=?^{|}~-]*)@"
    r"((?:[^\W_](?:(?:[^\W_]|-)*[^\W_])?\.)+"
    r"(?:xn--[a-z0-9]+(?:-[a-z0-9]+)*|[^\W\d_]{2,}))(?![\w-])",
    re.IGNORECASE,
)
IBAN_PREFIX = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{2} *[0-9] *[0-9]")
IBAN_TAIL = re.compile(r"(?: *[A-Za-z0-9]){11,30}")
INTERNATIONAL_PHONE = re.compile(
    r"\+[ (\[]*[0-9](?:[ .()\[\]-]*[0-9]){7,14}[)\]]?(?![ .()\[\]-]*[0-9])"
)
SWISS_PHONE = re.compile(
    r"(?<![\w+])(?:"
    r"(?:0[0-9]{2}|\(0[0-9]{2}\))[ .-]?[0-9]{3}[ .-]?[0-9]{2}[ .-]?[0-9]{2}"
    r"|(?:0[0-9]{3}|\(0[0-9]{3}\))[ .-]?[0-9]{3}[ .-]?[0-9]{3}"
    r")(?![0-9])"
)
CREDENTIAL = re.compile(
    r"(?:gh[spou]_|github_pat_|sk-ant-)[A-Za-z0-9_-]+|-----BEGIN[ \t]+"
)


@dataclass(frozen=True)
class Hit:
    kind: str
    field: str


def _iban_checksum(value: str) -> int:
    remainder = 0
    for char in value[4:] + value[:4]:
        if char.isdigit():
            remainder = (10 * remainder + int(char)) % 97
        else:
            remainder = (100 * remainder + ord(char) - ord("A") + 10) % 97
    return remainder


def _ibans(value: str) -> Iterator[str]:
    for prefix in IBAN_PREFIX.finditer(value):
        tail = IBAN_TAIL.match(value, prefix.end())
        if tail is None:
            continue
        ibans = []
        for index in range(tail.end(), prefix.end(), -1):
            if value[index - 1] == " " or (
                index < len(value) and value[index].isascii() and value[index].isalnum()
            ):
                continue
            candidate = value[prefix.start() : index]
            compact = candidate.replace(" ", "").upper()
            if len(compact) < 15:
                break
            if _iban_checksum(compact) == 1:
                ibans.append(candidate)
        # A spaced IBAN can have a shorter checksum-valid prefix.
        if ibans:
            yield ibans[0]


def _phones(value: str) -> Iterator[str]:
    international = list(INTERNATIONAL_PHONE.finditer(value))
    for match in international:
        number = match[0]
        for opening, closing in ("()", "[]"):
            if number.endswith(closing) and number.count(closing) > number.count(
                opening
            ):
                number = number[:-1]
        yield number
    for match in SWISS_PHONE.finditer(value):
        if not any(m.start() <= match.start() < m.end() for m in international):
            yield match[0]


def scan(
    fields: Mapping[str, str],
    *,
    diff_text: str,
    secrets: Iterable[str],
    allowed_email_domains: Iterable[str] = GuardConfig().allowed_email_domains,
) -> list[Hit]:
    allowed_domains = {domain.casefold() for domain in allowed_email_domains}
    secret_values = tuple(secret for secret in secrets if secret)
    hits = []
    for field, value in fields.items():
        if any(secret in value for secret in secret_values) or CREDENTIAL.search(value):
            hits.append(Hit("credential", field))
        if any(
            match[1].casefold() not in allowed_domains and match[0] not in diff_text
            for match in EMAIL.finditer(value)
        ):
            hits.append(Hit("email", field))
        if any(iban not in diff_text for iban in _ibans(value)):
            hits.append(Hit("iban", field))
        if any(phone not in diff_text for phone in _phones(value)):
            hits.append(Hit("phone", field))
    return hits
