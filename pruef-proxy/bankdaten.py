#!/usr/bin/env python3
"""Ausgeblendet wird erst beim Leser (Datenstrom und Verlauf). Das Modell und
die Zitatpruefung sehen den Seitentext unveraendert - sonst passte kein
Zitat mehr zur Seite.

Erkannt wird nur, was sicher Bankdaten sind: eine IBAN mit der Laenge ihres
Landes und gueltiger Pruefziffer (Modulo 97); Kontonummer, BLZ und BIC nur
hinter ihrer Bezeichnung. Normnummern, Auftragsnummern und Messwerte bleiben.
"""
import os
import re
from urllib.parse import quote, unquote

AN = (os.environ.get("KI4KI_BANKDATEN_AUSBLENDEN") or "0") == "1"
ERSATZ = "[Bankverbindung ausgeblendet]"

# IBAN-Laenge je Land (Auswahl Europa); andere Laender werden nicht erkannt.
_LAENGE = {"DE": 22, "AT": 20, "CH": 21, "LI": 21, "NL": 18, "BE": 16, "LU": 20, "FR": 27, "IT": 27,
           "ES": 24, "PT": 25, "GB": 22, "IE": 22, "DK": 18, "SE": 24, "NO": 15, "FI": 18, "PL": 28,
           "CZ": 24, "SK": 24, "HU": 28, "SI": 19, "HR": 21, "GR": 27, "TR": 26, "RO": 24, "BG": 22,
           "EE": 20, "LV": 21, "LT": 20, "MT": 31, "CY": 28, "IS": 26}
_IBAN_ANFANG = re.compile(r"(?<![A-Za-z0-9])([A-Z]{2})\d{2}")
_TRENN = r"[ \t:|*]{0,6}"
_KONTO = re.compile(r"(?i:\b(?:konto(?:nummer|-?nr\.?)?|kto\.?(?:-?nr\.?)?))(%s)(\d(?:[ ]?\d){4,11})(?![\d])" % _TRENN)
_BLZ = re.compile(r"(?i:\b(?:blz|bankleitzahl))(%s)(\d{3}[ ]?\d{3}[ ]?\d{2})(?![\d])" % _TRENN)
_BIC = re.compile(r"(?i:\b(?:bic|swift(?:-code)?))(%s)([A-Z]{6}[A-Z0-9]{2}(?:[A-Z0-9]{3})?)(?![A-Za-z0-9])" % _TRENN)
_ZITAT = re.compile(r"(zitat=)([^&)\s\"']*)")


def iban_gueltig(s):
    s = re.sub(r"\s", "", s or "")
    if _LAENGE.get(s[:2]) != len(s) or not s.isalnum():
        return False
    return int("".join(str(int(c, 36)) for c in s[4:] + s[:4])) % 97 == 1


def _iban_ende(text, i, rest):
    """Ende einer IBAN ab i mit `rest` weiteren Zeichen - einzelne Leerzeichen
    dazwischen erlaubt. None, wenn es nicht genau aufgeht."""
    n, vorher_leer = 0, False
    while i < len(text) and n < rest:
        c = text[i]
        if c in " \u00a0" and not vorher_leer:
            vorher_leer = True
        elif c.isascii() and (c.isdigit() or c.isupper()):
            n, vorher_leer = n + 1, False
        else:
            break
        i += 1
    if n == rest and not (i < len(text) and text[i].isascii() and text[i].isalnum()):
        return i
    return None


def _ibans(text):
    stellen, i = [], 0
    for m in _IBAN_ANFANG.finditer(text):
        if m.start() < i or m.group(1) not in _LAENGE:
            continue
        ende = _iban_ende(text, m.end(), _LAENGE[m.group(1)] - 4)
        if ende and iban_gueltig(text[m.start():ende]):
            stellen.append((m.start(), ende))
            i = ende
    return stellen


def _rein(text):
    for a, e in reversed(_ibans(text)):
        text = text[:a] + ERSATZ + text[e:]
    for muster in (_KONTO, _BLZ, _BIC):
        text = muster.sub(lambda m: m.group(0)[:m.start(2) - m.start(0)] + ERSATZ, text)
    return text


def _zitat_neu(m):
    alt = unquote(m.group(2))
    neu = _rein(alt)
    return m.group(0) if neu == alt else m.group(1) + quote(neu, safe="")


def ausblenden(text, an=None):
    """Text fuer den Leser: Bankdaten durch ERSATZ ersetzt, auch im zitat= der Sprungziele.
    Bei ausgeschaltetem Schalter unveraendert."""
    if not (AN if an is None else an) or not isinstance(text, str) or not text:
        return text
    return _rein(_ZITAT.sub(_zitat_neu, text))
