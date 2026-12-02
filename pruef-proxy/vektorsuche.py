#!/usr/bin/env python3
"""Mischweg (doku/MISCHWEG.md): die Treffer der Vektorsuche von AnythingLLM als zweite Quelle der
Bestandssuche. Das Wortverzeichnis findet oft zu schmal (Wortstaemme, englische Dokumente, Scans),
die Vektorsuche breiter, belegt aber schlechter.

Das Modell sieht nie das Vektorstueck, nur die echte Seite aus dem Seitenspeicher. Das Stueck dient
  allein dazu, die Seite zu finden; Belegpruefung und Links bleiben, wie sie sind.
In die Suche geht nur die Frage des Menschen: seltene Fachwoerter verwechselt die Vektorsuche mit
  haeufigen Nachbarn, angehaengter Text verfaelscht den Suchvektor (wortsuche.py).

Rein bis auf den Aufruf: den reicht der Proxy als `ruf` hinein (pruef_proxy._api).
"""
import hmac
import os
import re
import socket
import urllib.error

AN = (os.environ.get("KI4KI_VEKTOR_START") or "0") == "1"
PLAETZE = int(os.environ.get("KI4KI_VEKTOR_PLAETZE") or "4")
TOPN = int(os.environ.get("KI4KI_VEKTOR_TOPN") or "12")
SCHWELLE = float(os.environ.get("KI4KI_VEKTOR_SCHWELLE") or "0.25")
ZEIT = 10.0

_JSON_WEG = re.compile(r"^/api/v1/workspace/[^/]+(?:/thread/[^/]+)?/chat/?$")
_KOPF = re.compile(r"^\s*<document_metadata>.*?</document_metadata>\s*", re.S)
_MARKE = re.compile(r"\[Seite (\d{1,4})\]")
_ENDUNG = re.compile(r"\.(md|pdf|docx?|xlsx?|pptx?|txt|csv)$", re.I)
# Mehrere kurze Proben je Abschnitt: eine Trennung, ein Prozentzeichen oder eine Formel kostet nur die
# Probe, in der sie steht. Eine Probe zaehlt nur, wenn sie auf genau einer Seite steht (Kopfzeilen).
_PROBE = 24


def wunsch(pfad, kopfzeilen, leib, schluessel):
    """ki4ki_vektor der Anfrage: True/False nur im JSON-Weg /api/v1 mit dem Anlagen-Schluessel, sonst None.
    So misst ein Lauf B gegen BV, ohne dass ein Browser oder ein fremder Schluessel den Weg umstellt."""
    if not schluessel or not isinstance(leib, dict) or "ki4ki_vektor" not in leib:
        return None
    if not _JSON_WEG.match((pfad or "").split("?")[0]):
        return None
    kopf = ((kopfzeilen.get("Authorization") if kopfzeilen else None) or "").encode()
    if not hmac.compare_digest(kopf, ("Bearer " + schluessel).encode()):
        return None
    w = leib.get("ki4ki_vektor")
    if isinstance(w, str):
        return w.strip().lower() not in ("", "0", "false", "nein", "aus")
    return bool(w)


def an(wunsch_=None, vorgabe=None):
    """Mischweg fuer diese Anfrage: der Wunsch der Anfrage, sonst KI4KI_VEKTOR_START."""
    if wunsch_ is not None:
        return bool(wunsch_)
    return AN if vorgabe is None else bool(vorgabe)


def _flach(q):
    """vector-search liefert die Felder flach oder unter metadata."""
    q = q if isinstance(q, dict) else {}
    m = q.get("metadata") if isinstance(q.get("metadata"), dict) else {}
    try:
        wert = round(float(q.get("score")), 3)
    except (TypeError, ValueError):
        wert = None
    return {"titel": q.get("title") or m.get("title") or "", "score": wert, "text": str(q.get("text") or "")}


def suchen(ruf, slug, frage, zeit, topn=TOPN, schwelle=SCHWELLE):
    """(Treffer, Fehlercode) - Treffer [{titel, score, text}] in der Reihenfolge der Suche, Code None, "zeit",
    "status", "netz", "leer" oder "sonst". Wirft nie: jeder Fehler heisst weiter mit der Wortsuche."""
    if not ruf:
        return [], "sonst"
    if not slug or not (frage or "").strip():
        return [], "leer"
    if zeit is None or zeit <= 0:
        return [], "zeit"
    try:
        a = ruf("POST", "/api/v1/workspace/%s/vector-search" % slug,
                {"query": frage, "topN": topn, "scoreThreshold": schwelle}, timeout=min(ZEIT, zeit))
    except urllib.error.HTTPError:
        return [], "status"
    except urllib.error.URLError as e:
        return [], "zeit" if isinstance(e.reason, (socket.timeout, TimeoutError)) else "netz"
    except (socket.timeout, TimeoutError):
        return [], "zeit"
    except Exception:
        return [], "sonst"
    roh = a.get("results") if isinstance(a, dict) else None
    treffer = [t for t in (_flach(q) for q in (roh if isinstance(roh, list) else [])) if t["titel"]]
    return treffer, (None if treffer else "leer")


def _norm(text):
    t = (text or "").lower()
    t = re.sub(r"(\w)-\s+(\w)", r"\1\2", t)                 # Trennung am Zeilenende
    t = re.sub(r"(?<=\d)[.,](?=\d{3}(?!\d))", "", t)          # Tausenderpunkt: 1.000 = 1000
    return " ".join(re.findall(r"\w+", t))


def seiten_finden(stueck, seiten, marken=True):
    """Seiten (ab 1) eines Stuecks: ueber seine Lage im Seitentext - die Seite, auf der die meisten
    Proben eindeutig stehen. Gelingt das nicht und gelten die Marken (`marken`), aus den [Seite N]-Marken
    geschaetzt: Seite und Folgeseite. [] = nicht zuzuordnen, der Treffer wird verworfen.
    Die Marken sind GEDRUCKTE Seitenzahlen der Aufnahme (Docling). Seiten aus pdftotext zaehlen
      physisch - dort zeigte die Marke bei Vorspann-Seiten auf eine falsche Seite (_seitentexte_pdf)."""
    seiten = seiten or []
    rumpf = _KOPF.sub("", stueck or "", count=1)
    flach = [_norm(s) for s in seiten]
    menge = {}
    for teil in _MARKE.split(rumpf)[::2]:
        n = _norm(teil)
        if len(n) < _PROBE:
            continue
        stellen = {0, len(n) - _PROBE}
        stellen |= {i * (len(n) - _PROBE) // 4 for i in (1, 2, 3)}
        for probe in dict.fromkeys(n[i:i + _PROBE] for i in sorted(stellen)):
            wo = [i for i, s in enumerate(flach) if probe in s]
            if len(wo) == 1:
                menge[wo[0] + 1] = menge.get(wo[0] + 1, 0) + len(n)
    if menge:
        return [max(sorted(menge), key=lambda k: menge[k])]
    zahlen = [int(x) for x in _MARKE.findall(rumpf)] if marken else []
    if not zahlen:
        return []
    marken = zahlen
    von = marken[0] if re.match(r"\s*\[Seite \d", rumpf) else max(1, marken[0] - 1)
    return [n for n in (von, von + 1) if 0 < n <= len(seiten) and (seiten[n - 1] or "").strip()]


def bindung(frage, namen):
    """Nennt die Frage einen Kunden oder eine Auftragsnummer, gilt nur dessen Dokument: Vorhersage
    (name) -> bool. Sonst None - bei Fragen ueber mehrere Kunden gilt die Streuung der Bestandssuche."""
    import assistent
    if not assistent.nennt_kunde_oder_auftrag(frage, namen):
        return None
    auftraege = assistent._auftraege(frage)
    kunden = set()
    for n in namen or []:
        m = assistent._KUNDE_AUFTRAG.match(n or "")
        if m and m.group(2) in auftraege:
            kunden.add(m.group(1).lower())
    # Kunde ist nur, was im Kundenteil eines Namens mit Auftragsnummer steht - "Skript-DSC-Grundlagen"
    # traegt "DSC" an der Kundenstelle, ist aber kein Kunde (Pruefer R2).
    vorn = [k for k in (assistent._kunde_von(n) for n in namen or []) if k]
    if not kunden and not any(kunde and any(assistent.traegt_namensteil(k, [w]) for k in vorn)
                              for w, kunde in assistent.namensteile(frage, namen)):
        return None
    teile = assistent.bindende_namensteile(frage, namen)

    def passt(name):
        if teile and not assistent.traegt_namensteil(name, teile):
            return False
        if kunden and assistent._kunde_von(name) not in kunden:
            return False
        return bool(teile or kunden)
    return passt


def _ausser_kunde(frage, namen):
    """"Bei welchen Kunden ausser X ...": der genannte Kunde schliesst aus, er bindet nicht."""
    import assistent
    return any(kunde and assistent.ausgeschlossen(frage, w) for w, kunde in assistent.namensteile(frage, namen))


def folgefrage(frage, namen):
    """Haengt die Frage am vorigen Zug? Anschluss ("Und ..."), Rueckverweis ("dazu"), kurz ohne eigenen
    Gegenstand oder ein Dokument mit bestimmtem Artikel ("das Protokoll"). Nie eine Normfrage, eine
    allgemeine Fachfrage oder eine Frage ueber Kunden ("Bei welchen Kunden kam das vor?") - die meinen den
    Bestand, nicht den Faden (Pruefer R2: sie erbten Kunde und Frage des vorigen Zugs)."""
    import assistent
    f = frage or ""
    if assistent.normteile_der_frage(f) or assistent._NORM_OHNE_TEIL.search(f) \
            or assistent.allgemeine_fachfrage(f, namen) or assistent._querart(f):
        return False
    return bool(assistent._FOLGE_START.match(f) or assistent._RUECKVERWEIS.search(f)
                or assistent._ist_folgefrage(f) or assistent.ist_frage_an_ein_dokument(f))


def bezug(frage, namen, faden=None, vorige=None):
    import assistent
    if _ausser_kunde(frage, namen) or assistent.fragt_quer(frage, namen, faden):
        return None, frage
    # Eine Normbezeichnung ("ISO 527-2") ist kein Kunde, auch wenn Dateinamen sie tragen.
    eigen = bindung(assistent._NORM_OHNE_TEIL.sub(" ", assistent._NORMTEIL.sub(" ", frage or "")), namen)
    if eigen is not None:
        return eigen, frage
    if not (faden or vorige) or not folgefrage(frage, namen):
        return None, frage
    vorige_bindung = bindung(vorige, namen) if vorige and not _ausser_kunde(vorige, namen) else None
    faden_passt = faden_bindung(faden, namen) if faden else None
    kunde = faden_passt is not None
    if kunde:
        passt = faden_passt
    elif faden:
        passt = None
    else:
        passt = vorige_bindung
    if not faden and passt is None:
        return None, frage
    if vorige and vorige.strip() == (frage or "").strip():
        return passt, frage          # Vertiefung: die vorige Frage ist schon die Suchfrage
    if vorige and not (faden and not kunde and vorige_bindung is not None):
        return passt, "%s %s" % (vorige.strip(), frage)
    if faden:
        return passt, "%s %s" % (_ENDUNG.sub("", faden.strip()), frage)
    return passt, frage


def normfilter(frage, namen):
    """Fragt die Frage einen Normteil (und eine Ausgabe), kommen ueber die Vektorsuche nur dessen Dokumente,
    keine anderen Teile oder Ausgaben derselben Norm - wie bei _teil_wahl. Sonst None."""
    import assistent
    ziele = assistent.normteile_der_frage(frage)
    if not ziele:
        return None
    erlaubt, norm = set(), set()
    for nummer, teil in ziele:
        staerke = {k: assistent.norm_staerke_teil(frage, k, nummer, teil) for k in namen or []}
        beste = max(staerke.values() or [0])
        gleich = [k for k in namen if beste and staerke[k] == beste]
        erlaubt |= set(assistent.ausgabe_dokumente(frage, nummer, teil, gleich) if teil else gleich)
        norm |= {k for k in namen if assistent.norm_staerke_teil(frage, k, nummer, None) > 0}
    return lambda name: name in erlaubt or name not in norm


def normdokumente(frage, namen):
    """Die Dokumente der Norm, die die Frage nennt (norm_staerke > 0; bei Normteilen nur der Teil und die
    gemeinte Ausgabe wie normfilter). Fuer die gebundene Wortsuche: Normen liegen oft im Ordner eines anderen
    Kunden, die gefragte darf trotzdem kommen - ein Bericht, der sie nur zitiert, nicht."""
    import assistent
    if not assistent.normziele(frage):
        return set()
    teil = normfilter(frage, namen)
    return {n for n in namen or [] if assistent.norm_staerke(frage, n) > 0 and (teil is None or teil(n))}


def zulassen(passt, frage, namen):
    if passt is None:
        return None
    normen = normdokumente(frage, namen)
    teil = normfilter(frage, namen)
    kunde = kunden_dokumente(namen)

    def kern(name):
        return passt(name) or name in normen

    def durch(name):
        return (kern(name) or name not in kunde) and (teil is None or teil(name))
    durch.kern = kern
    return durch


_STELLE = re.compile(r"^[a-z][a-z0-9_]*-([^-_ .]+)")
_TRENNER = re.compile(r"[-_ .]+")


def _flach_name(name):
    import assistent
    return assistent._flach_mit_fugen(_ENDUNG.sub("", (name or "").strip()))


def _kundenteil(flach):
    """(Kundenstelle, Woerter dahinter bis zur Auftragsnummer) eines flachen Namens mit Auftragsnummer - sonst None."""
    import assistent
    m = assistent._KUNDE_AUFTRAG.match(flach)
    s = _STELLE.match(flach)
    if not m or not s or s.end() > m.end(1):
        return None
    return s.group(1), tuple(t for t in _TRENNER.split(m.group(1)[s.end():]) if t)


def _kundenbild(namen):
    """Aus den Namen mit Auftragsnummer: je Kundenstelle die Woerter dahinter, und die allgemeinen Woerter
    (Rechtsform u. a.: hinter mehr als einer Kundenstelle)."""
    rest, stellen_von = {}, {}
    for n in namen or []:
        k = _kundenteil(_flach_name(n))
        if k:
            rest.setdefault(k[0], set()).add(k[1])
            for t in k[1]:
                stellen_von.setdefault(t, set()).add(k[0])
    return rest, {t for t, st in stellen_von.items() if len(st) > 1}


def kunden_dokumente(namen):
    """Die Namen, die einem Kunden gehoeren: Kundenteil mit Auftragsnummer, oder an der Kundenstelle ein Wort, das
    bei einem Namen mit Auftragsnummer Kundenstelle ist ("Kunde-GmbH-Rahmenvertrag"). Der Wortbewerter
    (_namensteil_bewerter) entscheidet hier nicht: er nennt jedes Wort an der Kundenstelle Kunde ("Skript-..."),
    und Woerter auf seinen Listen fielen heraus - ein fremder Kunde waere dann zugelassen."""
    rest, _allg = _kundenbild(namen)
    aus = set()
    for n in namen or []:
        f = _flach_name(n)
        s = _STELLE.match(f)
        if _kundenteil(f) or (s and s.group(1) in rest):
            aus.add(n)
    return aus


def faden_bindung(faden, namen):
    k = _kundenteil(_flach_name(faden))
    if not k:
        return None
    rest, allgemein = _kundenbild(namen)

    def eigen(woerter):
        return [t for t in woerter if t not in allgemein and not t.isdigit()]
    stelle = k[0]
    allein = any(not eigen(r) for r in rest.get(stelle, ()))
    merkmal = None if allein or not eigen(k[1]) else eigen(k[1])[0]

    def passt(name):
        f = _flach_name(name)
        s = _STELLE.match(f)
        return bool(s) and s.group(1) == stelle and (merkmal is None or merkmal in _TRENNER.split(f))
    return passt


def _stamm(t):
    return _ENDUNG.sub("", (t or "").strip()).lower()


def kandidaten(treffer, namen, seiten_von, passt=None, schon=(), anzahl=10):
    """[(name, seite, seitentext)] in der Reihenfolge der Vektorsuche: nur Dokumente des Bereichs, passend
    zur Bindung, mit zugeordneter Seite, ohne schon gelieferte Seiten. seiten_von(name) -> (Seitentexte,
    Marken gelten) oder None (kein Recht, nicht lesbar). Gelesen wird nur, bis `anzahl` Seiten beisammen sind."""
    if anzahl <= 0:
        return []
    alle = set(namen or [])
    je_stamm = {}
    for n in namen or []:
        je_stamm.setdefault(_stamm(n), n)
    aus, gesehen = [], set(schon or ())
    for t in treffer or []:
        name = t["titel"] if t["titel"] in alle else je_stamm.get(_stamm(t["titel"]))
        if not name or (passt is not None and not passt(name)):
            continue
        gelesen = seiten_von(name)
        if not gelesen or not gelesen[0]:
            continue
        seiten, marken = gelesen
        for n in seiten_finden(t["text"], seiten, marken=marken):
            if (name, n) in gesehen:
                continue
            gesehen.add((name, n))
            aus.append((name, n, seiten[n - 1]))
            if len(aus) >= anzahl:
                return aus
    return aus


def einreihen(wort, vektor, plaetze=PLAETZE, schluessel=lambda e: (e[0], e[1])):
    """Wortsuche und Vektorsuche im Reissverschluss, Wortsuche zuerst, hoechstens `plaetze` aus der
    Vektorsuche. Ohne Worttreffer fuellt die Vektorsuche alle Plaetze (Rueckfall). Doppelte bleiben bei der
    Wortsuche. (Liste, Schluessel der Vektorplaetze) - nicht gekuerzt, das macht der Aufrufer."""
    wort = list(wort or [])
    if not vektor:
        return wort, set()
    belegt = {schluessel(e) for e in wort}
    v = []
    for e in vektor:
        k = schluessel(e)
        if k not in belegt:
            belegt.add(k)
            v.append(e)
    if wort:
        v = v[:plaetze]
    aus = []
    for i in range(max(len(wort), len(v))):
        aus += ([wort[i]] if i < len(wort) else []) + ([v[i]] if i < len(v) else [])
    return aus, {schluessel(e) for e in v}


class Vorrat(list):
    """Vektorseiten fuer eine Bestandssuche; `paare` = (Dokument, Seite) davon im Ergebnis, `genutzt` ihre Zahl."""
    genutzt = 0
    paare = ()
