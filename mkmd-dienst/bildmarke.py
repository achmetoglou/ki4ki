#!/usr/bin/env python3
"""Rahmen um maschinell erzeugte Bildbeschreibungen im Markdown.

Das Format, fuer den Handweg (bildbeschreibung.py) und den n8n-Weg
(Ablaufplan 2, "Docling-Antwort auspacken") gleich:

    <!-- bildbeschreibung bild="3.1" seite="3" -->
    **Maschinell erzeugte Bildbeschreibung.**

    Die Abbildung zeigt ...
    <!-- /bildbeschreibung -->

Der Proxy liest Beschreibungen nicht als Beleg: veredeln.Dokument bietet
den Belegtext ohne sie (text, ueber entfernen()) und den Text mit ihnen
(text_mit_beschreibungen). Zitatpruefung, Seiten aus der Aufnahme und
Katalog nehmen den Belegtext; Zusammenfassungen nehmen den Text mit
Beschreibungen samt Hinweis - eine Zusammenfassung ist kein Beleg, und
worum es in den Abbildungen geht, gehoert in die Uebersicht. Gefunden wird
das Bild weiterhin (Wortverzeichnis, Vektorsuche lesen den ganzen Text).
"""
import re

ANFANG = "<!-- bildbeschreibung -->"          # Rahmen ohne Angaben
ENDE = "<!-- /bildbeschreibung -->"
HINWEIS = "**Maschinell erzeugte Bildbeschreibung.**"
BILD = "<!-- image -->"
# Docling setzt die Beschreibung direkt an die Bildmarke - je nach Fassung
# davor oder dahinter, dazwischen hoechstens Bildart und Bildunterschrift.
# Derselbe Satz weiter weg ist Dokumenttext und bleibt ungerahmt.
NAEHE = 500

KOPF = "<!-- bildbeschreibung"                  # Anfang mit oder ohne Angaben
_KOPF = KOPF
ANFANG_MUSTER = re.compile(r'<!-- bildbeschreibung((?: [a-z]+="[^"\n]*")*) -->')
_ANGABE = re.compile(r' ([a-z]+)="([^"\n]*)"')
_RAHMEN = re.compile(ANFANG_MUSTER.pattern + r".*?(?:" + re.escape(ENDE) + r"|\Z)", re.S)
_OHNE_HINWEIS = re.compile("(" + ANFANG_MUSTER.pattern + r")\n(?!" + re.escape(HINWEIS) + r")")
# Nummer in einer Bildunterschrift: "Bild 3.1: ...", "Abbildung 3-1 ...", "Fig. 12.3.4".
# Laengere Nummern ("Bild 3.1234") sind keine - nie ein abgeschnittenes "3".
# Trenner auch der Halbgeviertstrich ("3–1"). Ein Buchstabenanhang ("Fig. 3a",
# "Bild 3.1b") ist keine eigene Nummer: None statt eines falschen "3".
_NUMMER = re.compile(r"^\s*(?:Bild|Abbildung|Abb\.?|Figure|Fig\.?)\s*"
                     r"(\d{1,3}(?:[.\-–]\d{1,3}){0,3})(?![.\-–]?[\dA-Za-z])", re.I)
_TRENNER = re.compile(r"[\-–]")
_GUELTIGE_NUMMER = re.compile(r"^\d{1,3}(?:\.\d{1,3}){0,3}$")


def nummer(unterschrift):
    """Die Bildnummer einer Unterschrift ("3-1" und "3\u20131" werden "3.1") - oder None."""
    m = _NUMMER.match(unterschrift or "") if isinstance(unterschrift, str) else None
    return _TRENNER.sub(".", m.group(1)) if m else None


def anfang(bild=None, seite=None):
    """Der Rahmenanfang. Ungueltige Angaben fallen weg, statt den Rahmen zu verbiegen."""
    angaben = ""
    if isinstance(bild, str) and _GUELTIGE_NUMMER.match(bild):
        angaben += ' bild="%s"' % bild
    if isinstance(seite, int) and not isinstance(seite, bool) and seite > 0:
        angaben += ' seite="%d"' % seite
    return _KOPF + angaben + " -->"


def rahmen(text):
    """[{anfang, ende, bild, seite, inhalt}] - alle vollstaendigen Rahmen im Text.

    inhalt ohne den sichtbaren Hinweis. bild/seite None, wo sie fehlen.
    """
    aus = []
    for m in ANFANG_MUSTER.finditer(text or ""):
        e = text.find(ENDE, m.end())
        if e < 0:
            break
        nach = text.find(_KOPF, m.end())
        if 0 <= nach < e:
            continue                      # Rahmen ohne Ende - nicht zuordnen
        angaben = dict(_ANGABE.findall(m.group(1)))
        seite = angaben.get("seite")
        aus.append({"anfang": m.start(), "ende": e + len(ENDE),
                    "bild": angaben.get("bild"),
                    "seite": int(seite) if seite and seite.isdigit() else None,
                    "inhalt": text[m.end():e].replace(HINWEIS, "").strip()})
    return aus


def _muster(text):
    """Der Text als Muster, Zeilenumbrueche und Leerraum beliebig."""
    woerter = re.split(r"\s+", text.strip())
    return re.compile(r"\s+".join(re.escape(w) for w in woerter))


def _im_rahmen(md, pos):
    return md.rfind(_KOPF, 0, pos) > md.rfind(ENDE, 0, pos)


def _nah_am_bild(md, a, e):
    i = md.find(BILD)
    while i >= 0:
        j = i + len(BILD)
        abstand = a - j if j <= a else (i - e if i >= e else 0)
        if abstand <= NAEHE:
            return True
        i = md.find(BILD, i + 1)
    return False


def _suchen(md, muster, ab):
    for m in muster.finditer(md, ab):
        if not _im_rahmen(md, m.start()) and _nah_am_bild(md, m.start(), m.end()):
            return m
    return None


def markieren(md, texte):
    """(md, gesetzt, fehlend) - jede Beschreibung aus texte eingerahmt.

    texte in Dokumentreihenfolge (Docling-JSON, pictures): Zeichenketten oder
    {"text", "bild", "seite"} (bildbeschreibung.rahmenangaben) - dann traegt
    der Rahmen Nummer und Seite. Gesucht wird ab dem letzten Rahmen, sonst
    von vorn - so bekommen zwei gleiche Beschreibungen (zweimal dasselbe
    Logo) je ihren eigenen Rahmen. Was schon gerahmt ist, wird nicht noch
    einmal gerahmt. fehlend zaehlt, was nicht wiederzufinden war: lieber
    gezaehlt als still ungerahmt.
    """
    gesetzt = fehlend = 0
    ab = 0
    for eintrag in texte or []:
        angabe = eintrag if isinstance(eintrag, dict) else {"text": eintrag}
        text = angabe.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        kopf = anfang(angabe.get("bild"), angabe.get("seite"))
        muster = _muster(text)
        m = _suchen(md, muster, ab) or _suchen(md, muster, 0)
        if not m:
            if not any(_im_rahmen(md, t.start()) for t in muster.finditer(md)):
                fehlend += 1
            continue
        a, e = m.start(), m.end()
        md = md[:a] + kopf + "\n" + md[a:e] + "\n" + ENDE + md[e:]
        ab = e + len(kopf) + len(ENDE) + 2
        gesetzt += 1
    return md, gesetzt, fehlend


def beschriften(md):
    """Den sichtbaren Hinweis an den Anfang jedes Rahmens - einmal."""
    return _OHNE_HINWEIS.sub(lambda m: m.group(1) + "\n" + HINWEIS + "\n\n", md or "")


def entfernen(text):
    """Text ohne die gerahmten Beschreibungen (samt Rahmen und Hinweis).

    Ein Rahmen ohne Ende nimmt den Rest mit: lieber ein Stueck Text zu
    wenig als ein Satz des Bildmodells, der als Beleg durchgeht.
    """
    if not text or _KOPF not in text:
        return text
    return _RAHMEN.sub("", text)
