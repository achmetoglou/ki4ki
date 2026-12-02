"""Fragen INNERHALB eines Gespraechsfadens aus dem Faden-Dokument beantworten.

Hier: Die Frage wird NUR gegen die Seiten des Faden-Dokuments beantwortet.
  1. Seiten waehlen - woertlich, nach den tragenden Woertern der Frage
     (kein Modell, in Millisekunden).
  2. Das Modell antwortet AUSSCHLIESSLICH aus diesen Seiten, mit Seitenzahl
     und woertlichem Zitat je Aussage.
  3. Jedes Zitat wird gegen die Seite geprueft; nur geprueft wird verlinkt
     (gelb im Original). Ungepruefte Zitate werden als solche markiert.
  4. Trifft keine Seite, sagt die Anlage das - statt in fremde Dokumente
     auszuweichen (MTRAG: "unanswerable" ehrlich benennen).

Alle Funktionen hier sind reine Textfunktionen - ohne Modell, ohne Netz -
damit die Dialog-Testreihe sie deterministisch pruefen kann.
"""
import hashlib
import math
import re
from urllib.parse import quote, unquote

import assistent
import bildmarke
import fachglossar
import fusszeile
import tabellenzeilen
import wortsuche

HOECHSTENS_SEITEN = 6
ZEICHEN_JE_SEITE = 4000
MINDEST_SEITENLAENGE = 80        # kuerzer = Leerseite/Trenner, nicht werten

NICHTS = "Auf den gelesenen Seiten steht dazu nichts."


def _falte(s):
    return wortsuche._falte(s)


_KUERZEL = re.compile(r"(?<![\w\-])[A-ZÄÖÜ0-9]+(?:-[A-ZÄÖÜ0-9]+(?![a-zäöüß]))*(?![a-zäöüß])")
_NORMKUERZEL = {"din", "en", "iso", "iec", "vdi", "dvs", "astm", "vda"}
# Grundwoerter zusammengesetzter Pruefwoerter: "Zugversuch" sucht auch "Zugpruefung", "Zugkennwerte".
_PRUEFWORT = ("versuch", "prufung", "pruefung", "test", "kennwert", "eigenschaft")
_PRUEFWORT_FORMEN = ("versuch", "pruf", "pruef", "test", "kennw", "eigensch")
NORMNUMMER = re.compile(r" \d[\d ]* ")      # Suchwort einer Normnummer (" 11359 2 ")


def suchwoerter(frage, normnummern=True, englisch=False):
    """Die tragenden Woerter der Frage als Wortstaemme (gefaltet).
    """
    frage = frage or ""
    raus, nummern = [], []
    if normnummern:
        teile = assistent.normteile_der_frage(frage)
        nummern = [" %s %s " % t for t in teile]
        mit_teil = {n for n, _t in teile}
        nummern += [" %s " % m.group(1) for m in assistent._NORM_OHNE_TEIL.finditer(frage)
                    if m.group(1) not in mit_teil]
    funde, rest = [], list(frage)
    for m in _KUERZEL.finditer(frage):
        k = _kuerzel(m.group(0))
        # "POM-Chargen" bleibt ein Bindestrich-Wort (_gruppe); "PP-GF30-Proben": das Kuerzel mit Ziffer zaehlt.
        if k and (frage[m.end():m.end() + 1] != "-" or re.search(r"\d", m.group(0))):
            funde.append((m.start(), k))
            rest[m.start():m.end()] = " " * (m.end() - m.start())
    for m in re.finditer(r"[A-Za-zÄÖÜäöüß][A-Za-zÄÖÜäöüß\-]{3,}", "".join(rest)):
        w = m.group(0)
        stamm = _gruppe(w) if len([t for t in w.split("-") if t]) >= 2 else _familie(w)
        if englisch and stamm:
            stamm = "|".join(dict.fromkeys(stamm.split("|") + fachglossar.formen(w)))
        funde.append((m.start(), stamm))
    for _p, stamm in sorted(funde, key=lambda x: x[0]):
        if stamm and stamm not in raus:
            raus.append(stamm)
    return raus[:8] + list(dict.fromkeys(nummern))


def _kuerzel(w):
    """" tma " fuer ein Kuerzel aus drei Buchstaben oder mit Ziffer - sonst None (laengere
    Grossbuchstabenwoerter bleiben beim Stamm)."""
    zeichen = w.replace("-", "")
    if len(zeichen) < 3 or not re.search(r"[A-ZÄÖÜ]", w):
        return None
    if not re.search(r"\d", w) and len(zeichen) != 3:
        return None
    kl = w.lower()
    if kl in _NORMKUERZEL or kl in wortsuche.HAEUFIG or kl in assistent._FUELLWORT or kl in assistent._UNSPEZIFISCH:
        return None
    return " %s " % _falte(w)


def _familie(w):
    """Der Stamm, bei einem zusammengesetzten Pruefwort ("Zugversuch") dazu die Geschwister
    mit gleichem Bestimmungswort ("zugver|zugpruf|...|zugkennw"). Nur lange Formen - ein
    blosses "zug" traefe "zugleich", "zugrunde", "Zugang"."""
    stamm = _stamm(w)
    if not stamm:
        return None
    f = _falte(w).replace(" ", "")
    for g in _PRUEFWORT:
        i = f.find(g, 3)
        if i >= 3 and f[i + len(g):] in ("", "e", "en", "n", "s", "es"):
            vorn = f[:i]
            formen = [stamm] + [vorn + x for x in _PRUEFWORT_FORMEN if not (vorn + x).startswith(stamm)]
            return "|".join(dict.fromkeys(formen))
    return stamm


def _gruppe(w):
    teile = [t for t in w.split("-") if t]
    kunststoffe = assistent._kunststoffe(w)
    formen, quelle = [], []
    for i, t in enumerate(teile):
        f = _falte(t)
        if quelle and quelle[-1] == ("vor", i):
            continue
        if len(f) >= 4:
            if not _allerwelt(t) and _stamm(t):
                formen.append(_stamm(t))
                quelle.append(i)
        elif f in kunststoffe:
            formen.append(" %s " % f)
            quelle.append(i)
        elif i + 1 < len(teile):
            formen.append(" %s %s" % (f, _stamm(teile[i + 1]) or _falte(teile[i + 1])))
            quelle.append(("vor", i + 1))
        elif i:
            if quelle and quelle[-1] == i - 1:
                formen.pop()
                quelle.pop()
            formen.append(" %s %s" % (_falte(teile[i - 1]), f))
            quelle.append(i)
    if len(formen) > 2:
        behalten = sorted(sorted(range(len(formen)), key=lambda k: -len(formen[k].strip()))[:2])
        formen = [formen[k] for k in behalten]
    return "|".join(dict.fromkeys(formen)) or _stamm(w)


def gefaltet(text):
    """Seitentext fuer den Vergleich mit Suchwoertern - mit Rand, damit " pom " am Anfang trifft."""
    return " %s " % _falte(text)


def anzahl(g, term):
    """Wie oft ein Suchwort im gefalteten Text steht; bei "a|b" zaehlt die haeufigere Form."""
    return max(g.count(x) for x in term.split("|"))


def vollstaendig(g, term):
    """Stehen alle Formen eines Bindestrich-Worts im Text - "pom" UND "chargen", nicht nur "chargen"?"""
    formen = term.split("|")
    return len(formen) > 1 and all(x in g for x in formen)


def abwechselnd(a, b, schluessel=lambda e: e):
    """Die Eintraege von a und b im Wechsel, jeder nur einmal - zwei Reihenfolgen derselben Menge."""
    aus, gesehen, zeiger = [], set(), [0, 0]
    reihen = (a, b)
    k = 0
    while zeiger[0] < len(a) or zeiger[1] < len(b):
        reihe, i = reihen[k % 2], zeiger[k % 2]
        while i < len(reihe) and schluessel(reihe[i]) in gesehen:
            i += 1
        if i < len(reihe):
            aus.append(reihe[i])
            gesehen.add(schluessel(reihe[i]))
            i += 1
        zeiger[k % 2] = i
        k += 1
    return aus


def anzeige(terme):
    return ", ".join(" / ".join(x.strip() for x in t.split("|")) for t in terme)


_FRAGEFUELL = frozenset(x for w in """
woran worum wovon womit wodurch wofür worauf worin woraus worüber worunter wonach wozu wobei wogegen
woher wohin weshalb wieso weswegen inwiefern inwieweit
denen deren dessen derer
gehen geht ging gingen gegangen macht machte machten gemacht laufen läuft lief liefen gelaufen
soll sollte sollten gab gaben gegeben kommen kommt kam kamen gekommen gehabt worden geworden sein gewesen
brauchen braucht brauchte brauchten gelten gilt galt nennt nannte genannt heißt heißen liegt
konnte konnten musste mussten wollen wollte wollten
jeweils dabei dazu bisher schon damals genau eigentlich bereits besonders überhaupt insgesamt ebenfalls
außerdem zudem sonst wieder heraus daraus darin darauf darüber dafür dagegen danach daher deshalb
deswegen dadurch damit davon darum dahin etwa ungefähr konkret wirklich jemals zuletzt zuerst immer
selbst beide beiden beidem übrigen sowie anders
nach zwischen unter laut gegen ohne seit während wegen gegenüber innerhalb außerhalb bezüglich
hinsichtlich anhand mittels
zwei drei vier fünf sechs sieben acht neun zehn zwölf
gefunden herausgefunden finden findet fand regelt regeln geregelt unterscheidet unterscheiden
unterschied unterschiede untersucht untersuchen untersuchte untersuchten herauskam herausgekommen
""".split() for x in (_falte(w), wortsuche._falte_ae(w)))


def _stamm(w):
    f = _falte(w).replace(" ", "")
    if len(f) < 4:
        return None
    kl = w.lower()
    if (f in wortsuche.HAEUFIG or kl in wortsuche.HAEUFIG or f in _FRAGEFUELL
            or kl in assistent._UNSPEZIFISCH or kl in assistent._FUELLWORT):
        return None
    stamm = f[:6] if len(f) >= 8 else f
    return None if stamm in _UNSPEZIFISCH_STAEMME else stamm


def _allerwelt(teil):
    f = _falte(teil)
    for k in (f,) + tuple(f[:-len(e)] for e in ("en", "er", "es", "e", "n", "s") if f.endswith(e)):
        if k in wortsuche.HAEUFIG or k in assistent._UNSPEZIFISCH or k in assistent._FUELLWORT:
            return True
    return False


def _staemme(woerter):
    aus = set()
    for w in woerter:
        f = _falte(w).replace(" ", "")
        if len(f) >= 4:
            aus.add(f[:6] if len(f) >= 8 else f)
    return aus


_UNSPEZIFISCH_STAEMME = _staemme(assistent._UNSPEZIFISCH | set(wortsuche.HAEUFIG)) | {
    "kerner", "kernau", "kernfa", "wichti", "zentra", "haupta", "aussag", "ergebn"}


# Ueberschrift: kurze Zeile ohne Satzzeichen ("Ergebnis ist, dass ..." ist Fliesstext).
_KOPF = r"(?im)^[ \t#*]*(?:\d{1,2}(?:\.\d{1,2})*\.?[ \t]+)?(?:%s)\b[^\n.,;:!?]{0,60}:?[ \t]*$"
_FAZIT_KOPF = re.compile(_KOPF % r"zusammenfassung\w*|fazit|schlussfolgerung\w*|summary|conclusions?")
_ERGEBNIS_KOPF = re.compile(_KOPF % r"\w*ergebniss?e?|befunde?|auswertung(?=[^\n]*ergebnis)|diskussion|results?")
_RAHMEN_KOPF = re.compile(_KOPF % r"ausgangs\w+|aufgabenstellung|zielsetzung|einleitung|veranlassung|"
                                    r"probenmaterial|probenbeschreibung|untersuchungsumfang|leistungsumfang|"
                                    r"anwendungsbereich|scope|pr(?:ue|ü)fplan|sollwert\w*|"
                                    r"inhalt(?:sverzeichnis)?|table of contents|contents")
_LEITER = re.compile(r"(?m)(?:\.{4,}|…{2,}|\. \. \. )[ \t]*\d{1,4}[ \t]*$")
_VERZEICHNIS_ZEILE = re.compile(r"(?m)^[ \t]*\d{1,2}(?:\.\d{1,2})*\.?[ \t]+[^\d\n|]{2,80}?[ \t]+(\d{1,3})[ \t]*$")
_MESSWERT = re.compile(r"\d(?:[.,]\d+)?[ \t ]?(?:°C|%|K\b|MPa|GPa|kJ/m²|J/g|mW|Da\b|g/mol|kg/mol|"
                       r"min\b|mm\b|µm|nm\b|Pa\s?s|kN\b|N/mm²|g/10\s?min|cm³)")
_VERFAHREN = re.compile(r"\b(?:GPC|SEC|DSC|TGA|OIT|FT-?IR|REM|SEM|EDX|DMA)\b")


def ergebnis_rang(text, seite=0):
    """Wie sehr eine Seite Ergebnisse traegt: 3 Zusammenfassung/Fazit, 2 Ergebnisse/Befund,
    1 Messwerte (Zahlen mit Einheit, Tabelle, Verfahren), 0 sonst, -1 Inhaltsverzeichnis,
    Ausgangslage/Probenbeschreibung oder Deckblatt."""
    text = text or ""
    if len(_LEITER.findall(text)) >= 3 or _ist_verzeichnis(text):
        return -1
    if _FAZIT_KOPF.search(text):
        return 3
    if _ERGEBNIS_KOPF.search(text):
        return 2
    rahmen = bool(_RAHMEN_KOPF.search(text))
    werte = len(_MESSWERT.findall(text))
    if not rahmen and werte >= 3 and (werte >= 6 or _hat_tabelle(text) or _VERFAHREN.search(text)):
        return 1
    return -1 if rahmen or seite == 1 else 0


def _ist_verzeichnis(text):
    """Mindestens drei Zeilen "Nummer Titel Seitenzahl" mit steigender Seitenzahl."""
    zahlen = [int(z) for z in _VERZEICHNIS_ZEILE.findall(text)]
    return len(zahlen) >= 3 and zahlen == sorted(zahlen)


def ergebnisseiten(seiten, hoechstens=1):
    """Die Seiten mit Zusammenfassung oder Ergebnis-Ueberschrift, die staerkste zuerst."""
    rang = [(ergebnis_rang(t, i), i) for i, t in enumerate(seiten or [], 1)
            if len(t or "") >= MINDEST_SEITENLAENGE]
    return [i for r, i in sorted(rang, key=lambda x: -x[0]) if r >= 2][:hoechstens]


def _ergebnis_zuerst(gute, seiten, hoechstens):
    """Bei Ergebnisfragen: Treffer mit Ergebnissen vorn, dann die uebrigen Treffer, dann
    Ergebnisseiten ohne Suchwort neben einem Treffer (+-2 Seiten), Deckblatt und Rahmen zuletzt."""
    rang = {s: ergebnis_rang(seiten[s - 1], s) for s in gute}
    stark = sorted((s for s in gute if rang[s] > 0), key=lambda s: -rang[s])
    normal = [s for s in gute if rang[s] == 0]
    zusatz = []
    if len(stark) + len(normal) < hoechstens:
        nah = {i for s in gute for i in range(s - 2, s + 3) if 0 < i <= len(seiten)} - set(gute)
        for i in sorted(nah):
            if len(seiten[i - 1] or "") >= MINDEST_SEITENLAENGE:
                r = ergebnis_rang(seiten[i - 1], i)
                if r >= 2:
                    zusatz.append((r, i))
        zusatz = [i for _r, i in sorted(zusatz, key=lambda x: -x[0])]
    return (stark + normal + zusatz + [s for s in gute if rang[s] < 0])[:hoechstens]


def seiten_waehlen(frage, seiten, hoechstens=HOECHSTENS_SEITEN, ergebnis=None, englisch=False):
    """(Seitennummern, Suchstaemme) - die Seiten, auf denen die Frage am
    ehesten beantwortet wird. Leer, wenn kein tragendes Wort vorkommt.
    Ergebnisfrage (ohne `ergebnis` aus der Frage erkannt): Ergebnisseiten vorn."""
    terme = suchwoerter(frage, englisch=englisch)
    if not terme or not seiten:
        return [], terme
    nummern = [t for t in terme if NORMNUMMER.fullmatch(t)]
    terme = [t for t in terme if t not in nummern]
    if not terme:
        return [], terme
    gefaltet_ = [gefaltet(s) for s in seiten]
    n = len(seiten)
    df = {t: sum(1 for g in gefaltet_ if anzahl(g, t)) for t in terme + nummern}
    idf = {t: math.log((n + 1.0) / (df[t] + 1.0)) + 0.1 for t in terme + nummern}
    punkte = []
    for i, g in enumerate(gefaltet_):
        if len(g) - 2 < MINDEST_SEITENLAENGE:
            continue
        p, getroffen = 0.0, 0
        for t in terme:
            c = anzahl(g, t)
            if c:
                getroffen += 1
                # Beide Formen auf der Seite: kleiner Vorsprung, die Schwelle zaehlt weiter einmal.
                p += idf[t] * (1 + math.log(c) + (0.5 if vollstaendig(g, t) else 0))
        if getroffen:
            p += sum(idf[t] * (1 + math.log(anzahl(g, t))) for t in nummern if anzahl(g, t))
            punkte.append((getroffen, p, i + 1))
    # Erst die Seiten mit den MEISTEN verschiedenen Suchwoertern, dann nach
    # Gewicht - eine Seite, die drei Begriffe der Frage traegt, schlaegt
    # eine, die einen Begriff zwanzigmal nennt.
    punkte.sort(key=lambda x: (-x[0], -x[1]))
    mindest = max(1, (len(terme) + 2) // 3)
    gute = [s for g, p, s in punkte if g >= mindest]
    if ergebnis is None:
        ergebnis = assistent.fragt_nach_ergebnis(frage)
    if ergebnis and gute:
        return _ergebnis_zuerst(gute, seiten, hoechstens), terme
    return gute[:hoechstens], terme


_KUERZEL_TERM = re.compile(r" [a-z0-9]+(?: [a-z0-9]+)? ")


def nur_kuerzel_getroffen(terme, seitentexte):
    """Tragen die gewaehlten Seiten nur Kuerzel der Frage, kein Fachwort ("TMA" im Titel einer englischen
    Norm)? Kuerzel sind sprachfrei, Fachwoerter nicht - das ist der Sprachfall."""
    fach = [t for t in terme if not all(_KUERZEL_TERM.fullmatch(x) for x in t.split("|"))]
    if not seitentexte:
        return False
    return not any(anzahl(gefaltet(s), t) for s in seitentexte for t in fach)


_TABELLE_GEFRAGT = re.compile(r"tabelle", re.I)
_SEITENZAHL = re.compile(r"(?<![^\W\d_])(?:s\.|seiten?)\s*\d", re.I)
_TRENNZEILE = re.compile(r"\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*")


def ist_trennzeile(zeile):
    """Trennzeile einer Markdown-Tabelle wie "|---|---|", "---|---" oder "|:--|--:|"."""
    return "|" in zeile and bool(_TRENNZEILE.fullmatch(zeile))


def _hat_tabelle(text):
    zeilen = (text or "").splitlines()
    return any(ist_trennzeile(z) for z in zeilen) and any("|" in z and not ist_trennzeile(z) for z in zeilen)


def tabellenseiten(frage, seiten, hoechstens=HOECHSTENS_SEITEN):
    """Seitennummern fuer "Zeig mir die Tabelle" ohne Seitenzahl: die Seiten
    mit Markdown-Tabelle, bei kurzen Dokumenten alle. Sonst leer."""
    if not _TABELLE_GEFRAGT.search(frage or "") or _SEITENZAHL.search(frage or ""):
        return []
    if len(seiten) <= hoechstens:
        return list(range(1, len(seiten) + 1))
    return [i for i, s in enumerate(seiten, 1) if _hat_tabelle(s)][:hoechstens]


KENNWERT_REGEL = (
    "6. Die Frage zielt auf ZAHLENWERTE. Gib sie als Markdown-Tabelle mit den Spalten "
    "| Größe | Wert | Einheit | Messbedingung | Seite | aus. Steht die Messbedingung "
    "(Temperatur, Rate, Feuchte, Probekörper) nicht auf der Seite, schreibe in die "
    "Spalte genau: fehlt. Übernimm Werte und Einheiten wörtlich, rechne nichts um.\n")


def seite_fuer_auftrag(text, n, je_seite):
    text = text or ""
    if len(text) <= je_seite:
        return text
    import gespraech          # spaet: gespraech importiert dieses Modul
    return (text[:tabellenzeilen.weicher_schnitt(text, je_seite)].rstrip() + "\n"
            + gespraech.anlagen_notiz(gespraech.AUFTRAG_GEKUERZT_VERMERK % {"seite": n, "zeichen": je_seite}))


def auftrag(frage, titel, nummern, seiten, je_seite=ZEICHEN_JE_SEITE, modus="frage", vermerke="", regel_zusatz=""):
    regel = (
        "Du beantwortest eine Frage AUSSCHLIESSLICH aus den unten stehenden "
        "Seiten des Dokuments „%s“.\n"
        "Regeln:\n"
        "1. Nichts erfinden, nichts aus anderem Wissen ergänzen.\n"
        "2. Jede Aussage endet mit der Seitenangabe in Klammern, z. B. (S. 12).\n"
        "3. Belege die wichtigste Aussage je Punkt mit einem WÖRTLICHEN Zitat "
        "von der Seite in „…“ (höchstens 25 Wörter), gefolgt von (S. n).\n"
        "4. Steht die Antwort nicht auf diesen Seiten, schreibe genau: %s\n"
        "5. Antworte auf Deutsch, knapp; Zwischenüberschriften nur bei "
        "mehreren Punkten; keine Einleitung, keine Schlussfloskel.\n"
        % (titel, NICHTS))
    if modus == "kennwerte":
        regel += KENNWERT_REGEL
    if vermerke and regel_zusatz:
        regel += regel_zusatz
    teile = [regel, "FRAGE: %s" % frage.strip()] + (["DOKUMENT: „%s“ %s" % (titel, vermerke)] if vermerke else [])
    for n in nummern:
        if 0 < n <= len(seiten):
            teile.append("=== Seite %d ===\n%s" % (n, seite_fuer_auftrag(seiten[n - 1], n, je_seite)))
    return "\n\n".join(teile)


_ZITAT = re.compile(r"[„\"“]([^„“\"]{8,400}?)[“\"”]\s*\(\s*S\.?\s*(\d{1,4})\s*\)")
_SEITE = re.compile(r"\(\s*S\.?\s*(\d{1,4})\s*\)")


def _steht_auf(zitat, seitentext):
    """Steht das Zitat woertlich auf der Seite?

    Beide Seiten werden jeweils mit DERSELBEN Regel gefaltet, sonst waere
    der Vergleich wieder schief.
    """
    for falten in (_falte, wortsuche._falte_ae, _falte_ohne_trennung):
        teile = [falten(t) for t in _AUSLASSUNG.split(zitat or "")]
        teile = [t for t in teile if len(t.strip()) >= 8]
        if not teile:
            continue
        seite = falten(seitentext)
        if all(_ganz_auf(t, seite) for t in teile):
            return True
    return False


_TRENNUNG = re.compile(r"(?<=[^\W\d_])[-\u00ad\u2010\u2011]\s*(?=[^\W\d_])")


def _falte_ohne_trennung(text):
    """Wie _falte, nur ohne Trennstrich ZWISCHEN ZWEI BUCHSTABEN: Aus
    "Kunst-\\nstoff" im PDF und "Kunststoff" beim Modell wird dasselbe."""
    return _falte(_TRENNUNG.sub("", text or ""))


_AUSLASSUNG = re.compile(r"\[\s*(?:\.{2,}|…)\s*\]|\(\s*(?:\.{2,}|…)\s*\)"
                         r"|\s\.{3,}\s|\s…\s|\.{4,}|…")


def _ganz_auf(z, seite):
    """Steht der gefaltete Text z vollstaendig und am Stueck in seite?

    Bewusst streng: Steht mitten im Zitat eine Kopf- oder Fusszeile der
      Seite (Zitat ueber einen Seitenumbruch), wird es nicht gefunden. Das
      ist ein Fehlalarm, aber kein falscher Beleg - die Richtung, die sich
      verantworten laesst. Wie oft das vorkommt, ist ungemessen."""
    z = z.strip()
    return len(z) >= 8 and z in seite


def verlinken(text, schluessel, seiten, geprueft=None):
    """Zitate pruefen und verlinken. Rueckgabe (text, anzahl_geprueft,
    anzahl_ungeprueft). `geprueft` = Seitennummern, unter denen bei einem
    falsch genannten Blatt nachgesehen wird."""
    dq = quote(str(schluessel), safe="")
    zaehler = {"ok": 0, "nein": 0}
    kandidaten = list(geprueft or [])

    def _seite_finden(zitat, genannt):
        reihe = [genannt] + [s for s in kandidaten if s != genannt]
        for s in reihe:
            if 0 < s <= len(seiten) and _steht_auf(zitat, seiten[s - 1]):
                return s
        return None

    def _zitat(m):
        zitat, genannt = m.group(1).strip(), int(m.group(2))
        s = _seite_finden(zitat, genannt)
        if s:
            zaehler["ok"] += 1
            return "„%s“ [S. %d](/stelle?dok=%s&seite=%d&zitat=%s)" % (
                zitat, s, dq, s, quote(zitat[:400], safe=""))
        zaehler["nein"] += 1
        return "„%s“ %s" % (zitat, fusszeile.vermerk("", genannt, "zitat"))

    text = _ZITAT.sub(_zitat, text or "")

    def _seite(m):
        s = int(m.group(1))
        if 0 < s <= len(seiten):
            return "[S. %d](/stelle?dok=%s&seite=%d)" % (s, dq, s)
        return m.group(0)

    # Nur die noch unverlinkten (S. n) - die verlinkten stehen jetzt in [S. n](...)
    text = re.sub(r"(?<!\[)\(\s*S\.?\s*(\d{1,4})\s*\)", _seite, text)
    return text, zaehler["ok"], zaehler["nein"]


def vergleichs_auftrag(frage, aspekt, a, b, modus="vergleich", je_seite=3000, vermerke=None, regel_zusatz=""):
    ka, ta, na, sa = a
    kb, tb, nb, sb = b
    regel = (
        "Du vergleichst ZWEI Dokumente AUSSCHLIESSLICH anhand der unten stehenden Seiten.\n"
        "Regeln:\n"
        "1. Nichts erfinden, nichts aus anderem Wissen ergänzen.\n"
        "2. Antworte als Markdown-Tabelle: | Aspekt | %s | %s |%s. In jede Zelle gehört "
        "die Aussage UND die Seitenangabe in der Form (%s, S. 12) bzw. (%s, S. 7).\n"
        "3. Fehlt zu einem Aspekt in einem Dokument etwas, schreibe in die Zelle: nicht auf den geprüften Seiten.\n"
        "4. Nach der Tabelle höchstens drei Sätze Einordnung, jede mit Seitenangabe.\n"
        "5. Deutsch, knapp, keine Einleitung.\n"
        % (ka, kb, " Bewertung (Übereinstimmung / Widerspruch / nicht vergleichbar) |" if modus == "widerspruch" else "", ka, kb))
    if modus == "widerspruch":
        regel += ("6. Ein WIDERSPRUCH liegt nur vor, wenn beide Dokumente zur gleichen Größe unter "
                  "vergleichbaren Bedingungen Gegenteiliges sagen. Zitiere dann beide Stellen wörtlich in „…“.\n")
    vermerke = {k: v for k, v in (vermerke or {}).items() if v}
    if vermerke and regel_zusatz:
        regel += regel_zusatz
    teile = [regel, "FRAGE: %s" % frage.strip(), "ASPEKT: %s" % (aspekt or "allgemein: Ziel, Methode, Ergebnis")]
    for k, t, nummern, seiten in ((ka, ta, na, sa), (kb, tb, nb, sb)):
        teile.append("##### DOKUMENT %s — %s" % (k, t) + (("\n" + vermerke[k]) if k in vermerke else ""))
        for n in nummern:
            if 0 < n <= len(seiten):
                teile.append("=== %s, Seite %d ===\n%s" % (k, n, seite_fuer_auftrag(seiten[n - 1], n, je_seite)))
    return "\n\n".join(teile)


def _satz_davor(text, pos, hoechstens=300):
    """Die Aussage unmittelbar vor der Klammer.
    """
    anfang = -1
    for z in (". ", "\n", "! ", "? ", "\u2022 "):
        anfang = max(anfang, text.rfind(z, 0, pos))
    satz = text[max(anfang + 1, pos - hoechstens):pos]
    return re.sub(r"\s+", " ", satz).strip(" *:\u201e\u201c\"()")


# ---- Fundstelle fuer den Belegsprung ---------------------------------------
FUNDSTELLE_ZEICHEN = 200        # Adresse und Anzeige bleiben lesbar
_FUND_FENSTER = 40              # hoechstens so viele Woerter je Stelle
_FUND_TOKEN = re.compile(r"\d+(?:[.,]\d+)*|[^\W\d_]+")
# Satzende nur vor einem Satzanfang ("6.1 Form" trennt nicht), oder Leerzeile.
_FUND_SATZENDE = re.compile(r"(?<=[.!?])\s+(?=[A-ZÄÖÜ„\"(])|\n[ \t]*\n")
_FUND_MARKDOWN = re.compile(r"\*\*|__|`|\||:?-{3,}:?|^\s*#+\s*|^\s*(?:[-*•]|\d{1,2}[.)])\s+", re.M)
# Verweise der Aussage ("siehe S. 3", "Tabelle 7") sind keine Treffer.
_FUND_VERWEIS = re.compile(r"(?<![^\W\d_])(?:Nr\.?|Kapitel|Kap\.|Abschnitt|Tabelle|Tab\.|Abbildung|Abb\.|"
                           r"Bild|Seite|S\.|Anhang|Anlage)\s*\d+(?:[.\-\u2013]\d+)*")
# Die Einheit hinter der letzten Zahl ("45 MPa", "3,2 %", "1 mm/min").
_FUND_EINHEIT = re.compile(r"[ \t\u00a0]{0,2}(?:%|‰|°\s?[CF]?|[^\W\d_]{1,8}(?:/[^\W\d_]{1,8})?)")
# Zum Vergleich die ganze Einheit, auch "°C/min" (nicht nur "°C").
_FUND_MESSEINHEIT = re.compile(r"[ \t\u00a0]{0,2}((?:%|‰|°\s?[CFK]?|[^\W\d_]{1,8}(?![^\W\d_]))"
                               r"(?:\s?/\s?[^\W\d_]{1,8})?)")


def _fund_marke(wort):
    """Vergleichsform: Zahl mit Punkt statt Komma; Wort mit ausgeschriebenem
    Umlaut, ab sieben Zeichen auf sechs gekuerzt ("bevorzugte" = "bevorzugt").
    None fuer Fuellwoerter und Woerter unter drei Zeichen."""
    if wort[:1].isdigit():
        return wort.replace(",", ".")
    f = wortsuche._falte_ae(wort).replace(" ", "")
    if len(f) < 3 or f in wortsuche.HAEUFIG or wort.lower() in wortsuche.HAEUFIG:
        return None
    return f[:6] if len(f) >= 7 else f


def _fund_einheit(text, pos):
    m = _FUND_MESSEINHEIT.match(text, pos)
    return re.sub(r"\s", "", m.group(1)).lower() if m else None


def _ohne_markdown(text):
    return re.sub(r"\s+", " ", _FUND_MARKDOWN.sub(" ", text or "")).strip()


def fundstelle(satz, seitentext, zeichen=FUNDSTELLE_ZEICHEN):
    """Das Stueck der Seite, das die Aussage am dichtesten deckt - woertlich
    von der Seite, ohne Markdown, hoechstens `zeichen` lang. "" ohne Treffer.

    Das ist eine MARKIERHILFE, keine Pruefung. Ob die Aussage belegt ist,
      entscheidet _belegurteil vorher; hier wird nur die Stelle gesucht,
      die der Leser sehen soll."""
    ziel, einheit = {}, {}
    aussage = _FUND_VERWEIS.sub(" ", _ohne_markdown(satz))
    for m in _FUND_TOKEN.finditer(aussage):
        w = m.group(0)
        k = _fund_marke(w)
        if k:
            ziel[k] = max(ziel.get(k, 0), 2 if (k[:1].isdigit() or w[:1].isupper()) else 1)
            e = _fund_einheit(aussage, m.end()) if k[:1].isdigit() else None
            if e:
                einheit.setdefault(k, set()).add(e)
    if len(ziel) < 2 or not any(not k[:1].isdigit() for k in ziel):
        return ""
    text = seitentext or ""
    grenzen = [0] + [m.end() for m in _FUND_SATZENDE.finditer(text)] + [len(text)]
    beste = None                  # (gewicht, -spanne, a, b)
    for sa, sb in zip(grenzen, grenzen[1:]):
        toks = []
        for m in _FUND_TOKEN.finditer(text, sa, sb):
            k = _fund_marke(m.group(0))
            toks.append((m.start(), m.end(), k,
                         k in einheit and _fund_einheit(text, m.end()) in einheit[k]))
        for i, (a, _e, k, _p) in enumerate(toks):
            if k not in ziel:
                continue
            gesehen, passend = set(), set()
            for j in range(i, min(len(toks), i + _FUND_FENSTER)):
                kj = toks[j][2]
                if kj not in ziel:
                    continue
                gesehen.add(kj)
                if toks[j][3]:
                    passend.add(kj)
                gewicht = sum(ziel[x] for x in gesehen) + len(passend)
                if (len(gesehen) < 2 or gewicht < 3
                        or all(x[:1].isdigit() for x in gesehen)):
                    continue
                b = toks[j][1]
                if kj[:1].isdigit():
                    # Die Einheit gehoert zur Zahl - und zaehlt mit zur
                    # Spanne, damit "MPa Zugfestigkeit 45" nicht gleich
                    # kurz aussieht wie "Zugfestigkeit 45 MPa".
                    m = _FUND_EINHEIT.match(text, b)
                    b = m.end() if m else b
                kandidat = (gewicht, -(b - a), a, b)
                if beste is None or kandidat[:2] > beste[:2]:
                    beste = kandidat
    if beste is None:
        return ""
    _g, _s, a, b = beste
    stueck = _ohne_markdown(text[a:b])
    if len(stueck) > zeichen:
        stueck = stueck[:zeichen].rsplit(" ", 1)[0]
    return stueck.strip(" ,;:")


def verlinken_mehrfach(text, dokumente, schlicht=None):
    gesamt_ok, gesamt_nein = 0, 0
    aus = text or ""
    for kennung, (schluessel, seiten) in dokumente.items():
        dq = quote(str(schluessel), safe="")
        k = re.escape(kennung)
        zit = re.compile(r"[„\"“]([^„“\"]{8,400}?)[“\"”]\s*\(\s*%s\s*,\s*S\.?\s*(\d{1,4})\s*\)" % k)

        def _z(m, seiten=seiten, dq=dq):
            nonlocal gesamt_ok, gesamt_nein
            zitat, s = m.group(1).strip(), int(m.group(2))
            if not seiten:
                return "„%s“ %s" % (zitat, schlicht(kennung, s) if schlicht else "(%s, S. %d)" % (kennung, s))
            if 0 < s <= len(seiten) and _steht_auf(zitat, seiten[s - 1]):
                gesamt_ok += 1
                return "„%s“ [%s, S. %d](/stelle?dok=%s&seite=%d&zitat=%s)" % (
                    zitat, kennung, s, dq, s, quote(zitat[:400], safe=""))
            gesamt_nein += 1
            link = "/stelle?dok=%s&seite=%d" % (dq, s) if 0 < s <= len(seiten) else None
            return "„%s“ %s" % (zitat, fusszeile.vermerk(kennung, s, "zitat", link=link))
        aus = zit.sub(_z, aus)
        def _schlicht(m, seiten=seiten, dq=dq, kennung=kennung, quelle=aus):
            s = int(m.group(1))
            if not (0 < s <= len(seiten)):
                if not seiten:
                    return "[%s](/pdf/%s)" % (kennung, dq)
                # Ein Dokument mit Seiten, aber ohne diese: das sagen, nicht still streichen.
                return "[%s](/pdf/%s) (S. %d gibt es nicht)" % (kennung, dq, s)
            stelle = fundstelle(_satz_davor(quelle, m.start()), seiten[s - 1])
            anhang = ("&zitat=" + quote(stelle, safe="")) if stelle else ""
            return "[%s, S. %d](/stelle?dok=%s&seite=%d%s)" % (
                kennung, s, dq, s, anhang)

        aus = re.sub(r"(?<!\[)\(\s*%s\s*,\s*S\.?\s*(\d{1,4})\s*\)" % k,
                     _schlicht, aus)
    return aus, gesamt_ok, gesamt_nein


BILDBESCHREIBUNG_VERMERK = "KI-Bildbeschreibung"
_VERMERKE = ("nicht belegt", "Seite nicht bestätigt", "Sammelbeleg, nicht je Punkt geprüft",
             "nicht nachprüfbar", "nicht geprüft", "nicht wörtlich gefunden",
             "aus Zeitgründen nicht geprüft", "ungeprüft", fusszeile.VERMERK_WORT, fusszeile.VERMERK_WORT_ALT,
             BILDBESCHREIBUNG_VERMERK, "Bildbeschreibung")
# Jeder Link auf /stelle? oder /pdf/, auch "[S. 3](/stelle..)" ohne Dokumentnamen.
_PRUEF_LINK = re.compile(r"\[([^\[\]\n]{1,200})\]\((/stelle\?|/pdf/)[^)\s]*\)")
_LINK_SEITE = re.compile(r"(.+?)(?:\s*,\s*(?:S\.|Seite)|\s+S\.)\s*(\d{1,4})")
_NUR_SEITE = re.compile(r"(?:S\.|Seite)\s*\d{1,4}")
_PRUEF_VERMERK = re.compile(r"\(([^()\n]{1,200}?(?:\s\(\d{1,2}\))?),\s*S\.\s*(\d{1,4})\s*[—–\-,]\s*(?:dort\s+)?(?:%s)\)"
                            % "|".join(re.escape(v) for v in _VERMERKE))
_QUELLE_KORRIGIERT = re.compile(r"\s*\*\((?:Quelle|Seite) korrigiert\)\*")
_PRUEF_VERMERK_LINK = re.compile(r"\(\s*\[([^\[\]\n]{1,200}?),\s*(?:S\.|Seite)\s*(\d{1,4})\]\((?:/stelle\?|/pdf/)[^)\s]*\)"
                                 r"\s*[—–\-,]\s*(?:dort\s+)?(?:%s)\)" % "|".join(re.escape(v) for v in _VERMERKE))
_VERMERK_OHNE_BELEG = re.compile(r"[ \t]*%s" % re.escape(fusszeile.VERMERK_OHNE_BELEG))


def ohne_pruefauszeichnung(text, kuerzel_von=None):
    """Pruef-Links und -Vermerke auf die nackte Belegklammer zurueckbauen,
    damit vom Modell mitkopierte Klammern wieder durch die Pruefung laufen.

    Ein PDF-Link ohne Seite (ganzes Dokument) bleibt stehen.
    kuerzel_von: dict oder Funktion Name -> Kuerzel; ohne bleibt der Name.
    """
    if not text:
        return text or ""
    if kuerzel_von is None:
        def _k(n):
            return n
    elif callable(kuerzel_von):
        def _k(n):
            return kuerzel_von(n) or n
    else:
        def _k(n):
            return kuerzel_von.get(n) or n

    text = lang_beschriften(text)

    def _klammer(m):
        return "(%s, S. %s)" % (_k(m.group(1).strip()), m.group(2))

    def _link(m):
        t = m.group(1).strip()
        s = _LINK_SEITE.fullmatch(t)
        if s:
            return "(%s, S. %s)" % (_k(s.group(1).strip()), s.group(2))
        if m.group(2) == "/stelle?" or _NUR_SEITE.fullmatch(t):
            return t
        return m.group(0)               # ganzes Dokument, keine Seite
    # Der verlinkte Vermerk zuerst - _PRUEF_LINK machte sonst "((Name, S. n) – ...)" daraus.
    text = _PRUEF_VERMERK_LINK.sub(_klammer, text)
    text = _PRUEF_LINK.sub(_link, text)
    text = _PRUEF_VERMERK.sub(_klammer, text)
    text = _VERMERK_OHNE_BELEG.sub("", text)
    return ohne_legende(_QUELLE_KORRIGIERT.sub("", text))


# ---- Kurze Linktexte -------------------------------------------------------
_NORMREIHE = r"(?:DIN|EN|ISO|IEC|VDI|VDE|DVS|ASTM|ÖNORM|SN|BS|NF)"
_NORM = re.compile(r"(?<![A-Za-z0-9])(%s(?:[\s\-_]+%s)*)[\s\-_]+(\d{2,5})(?:[\-_](\d{1,2}))?(?!\d)"
                   % (_NORMREIHE, _NORMREIHE))
_KENNUNG = re.compile(r"(?<![A-Za-z0-9])([A-Z]{1,3})[-_ ](\d{2})[-_ ](\d{3,4})(?!\d)")
_AUFTRAGSNUMMER = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_FUELLWOERTER_TITEL = {"der", "die", "das", "des", "dem", "den", "und", "oder", "von", "vom", "fuer", "für",
                       "zu", "zum", "zur", "an", "am", "im", "in", "mit", "auf", "bei", "aus", "ein", "eine",
                       "the", "of", "and", "for", "to", "on"}
KURZNAME_ZEICHEN = 24


def _kurz_sauber(t):
    """Keine Zeichen, die Klammerbeleg oder Legende zerlegen wuerden."""
    return re.sub(r"\s+", " ", re.sub(r"[\[\](),;=·]", " ", t or "")).strip()


def _titelwoerter(titel):
    # Bindestrich zwischen Ziffern bleibt: "527-4" ist ein Wort.
    return [w for w in re.split(r"[\s_]+|(?<!\d)-+|-+(?!\d)", _kurz_sauber(titel)) if w]


def _kurz_kandidaten(titel, katalogtitel="", kategorie=""):
    """Kurznamen eines Dokuments, der bevorzugte zuerst - alles aus Titel,
    Katalog oder Kategorie, nichts erfunden."""
    stoff = " ".join(t for t in (katalogtitel, titel) if t)
    aus = []
    m = _NORM.search(stoff)
    if m:
        nummer = m.group(2) + ("-" + m.group(3) if m.group(3) else "")
        reihe = re.split(r"[\s\-_]+", m.group(1))
        aus += [nummer, "%s %s" % (reihe[-1], nummer), "%s %s" % (" ".join(reihe), nummer)]
    m = _KENNUNG.search(stoff)
    if m:
        aus.append("%s-%s-%s" % m.groups())
    art = (kategorie or "").split("/")[-1].strip()
    m = _AUFTRAGSNUMMER.search(titel or "") or _AUFTRAGSNUMMER.search(katalogtitel or "")
    if m and art and art.lower() != "sonstiges":
        aus.append("%s %s" % (art, m.group(1)))
    woerter = [w for w in _titelwoerter(titel or katalogtitel)
               if len(w) > 1 and w.lower() not in _FUELLWOERTER_TITEL]
    wahl = []
    for w in woerter[:3]:
        if len(" ".join(wahl + [w])) > KURZNAME_ZEICHEN:
            break
        wahl.append(w)
    if not wahl and woerter:
        wahl = [woerter[0][:KURZNAME_ZEICHEN]]
    if wahl:
        aus.append(" ".join(wahl))
    aus = [_kurz_sauber(a) for a in aus if _kurz_sauber(a)]
    gesehen, rein = set(), []
    for a in aus:
        if a.lower() not in gesehen:
            gesehen.add(a.lower())
            rein.append(a)
    return rein or ["Dokument"]


def kurznamen(dokumente, vergeben=()):
    """[(Titel, Katalogtitel, Kategorie)] -> je Dokument ein Kurzname,
    innerhalb der Liste eindeutig (ohne Ruecksicht auf Gross/Klein) und
    keiner aus `vergeben` (andere Namen, die schon im Text stehen)."""
    kand = [_kurz_kandidaten(*d) for d in dokumente]
    basis = [k[0] for k in kand]
    # Laengere Formen nur, wenn sie den Kern behalten ("ISO 527-4", nicht "ISO 527 Ausgabe").
    laenger = [[x for x in k[1:] if k[0].lower() in x.lower()] for k in kand]
    woerter = [_titelwoerter(d[0]) for d in dokumente]
    vergeben = {v.lower() for v in vergeben if v}
    aus = list(basis)

    def gruppen():
        g = {}
        for i, a in enumerate(aus):
            g.setdefault(a.lower(), []).append(i)
        return [v for k, v in g.items() if len(v) > 1 or k in vergeben]

    def eigen(i, g):
        andere = {w.lower() for j in g if j != i for w in woerter[j]}
        return [w for w in woerter[i] if w.lower() not in andere and w.lower() not in basis[i].lower()]

    def frei(neu):
        return len({n.lower() for n in neu}) == len(neu) and not any(n.lower() in vergeben for n in neu)

    # 1. Ein unterscheidendes Wort mit Ziffern (Jahr, Teil, Auftrag), wenn jedes eines hat.
    for g in gruppen():
        z = [[w for w in eigen(i, g) if any(c.isdigit() for c in w)] for i in g]
        if all(z):
            for i, zi in zip(g, z):
                aus[i] = "%s %s" % (basis[i], zi[0])
    # 2. Die laengere Form mit Normreihe ("ISO 527-4" / "ASTM 527-4").
    for g in gruppen():
        for s in range(max(len(laenger[i]) for i in g)):
            neu = [laenger[i][min(s, len(laenger[i]) - 1)] if laenger[i] else basis[i] for i in g]
            if frei(neu):
                for i, n in zip(g, neu):
                    aus[i] = n
                break
    # 3. Irgendein eigenes Wort, Zahlen zuerst.
    for g in gruppen():
        for i in g:
            e = sorted(eigen(i, g), key=lambda w: not any(c.isdigit() for c in w))
            if e:
                aus[i] = "%s %s" % (basis[i], e[0])
    for g in gruppen():
        basis_g = aus[g[0]]
        n = 1 if basis_g.lower() not in vergeben else 2
        for i in g:
            while True:
                neu = basis_g if n == 1 else "%s (%d)" % (basis_g, n)
                n += 1
                if neu.lower() not in vergeben and not any(neu.lower() == aus[j].lower() for j in range(len(aus))
                                                           if j not in g):
                    break
            aus[i] = neu
    return aus


_VERMERK_RUMPF = (r"(?:[—–]\s*(?:dort\s+)?(?:%s)\s*\)|\)\s*\*\((?:Quelle|Seite) korrigiert\)\*)"
                  % "|".join(re.escape(v) for v in _VERMERKE))


def _namensmuster(namen):
    return "|".join(re.escape(n) for n in sorted({n for n in namen if n}, key=len, reverse=True))


def _beleg_muster(namen):
    """(Link, Vermerk) - beide mit dem Namen als Gruppe 1, Trenner 2, Rest 3."""
    nm = _namensmuster(namen)
    link = re.compile(r"\[(%s)(\s*,\s*)((?:S\.|Seite)\s*\d{1,4}\]\(/stelle\?)" % nm)
    vermerk = re.compile(r"\((%s)(\s*,\s*)(S\.\s*\d{1,4}\s*%s)" % (nm, _VERMERK_RUMPF))
    return link, vermerk


def ohne_vermerke(text):
    text = _PRUEF_VERMERK_LINK.sub("", text or "")
    text = _PRUEF_VERMERK.sub("", text)
    return re.sub(fusszeile.VERMERK_KLAMMER, "", text)


def zitierte_namen(text, namen):
    """Die Namen aus `namen`, die als Beleg (Link oder Vermerk) im Text
    stehen - in der Reihenfolge ihres ersten Auftretens."""
    if not text or not _namensmuster(namen):
        return []
    link, vermerk = _beleg_muster(namen)
    funde = sorted([(m.start(), m.group(1)) for m in link.finditer(text)]
                   + [(m.start(), m.group(1)) for m in vermerk.finditer(text)])
    aus = []
    for _, n in funde:
        if n not in aus:
            aus.append(n)
    return aus


def kurz_marke(titel):
    """Pruefwert des Titels, der einen gekuerzten Link im Fuss erklaert."""
    return hashlib.sha1((titel or "").encode("utf-8")).hexdigest()[:8]


# Gekuerzte Belege tragen "&kurz=<Pruefwert des Titels>" - alte Antworten und Bildlisten nie.
_MARKE = "&kurz="
_KURZ_LINK = re.compile(r"\[(?:([^\[\]\n]{1,80}?)\s*,\s*)?((?:S\.|Seite)\s*\d{1,4})\]"
                        r"\((/stelle\?[^)\s]*?)&kurz=([0-9a-f]{8})\)")


def kurz_beschriften(text, kurz, titel=None):
    kurz = {n: k for n, k in (kurz or {}).items() if n and k is not None}
    if not text or not kurz:
        return text or ""
    titel = titel or {}
    nm = _namensmuster(kurz)
    link = re.compile(r"\[(%s)\s*,\s*((?:S\.|Seite)\s*\d{1,4})\]\((/stelle\?[^)\s]*)\)" % nm)
    _, vermerk = _beleg_muster(kurz)

    def _link(m):
        k = kurz[m.group(1)]
        return "[%s%s](%s%s%s)" % ((k + ", ") if k else "", m.group(2), m.group(3), _MARKE,
                                   kurz_marke(titel.get(m.group(1)) or m.group(1)))
    neu = link.sub(_link, text)

    def _vermerk(m):
        k = kurz[m.group(1)]
        return "(" + ((k + m.group(2)) if k else "") + m.group(3)
    return vermerk.sub(_vermerk, neu)


_FUSS_ZEILE = re.compile(r"(?m)^\*([^\n]*)\*[ \t]*$")

# Seit die Fusszeile keine Titel mehr nennt, steht "Kurzname = Titel" als
# Markdown-Referenzdefinition in der Antwort. Die zeigt keine Oberflaeche an
# (CommonMark: Definitionen erzeugen keine Ausgabe), sie reist aber mit dem
# Text in Verlauf und Protokoll - so findet der Rueckbau den Titel wieder.
# Ohne sie blieb im Verlauf "(Angebot 470123, S. 2)" stehen: Das Modell
#   schriebe den Kurznamen ab, und die Belegpruefung kennte kein Dokument dazu.
_LEGENDE = re.compile(r"(?m)^\[ki4ki-kurz-\d+\]: /kurz\?name=([^&\s]*)&titel=([^&\s]+)[ \t]*$")
_LEGENDE_WEG = re.compile(r"(?m)^\[ki4ki-kurz-\d+\]: /kurz\?\S*[ \t]*(?:\n|$)")


def legende_zeilen(paare):
    """[(Kurzname, Titel)] -> die unsichtbaren Zeilen; '' ohne Paare."""
    zeilen, gesehen = [], set()
    for kurz, titel in paare or []:
        if not titel or (kurz, titel) in gesehen:
            continue
        gesehen.add((kurz, titel))
        zeilen.append("[ki4ki-kurz-%d]: /kurz?name=%s&titel=%s"
                      % (len(zeilen) + 1, quote(kurz or "", safe=""), quote(titel, safe="")))
    return "\n".join(zeilen)


_ZAUN = re.compile(r"^\s{0,3}(```|~~~)")


def legende_anhaengen(text, legende):
    if not legende:
        return text
    return (text or "").rstrip("\n") + "\n\n" + legende


def _offener_zaun(zeilen):
    """Ist nach diesen Zeilen ein Codeblock offen?"""
    offen = None
    for z in zeilen:
        m = _ZAUN.match(z)
        if m:
            offen = None if offen == m.group(1) else (offen or m.group(1))
    return offen is not None


def legende_fehler(text):
    """'' wenn die Legende fehlt oder unsichtbar liegt: zusammenhaengend, nach
    einer Leerzeile, ausserhalb eines Codeblocks, danach nur noch Leerzeilen und
    kursive Fusszeilen. Sonst ein kurzer Grund (fuer die Tests)."""
    zeilen = (text or "").split("\n")
    idx = [i for i, z in enumerate(zeilen) if z.startswith("[ki4ki-kurz-")]
    if not idx:
        return ""
    if idx != list(range(idx[0], idx[-1] + 1)):
        return "auseinandergerissen"
    if idx[0] == 0 or zeilen[idx[0] - 1].strip():
        return "keine Leerzeile davor"
    if _offener_zaun(zeilen[:idx[0]]):
        return "in einem offenen Codeblock"
    if not all(_LEGENDE.match(zeilen[i]) for i in idx):
        return "Zeile nicht in Legendenform"
    rest = [z for z in zeilen[idx[-1] + 1:] if z.strip()]
    if not all(_FUSS_ZEILE.match(z) for z in rest):
        return "Text nach der Legende"
    return ""


def ohne_legende(text):
    """Der Text ohne die unsichtbare Legende - fuer Verlauf und Vergleich."""
    if not text or "[ki4ki-kurz-" not in text:
        return text or ""
    t = re.sub(r"\n{3,}", "\n\n", _LEGENDE_WEG.sub("", text))
    return t if text.endswith("\n") else t.rstrip("\n")


def _legende(text):
    """{Pruefwert: {Kurzname: Titel}} - aus der unsichtbaren Legende, bei
    alten Antworten aus der letzten Fusszeile ("Quelle: K = Titel; ...");
    ein Titel allein im Teil steht unter dem Kurznamen ""."""
    aus = {}
    for m in _LEGENDE.finditer(text or ""):
        t = unquote(m.group(2)).strip()
        if t:
            aus.setdefault(kurz_marke(t), {}).setdefault(unquote(m.group(1)).strip(), t)
    if aus:
        return aus
    zeilen = list(_FUSS_ZEILE.finditer(text or ""))
    if not zeilen:
        return aus
    for teil in zeilen[-1].group(1).split(" · "):
        m = re.match(r"(?:Quelle|durchsucht): (.+)$", teil)
        if not m:
            continue
        rest = m.group(1).strip()
        aus.setdefault(kurz_marke(rest), {}).setdefault("", rest)
        for e in rest.split("; "):
            k, _, t = e.partition(" = ")
            if t.strip() and k.strip():
                aus.setdefault(kurz_marke(t.strip()), {}).setdefault(k.strip(), t.strip())
    return aus


def lang_beschriften(text):
    if not text:
        return ""
    if _MARKE not in text and "[ki4ki-kurz-" not in text:
        return text
    legende = _legende(text)
    erkannt = {}

    def _link(m):
        k = (m.group(1) or "").strip()
        t = legende.get(m.group(4), {}).get(k)
        if not t:
            return m.group(0)
        erkannt.setdefault(k, set()).add(t)
        return "[%s, %s](%s)" % (t, m.group(2), m.group(3))
    text = _KURZ_LINK.sub(_link, text)
    if "" in erkannt:
        if len(erkannt) > 1 or len(erkannt[""]) > 1:
            return text
        t = next(iter(erkannt[""]))
        return re.sub(r"\((S\.\s*\d{1,4}\s*)(?=%s)" % _VERMERK_RUMPF, lambda m: "(%s, %s" % (t, m.group(1)), text)
    namen = {k: t for je in legende.values() for k, t in je.items() if k}
    if not namen or not (erkannt or _LEGENDE.search(text)):
        return text
    return re.sub(r"\((%s)(\s*,\s*S\.\s*\d{1,4}\s*)(?=%s)" % (_namensmuster(namen), _VERMERK_RUMPF),
                  lambda m: "(" + namen[m.group(1)] + m.group(2), text)


def uebersichtsseiten(seiten, hoechstens=4):
    """Seiten mit Zusammenfassung/Einleitung/Fazit - fuer Vergleiche ohne
    konkreten Aspekt."""
    marker = re.compile(r"(?im)^\s*(?:\d+(?:\.\d+)?\s+)?(?:Zusammenfassung|Kurzfassung|Abstract|Einleitung|"
                        r"Fazit|Schlussfolgerung(?:en)?|Ausblick|Summary|Conclusion)\b")
    aus = []
    for i, s in enumerate(seiten or [], 1):
        if len(s or "") >= MINDEST_SEITENLAENGE and marker.search(s or ""):
            aus.append(i)
        if len(aus) >= hoechstens:
            break
    return aus or [n for n in range(1, min(len(seiten or []), 3) + 1)]


def nichts_gefunden(titel, terme, frage=""):
    # Dem Menschen die Woerter zeigen, nicht die Wortstaemme ("kerner").
    woerter = [w for w in re.findall(r"[A-Za-zÄÖÜäöüß][A-Za-zÄÖÜäöüß\-]{3,}", frage or "")
               if any(x[:6].startswith(f.replace(" ", "")[:5]) for t in (terme or []) for f in t.split("|")
                      for x in [_falte(w).replace(" ", "")] + [_falte(p) for p in w.split("-")[1:]])]
    such = ", ".join(woerter[:4]) if woerter else (anzeige(terme[:4]) if terme else "deiner Frage")
    text = ("In **%s** finde ich zu %s nichts – gesucht wurde nur in diesem "
            "Dokument. Anders formulieren, ein anderes Dokument nennen (Kennung "
            "oder Verfasser) oder mit „im ganzen Bestand:“ überall suchen."
            % (titel, "„%s“" % such if terme else such))
    k = assistent.kontakt_zeile()
    if k:
        text += " *%s*" % k
    return text


_GESAMT = re.compile(
    r"^\s*(?:im\s+ganzen\s+bestand|im\s+gesamten\s+bestand|in\s+allen\s+"
    r"(?:dokumenten|arbeiten|dissertationen)|(?:ue|ü)berall|gesamtbestand)\s*[:,\-–]?\s*",
    re.I)
_ANDERE = re.compile(
    r"\b(?:andere[nrs]?|weitere[nrs]?|sonstige[nrs]?|alle[nrs]?)\s+"
    r"(?:arbeit(?:en)?|dokument(?:e|en)?|dissertation(?:en)?|quelle(?:n)?|"
    r"autor(?:en)?|verfasser)\b|\bim\s+bestand\b|\bgibt\s+es\s+(?:noch\s+)?(?:andere|weitere|mehr)\b",
    re.I)


def will_gesamtbestand(frage):
    """Will der Fragende ausdruecklich AUS dem Faden-Dokument heraus?
    Rueckgabe (True/False, bereinigte Frage)."""
    f = frage or ""
    m = _GESAMT.match(f)
    if m:
        return True, f[m.end():].strip() or f
    if _ANDERE.search(f):
        return True, f
    return False, f


# ---- Abbildungen aus Seitentexten --------------------------------------------
_ABB_MUSTER = re.compile(r"(?m)^\s*(?:Bild|Abbildung|Abb\.?|Figure|Fig\.?)\s*(\d{1,2}[.\-]\d{1,3})\b[:\s]*([^\n]{0,160})")
_VERZEICHNIS = re.compile(r"(?i)abbildungsverzeichnis|verzeichnis\s+der\s+abbildungen|list\s+of\s+figures|bildverzeichnis")


def _ist_verzeichnisseite(text, treffer):
    """Abbildungsverzeichnis: Ueberschrift oder viele Eintraege, die mit einer
    Seitenzahl enden ('2.1 Allgemeiner Spannungszustand ... 11')."""
    if _VERZEICHNIS.search(text or ""):
        return True
    if len(treffer) < 4:
        return False
    mit_zahl = sum(1 for m in treffer if re.search(r"(?:\.{2,}|\s)\s*\d{1,3}\s*$", m.group(2).strip()))
    return mit_zahl >= max(3, int(len(treffer) * 0.6))


def abbildungen_aus_seiten(seiten):
    aus, gesehen, nur_verzeichnis = [], {}, []
    for i, s in enumerate(seiten, 1):
        treffer = list(_ABB_MUSTER.finditer(s or ""))
        if not treffer:
            continue
        verzeichnis = _ist_verzeichnisseite(s, treffer)
        for m in treffer:
            n = m.group(1).replace("-", ".")
            u = re.sub(r"\s+", " ", m.group(2)).strip()
            if verzeichnis:
                u = re.sub(r"(?:\s*\.{2,}\s*|\s+)\d{1,3}\s*$", "", u).strip()
                if n not in gesehen:
                    nur_verzeichnis.append((n, i, u[:160]))
                continue
            if n in gesehen:
                continue
            gesehen[n] = len(aus)
            aus.append((n, i, u[:160]))
    # Nur im Verzeichnis gefunden: die Unterschrift im Text suchen
    for n, vz_seite, u in nur_verzeichnis:
        if n in gesehen:
            continue
        kern = _falte(u)[:40]
        seite = 0
        if len(kern) >= 15:
            for j in range(vz_seite, len(seiten)):
                if kern in _falte(seiten[j] or ""):
                    seite = j + 1
                    break
        gesehen[n] = len(aus)
        aus.append((n, seite or vz_seite, u))
    # nach Seite ordnen, damit die Liste dem Buch folgt
    aus.sort(key=lambda t: (t[1], [int(x) for x in re.findall(r"\d+", t[0])]))
    return aus


# ---- Bildarten aus dem Docling-Text (Bildklassifikation der Aufnahme) --------
_BILDKLASSEN = {
    "line chart": "Diagramm", "bar chart": "Diagramm", "pie chart": "Diagramm", "chart": "Diagramm", "plot": "Diagramm", "graph": "Diagramm",
    "flow chart": "Flussdiagramm", "flowchart": "Flussdiagramm",
    "engineering drawing": "Zeichnung", "technical drawing": "Zeichnung", "schematic": "Schema", "diagram": "Schema",
    "photograph": "Foto", "picture": "Foto", "natural image": "Foto", "screenshot from computer": "Bildschirmfoto", "screenshot": "Bildschirmfoto",
    "logo": "Logo", "icon": "Symbol", "table": "Tabelle", "geographical map": "Karte", "map": "Karte",
    "chemistry structure": "Strukturformel", "chemistry": "Strukturformel", "math formula": "Formel", "full page image": "ganzseitige Abbildung",
}
_BILDMARKE = re.compile(r"<!-- image -->\s*\n\s*([A-Za-z][A-Za-z /\-]{2,40})\s*\n")
_BILDUNTERSCHRIFT = re.compile(r"(?m)^\s*(?:Bild|Abbildung|Abb\.?|Figure|Fig\.?)\s*(\d{1,2}[.\-]\d{1,3})\b")


def bildbeschreibung_zu(text, nummer, seite):
    """Die beim Einlesen gerahmte Beschreibung des Bildmodells zur Abbildung
    `nummer` auf Seite `seite` - oder None.
    """
    gesucht = bildmarke.nummer("Bild " + str(nummer or "")) if nummer else None
    if not text or not gesucht or not isinstance(seite, int):
        return None
    treffer = [r for r in bildmarke.rahmen(text)
               if r["bild"] == gesucht and r["seite"] == seite and r["inhalt"]]
    return treffer[0]["inhalt"] if len(treffer) == 1 else None


def bildbeschreibungen_je_seite(text):
    """{seite: [(bild oder None, beschreibung)]} - alle gerahmten Beschreibungen
    des Bildmodells, die eine Seite tragen, in Textreihenfolge.

    Fuer "was zeigt Seite N" und Bildfragen: geliefert wird alles von DIESER
    Seite, es wird nichts einer einzelnen Abbildung zugeordnet - deshalb
    reicht seite= im Rahmen, auch ohne Nummer (Folien ohne Bildunterschrift).
    Rahmen ohne seite= (aeltere Fassungen) fallen weg.
    text ist der Bestandstext MIT Beschreibungen.
    """
    aus = {}
    for r in bildmarke.rahmen(text or ""):
        if r["seite"] and r["inhalt"]:
            aus.setdefault(r["seite"], []).append((r["bild"], r["inhalt"]))
    return aus


_BILDDING = (r"(?:bild(?:er|ern|es)?|fotos?|photos?|aufnahmen?|abbildung(?:en)?|abb\.|"
             r"grafik(?:en)?|diagramm(?:e|en)?|skizzen?|zeichnung(?:en)?|"
             r"pictures?|images?|slides?|figures?)\b")
# Zusammensetzungen ("Schliffbild", "Baustellenfotos") nur zusammen mit "zu sehen",
# "sieht man" - "Was steht im Leitbild?" ist keine Bildfrage.
_BILDDING_ZUS = r"(?:\w*(?:bild(?:er|ern|es)?|fotos?|aufnahmen?)\b|" + _BILDDING + ")"
_FOLIE_NR = r"folien?\s*\d+"
_ARTIKEL = r"(?:(?:der|die|das|den|dem|diese[rsnm]?|alle[nm]?|jede[rsnm]?|einzelnen|anderen|uebrigen|übrigen)\s+)"


def _bildfrage_muster(folie_frei):
    """Das Muster der Bildfrage. folie_frei: "Folie(n)" auch ohne Nummer (Praesentation)."""
    folie = r"folien?\b" if folie_frei else _FOLIE_NR
    folie_auf = r"auf\s+" + _ARTIKEL + r"{0,2}" + folie
    return re.compile(
        r"\b(?:"
        # "Was ist auf den Bildern zu sehen?", "Was ist auf Seite 3 abgebildet?"
        r"(?:was|wer|welche\w*)\b[^?.!]*?(?:\b(?:auf|in|im)\b[^?.!]*?\b(?:" + _BILDDING_ZUS + r"|seiten?\b|"
        + _FOLIE_NR + r")|" + folie_auf + r")[^?.!]*?\b(?:zu\s+sehen|zu\s+erkennen|abgebildet|drauf)\b|"
        # "dargestellt" nur mit Bild- oder Folienbezug
        r"(?:was|wer|welche\w*)\b[^?.!]*?(?:\b(?:auf|in|im)\b[^?.!]*?\b(?:" + _BILDDING_ZUS + r"|"
        + _FOLIE_NR + r")|" + folie_auf + r")[^?.!]*?\bdargestellt\b|"
        r"(?:was|wer)\s+(?:sieht|erkennt)\s+man\b[^?.!]*?\b(?:" + _BILDDING_ZUS + r"|seiten?\b|" + _FOLIE_NR + r"|"
        + folie_auf + r")|"
        # "Was ist auf den Bildern?", "Was ist auf den Folien 3 bis 5?"
        r"was\s+(?:ist|sind|steht|befindet\s+sich)\s+(?:denn\s+)?(?:(?:auf|in|im)\s+(?:\w+\s+){0,2}?" + _BILDDING
        + r"|" + folie_auf + r"|(?:auf|in)\s+" + _FOLIE_NR + r")|"
        # "Was zeigt Folie 12?", "Was zeigen die Folien?", "Was zeigt Seite 4?"
        r"was\s+zeig(?:t|en)\s+(?:(?:mir|uns|denn)\s+)?" + _ARTIKEL + r"?(?:\w+\s+)?(?:" + _BILDDING
        + r"|" + folie + r"|seite\b)|"
        # Auftrag: "Beschreib die Bilder in X", "Kannst du die Abbildungen beschreiben?" - nie "beschreibt"
        r"beschreib(?:e|en\s+sie)?\s+(?:(?:mir|uns|bitte|kurz|mal)\s+){0,3}" + _ARTIKEL + r"?(?:\w+\s+)?(?:"
        + _BILDDING + r"|" + folie + r")|"
        + _ARTIKEL + r"(?:\w+\s+)?(?:" + _BILDDING + r"|" + folie + r")(?:\s+[\w\-]+){0,4}?\s+beschreiben\b|"
        # "Worum geht es auf den Folien?" - nicht "worum geht es bei Folien aus PE"
        r"worum\s+geht\s+es\s+(?:auf|in|im)\s+" + _ARTIKEL + r"?(?:\w+\s+)?(?:" + _BILDDING + r"|" + folie + r")|"
        r"what\b[^?.!]*?\b(?:shown|depicted|visible|see)\b[^?.!]*?\b" + _BILDDING +
        r")", re.I)


_BILDFRAGE = _bildfrage_muster(False)
# Nennt die Frage die Praesentation selbst, meint "die Folien" deren Folien.
_PRAESENTATION_GENANNT = re.compile(r"\b(?:pr(?:ae|ä)sentation\w*|powerpoint|foliensatz|vortragsfolien|slides?)\b", re.I)
_BILDFRAGE_PRAESENTATION = _bildfrage_muster(True)


_GEFRAGTE_SEITEN = re.compile(r"\b(folien?|seiten?|slides?)\s+(\d{1,4})((?:\s*(?:-|–|bis|und|,)\s*\d{1,4})*)", re.I)
_EINHEIT_DANACH = re.compile(r"\s*(?:µm|μm|um|mm|cm|m|mikrometer|millimeter|%|°\s?c|°|grad|mpa|gpa|kpa|bar|"
                             r"kg|g|kn|n|j|min|h|s)(?![A-Za-zÄÖÜäöüß])", re.I)
SEITENBEREICH_HOECHSTENS = 50


def gefragte_seiten(frage):
    """Die Folien/Seiten, nach denen die Frage fragt: "Folie 12" -> {12}, "Folien 3 bis 5" -> {3, 4, 5}.
    Bildnummern ("Bild 3.1") sind keine Seiten. Keine Seite: eine Zahl mit Einheit dahinter, eine
    vierstellige hinter "Folie" (Jahreszahl). Ein Bereich ueber 50 Seiten heisst: keine Einschraenkung."""
    aus = set()
    f = frage or ""
    for m in _GEFRAGTE_SEITEN.finditer(f):
        if _EINHEIT_DANACH.match(f, m.end()):
            continue
        zahlen = [int(m.group(2))] + [int(x) for x in re.findall(r"\d{1,4}", m.group(3) or "")]
        if m.group(1).lower().startswith("folie") and any(z >= 1000 for z in zahlen):
            continue
        bereiche = re.findall(r"(-|–|bis|und|,)", m.group(3) or "")
        aus.add(zahlen[0])
        for (vorher, z), art in zip(zip(zahlen, zahlen[1:]), bereiche):
            if art in ("-", "–", "bis"):
                if z - vorher > SEITENBEREICH_HOECHSTENS:
                    return set()
                aus.update(range(vorher, z + 1) if z > vorher else (vorher, z))
            else:
                aus.add(z)
    return aus


def ist_bildfrage(frage, praesentation=False):
    """Fragt jemand, was auf Bildern, Fotos, Folien oder einer Seite zu SEHEN ist?

    praesentation: das Dokument der Frage ist eine Praesentation bzw. traegt Bilder
    ohne Bildunterschrift - dann meint "die Folien" auch ohne Nummer Folien."""
    muster = _BILDFRAGE_PRAESENTATION if praesentation or _PRAESENTATION_GENANNT.search(str(frage or "")) \
        else _BILDFRAGE
    return bool(frage) and bool(muster.search(str(frage)))


UEBERNOMMEN_AB = 3
_ALLERWELT = {"zeigt", "zeigen", "seite", "seiten", "folie", "folien", "abbildung", "abbildungen", "bilder",
              "bildern", "fotos", "dokument", "dokuments", "sieht", "erkennt", "erkennen", "darauf", "dargestellt",
              "abgebildet", "einer", "einem", "einen", "eines", "diese", "dieser", "dieses", "diesem", "welche",
              "werden", "wurde", "wurden", "sowie", "neben", "unter", "hinter", "zwischen", "maschinell", "erzeugte",
              "bildbeschreibung", "bildmodell", "einlesen"}
_VERWEISZEILE = re.compile(r"/(?:stelle|seitenbild|abbildung)\?")
_PLATZHALTER = re.compile(r"\[\[(?:SEITE|BILD):[^\]]*\]\]")


def _inhaltswoerter(text):
    return {w for w in re.findall(r"[a-z]{5,}", _falte(text or "")) if w not in _ALLERWELT}


def _eigener_text(antwort):
    """Die Antwort ohne Platzhalter, Seiten-/Bildbloecke und Zeilen mit Verweisen."""
    eigen = "\n".join(z for z in (antwort or "").split("\n") if not _VERWEISZEILE.search(z))
    return _PLATZHALTER.sub(" ", eigen)


# Satzende: Punkt, Ausrufe- oder Fragezeichen vor einem grossen Anfang - nicht nach
# einer Abkuerzung ("S. 4", "z. B.") und nicht vor einer Ziffer. Jede Zeile zaehlt fuer sich.
_SATZENDE = re.compile(r"(?<!\b[A-Za-z])(?<!\bca)(?<!\bNr)(?<!\bbzw)(?<!\bvgl)(?<!\busw)[.!?]+\s+(?=[A-ZÄÖÜ])")


def mehr_als_ein_satz(antwort):
    """Mehr als ein Satz (oder eine Zeile) mit mindestens zwei Woertern im eigenen Text der Antwort?"""
    teile = [t for z in _eigener_text(antwort).split("\n") for t in _SATZENDE.split(z)]
    return sum(1 for t in teile if len(re.findall(r"[A-Za-zÄÖÜäöüß]{2,}", t)) >= 2) > 1


# Woerter ohne Inhalt fuer aus_bildbeschreibung (Artikel, Hilfsverben); _ALLERWELT kommt dazu.
_BILD_FUELLWORT = {"eine", "einen", "einer", "eines", "einem", "sind", "wird", "haben", "auch", "sowie", "dabei",
                   "dass", "denn", "oder", "aber", "noch", "schon", "sehr"}
_TEILE_EINES_SATZES = re.compile(r"\s*(?:,|;|\bund\b)\s*", re.I)


def aus_bildbeschreibung(satz, beschreibungen):
    if not satz or not beschreibungen:
        return False
    dort = set(re.findall(r"[a-z]{4,}", _falte(" ".join(beschreibungen))))

    def gedeckt(w):
        return w in dort or any(d.startswith(w) or w.startswith(d) for d in dort if len(d) >= 4)
    alle_eigen, alle_gleich = 0, 0
    for teil in _TEILE_EINES_SATZES.split(satz):
        eigen = [w for w in re.findall(r"[a-z]{4,}", _falte(teil)) if w not in _ALLERWELT and w not in _BILD_FUELLWORT]
        fremd = [w for w in eigen if not gedeckt(w)]
        if len(fremd) > 1:
            return False
        alle_eigen += len(eigen)
        alle_gleich += len(eigen) - len(fremd)
    return alle_gleich >= 2 and 2 * alle_gleich >= alle_eigen


def beschreibung_uebernommen(antwort, beschreibungen, frage=""):
    """Traegt die Antwort Inhalt aus den gelieferten Bildbeschreibungen?"""
    if not antwort or not beschreibungen:
        return False
    eigen = _eigener_text(antwort)
    gemeinsam = _inhaltswoerter(eigen) & _inhaltswoerter(" ".join(beschreibungen)) - _inhaltswoerter(frage)
    return len(gemeinsam) >= UEBERNOMMEN_AB


def bildart(label):
    l = (label or "").strip().lower()
    for k in sorted(_BILDKLASSEN, key=len, reverse=True):
        if k in l:
            return _BILDKLASSEN[k]
    return ""


def bildarten_aus_text(text):
    aus, letzte = {}, None
    stellen = []
    for m in _BILDMARKE.finditer(text or ""):
        stellen.append((m.start(), "marke", bildart(m.group(1))))
    for m in _BILDUNTERSCHRIFT.finditer(text or ""):
        stellen.append((m.start(), "unterschrift", m.group(1).replace("-", ".")))
    stellen.sort()
    for _, art, wert in stellen:
        if art == "marke":
            letzte = wert or None
        else:
            if letzte and wert not in aus and letzte not in ("Logo", "Symbol"):
                aus[wert] = letzte
            letzte = None
    return aus
