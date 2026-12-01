"""Vérifie que chaque chiffre, date et heure de la réponse figure dans la source citée.

Le modèle peut mal recopier un montant ou citer la mauvaise source. Ici, aucune IA :
on extrait les valeurs de la réponse et on les cherche dans le texte des passages, en
tolérant les différences d'écriture (« 25 000 » = « 25.000 », « 15/12/2026 » =
« 15 décembre 2026 », « 10h » = « 10 heures », « 3 » = « trois »).
"""
import re
import unicodedata
from dataclasses import dataclass, field

from plico.retrieve import SearchResult

MONTHS = {
    "janvier": 1, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6, "juillet": 7,
    "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11, "decembre": 12,
}
_MONTH_RE = "janvier|f[ée]vrier|mars|avril|mai|juin|juillet|ao[uû]t|septembre|octobre|novembre|d[ée]cembre"
TEXT_DATE_RE = re.compile(rf"\b(\d{{1,2}})(?:er)?\s+({_MONTH_RE})(?:\s+(\d{{4}}))?\b", re.I)
NUMERIC_DATE_RE = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4}|\d{2})\b")
TIME_RE = re.compile(r"\b(\d{1,2})\s*(?:heures?|h)(?:\s*(\d{2}))?\b|\b(\d{1,2}):(\d{2})\b", re.I)
# Milliers séparés par espace, espace insécable ou point ; décimales après une virgule.
NUMBER_RE = re.compile(
    r"(?<![\w,.])(\d{1,3}(?:[   .]\d{3})+|\d+)(?:[,.](\d+))?(?!\d)(?![,.]\d)"
)
CITATION_RE = re.compile(r"\[(\d+(?:\s*[,;]\s*\d+)*)\]")
SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+|\n+")

STATUS_LABELS = {
    "ok": "vérifié dans la source citée",
    "other": "présent dans une autre source que celle citée",
    "uncited": "présent dans une source, mais la phrase n'a pas de citation",
    "missing": "introuvable dans les passages : à vérifier dans le PDF",
}


@dataclass(frozen=True)
class Check:
    text: str  # la valeur telle qu'écrite dans la réponse
    start: int  # position dans le texte de la réponse
    end: int
    kind: str  # "date", "heure" ou "nombre"
    status: str  # "ok", "other", "uncited" ou "missing"
    cited: list[int] = field(default_factory=list)  # sources citées dans la phrase
    found_in: list[int] = field(default_factory=list)  # sources qui contiennent la valeur


# --- Valeurs canoniques ------------------------------------------------------------


def _strip_accents(text: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn"
    )


def _year(value: str | None) -> int | None:
    if not value:
        return None
    year = int(value)
    return year + 2000 if year < 100 else year


def _canonical_number(integer: str, decimals: str | None) -> str:
    digits = str(int(re.sub(r"\D", "", integer)))
    decimals = (decimals or "").rstrip("0")
    return f"{digits}.{decimals}" if decimals else digits


def _french_words(n: int) -> list[str]:
    """Écritures en lettres de 0 à 99 (« trois », « vingt et un », « quatre vingt dix »)."""
    units = ["zero", "un", "deux", "trois", "quatre", "cinq", "six", "sept", "huit", "neuf",
             "dix", "onze", "douze", "treize", "quatorze", "quinze", "seize"]
    if n < 17:
        words = [units[n]]
    elif n < 20:
        words = [f"dix {units[n - 10]}"]
    else:
        tens, unit = divmod(n, 10)
        if tens in (7, 9):  # soixante-dix, quatre-vingt-dix
            base, unit = ("soixante" if tens == 7 else "quatre vingt"), unit + 10
            rest = _french_words(unit)[0]
            joiner = " et " if tens == 7 and unit == 11 else " "
            words = [f"{base}{joiner}{rest}"]
        else:
            base = {2: "vingt", 3: "trente", 4: "quarante", 5: "cinquante", 6: "soixante",
                    8: "quatre vingt"}[tens]
            if unit == 0:
                words = [base + ("s" if tens == 8 else "")]
            elif unit == 1 and tens != 8:
                words = [f"{base} et un"]
            else:
                words = [f"{base} {units[unit]}"]
    if words[0].endswith(" un") or words[0] == "un":
        words.append(words[0][:-2] + "une")
    return words


@dataclass
class _Values:
    dates: set[tuple[int, int, int | None]]
    times: set[tuple[int, int]]
    numbers: set[str]
    words: str  # texte en minuscules, sans accents ni tirets, pour les nombres en lettres


def _mask(text: str, start: int, end: int) -> str:
    return text[:start] + " " * (end - start) + text[end:]


def _extract(text: str) -> tuple[list[tuple[str, int, int, object]], str]:
    """Renvoie [(type, début, fin, valeur canonique)] et le texte une fois les valeurs masquées.

    Les dates et heures sont extraites d'abord puis masquées : le « 15 » d'une date
    n'est pas vérifié une seconde fois comme nombre.
    """
    found: list[tuple[str, int, int, object]] = []
    for match in TEXT_DATE_RE.finditer(text):
        month = MONTHS[_strip_accents(match.group(2).lower())]
        found.append(("date", *match.span(), (int(match.group(1)), month, _year(match.group(3)))))
    for match in NUMERIC_DATE_RE.finditer(text):
        day, month = int(match.group(1)), int(match.group(2))
        if 1 <= day <= 31 and 1 <= month <= 12:
            found.append(("date", *match.span(), (day, month, _year(match.group(3)))))
    for kind, start, end, _ in found:
        text = _mask(text, start, end)
    times = []
    for match in TIME_RE.finditer(text):
        hour = int(match.group(1) or match.group(3))
        minute = int(match.group(2) or match.group(4) or 0)
        if hour <= 23 and minute <= 59:
            times.append(("heure", *match.span(), (hour, minute)))
    for _, start, end, _ in times:
        text = _mask(text, start, end)
    found += times
    for match in NUMBER_RE.finditer(text):
        found.append(("nombre", *match.span(), _canonical_number(match.group(1), match.group(2))))
    return sorted(found, key=lambda item: item[1]), text


def extract_facts(text: str) -> list[tuple[str, object]]:
    """[(type, valeur canonique)] : dates (j, m, a|None), heures (h, m), nombres (texte)."""
    return [(kind, value) for kind, _start, _end, value in _extract(text)[0]]


def _source_values(source: SearchResult) -> _Values:
    text = f"{source.filename} {source.section or ''} {source.content}"
    values = _Values(set(), set(), set(), "")
    for kind, _start, _end, value in _extract(text)[0]:
        {"date": values.dates, "heure": values.times, "nombre": values.numbers}[kind].add(value)
    words = re.sub(r"[-'’]", " ", _strip_accents(text.lower()))
    values.words = " " + " ".join(re.findall(r"\w+", words)) + " "
    return values


def _contains(values: _Values, kind: str, value) -> bool:
    if kind == "date":
        day, month, year = value
        return any(
            d == day and m == month and (year is None or y is None or y == year)
            for d, m, y in values.dates
        )
    if kind == "heure":
        return value in values.times
    if value in values.numbers:
        return True
    # « trois (3) mois » est courant, mais parfois seule l'écriture en lettres existe.
    if value.isdigit() and int(value) < 100:
        return any(f" {word} " in values.words for word in _french_words(int(value)))
    return False


# --- Vérification de la réponse ----------------------------------------------------


def _sentences(text: str) -> list[tuple[int, int]]:
    spans, start = [], 0
    for match in SENTENCE_END_RE.finditer(text):
        spans.append((start, match.start()))
        start = match.end()
    spans.append((start, len(text)))
    return [(s, e) for s, e in spans if text[s:e].strip()]


def _citations(text: str, source_count: int) -> list[int]:
    numbers = []
    for group in CITATION_RE.findall(text):
        for value in re.split(r"[,;]", group):
            if 1 <= int(value) <= source_count and int(value) not in numbers:
                numbers.append(int(value))
    return numbers


def verify_answer(answer: str, sources: list[SearchResult]) -> list[Check]:
    if not sources:
        return []
    source_values = [_source_values(source) for source in sources]
    # Les marqueurs [1] sont masqués : leurs chiffres ne sont pas des valeurs à vérifier.
    masked = CITATION_RE.sub(lambda m: " " * len(m.group(0)), answer)
    facts, _ = _extract(masked)
    sentences = _sentences(answer)

    checks = []
    for kind, start, end, value in facts:
        index = next(i for i, (s, e) in enumerate(sentences) if start < e)
        s, e = sentences[index]
        cited = _citations(answer[s:e], len(sources))
        # « … 25 000 dirhams. [1] » : la citation placée après le point compte pour la phrase.
        if index + 1 < len(sentences):
            following = answer[sentences[index + 1][0]:sentences[index + 1][1]]
            leading = re.match(r"\s*(?:\[[\d\s,;]+\]\s*)+", following)
            if leading:
                cited += [n for n in _citations(leading.group(0), len(sources)) if n not in cited]
        found_in = [i for i, v in enumerate(source_values, 1) if _contains(v, kind, value)]
        if cited:
            status = "ok" if set(cited) & set(found_in) else ("other" if found_in else "missing")
        else:
            status = "uncited" if found_in else "missing"
        checks.append(Check(answer[start:end], start, end, kind, status, cited, found_in))
    return checks
