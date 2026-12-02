#!/usr/bin/env python3
"""
Pruef-Proxy - die Belegpruefung direkt in der AnythingLLM-Oberflaeche.

Bisher lief die Pruefung in einem eigenen Fenster. Das ist fuer Netzwerk-
partner das falsche Gefaess: Niemand oeffnet zwei Reiter. Also derselbe
Kniff, den dieser Stack schon zwischen AnythingLLM und Ollama benutzt
(nothink-proxy), nur eine Etage hoeher.

    Browser  ->  Pruef-Proxy  ->  AnythingLLM  ->  Ollama
                      |
                      +-- faengt die Antwort ab, schlaegt jedes Zitat
                          im Quelltext nach, setzt den Original-Wortlaut
                          ein und haengt Dokument + Seite als Verweis an.

Alles andere - Oberflaeche, Anmeldung, Einstellungen - wird unveraendert
durchgereicht. AnythingLLM selbst bleibt unangetastet (kein Fork).

  ./pruef_proxy.py                hoert auf 0.0.0.0:3000, reicht an :3001
  ./pruef_proxy.py --port 3000 --ziel http://127.0.0.1:3001
"""
import argparse
import glob
import binascii
import hashlib
import hmac
import html
import json
import namen as namen_pruefen
import os
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata
import threading
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import assistent
import absicht
import fachglossar
import fadenfrage
import gespraech as gespraechsmodus   # nicht 'gespraech': so heisst die Faden-Kennung in _chat
import metadaten
import stoerfall
import tabellenzeilen
import belegleser
import pruefungskatalog
import rolle
import kategorie
import mehrstufig
import pdfstelle
import schluessel
import pruefprotokoll
import veredeln
import wortsuche
import anhang
import bankdaten
import ollamaruf
import fusszeile
import messung
import frist
import vektorsuche

ZIEL = os.environ.get("KI4KI_ZIEL") or "http://127.0.0.1:3001"

# ============================================================================
#  KI4KI-BEREICH-HEILEN: Ein NEU angelegter Arbeitsbereich bekommt sofort die
#  gepruef-ten Werte (Prompt, Modus "query", topN/Schwelle/Verlauf/Temperatur)
#  - egal ob per Skript oder per Klick in der Oberflaeche. So ist jeder neue
#  Bereich von Geburt an beleg-faehig. BESTEHENDE Bereiche werden NIE
#  angefasst (der Haken sitzt nur am Anlegen). Fehlt der API-Schluessel oder
#  steht KI4KI_BEREICH_HEILEN=0, laeuft das Anlegen unveraendert durch.
# ============================================================================
API_SCHLUESSEL = (os.environ.get("KI4KI_API_KEY") or "").strip()
BEREICH_HEILEN = (os.environ.get("KI4KI_BEREICH_HEILEN", "1") != "0")
ROLLE_GLAETTEN = (os.environ.get("KI4KI_ROLLE_GLAETTEN", "1") != "0")   # Rolle vom Modell formulieren lassen
SYSTEMPROMPT_DATEI = (os.environ.get("KI4KI_SYSTEMPROMPT")
                      or "/systemprompt.txt")
# Eigene Fassung des Kern-Prompts, die ein Update NICHT anfasst.
#   systemprompt.txt liegt im Repo - wer sie auf dem Server aendert, verliert
#   die Aenderung beim naechsten git pull (oder aktualisiere.sh bricht ab).
#   Diese Datei liegt dagegen im Datenordner neben den Bereichen und hat
#   Vorrang. Gibt es sie nicht, aendert sich nichts.
#   Der Kern traegt die Belegpflicht und die Zitierform. Wer ihn umschreibt,
#     kann die Fundstellen still kaputtmachen - siehe doku/BETRIEB.md.
SYSTEMPROMPT_EIGEN = "systemprompt.eigen.txt"
# Muss mit arbeitsbereich_anlegen.sh uebereinstimmen - die eine Wahrheit
# fuer einen frisch angelegten Bereich.
GEPRUEFT_WERTE = {
    "chatMode": "query",
    "topN": 25,
    "similarityThreshold": 0.25,
    "openAiHistory": 20,
    "openAiTemp": 0.2,
}
_SYSTEMPROMPT = {"text": None, "wann": 0.0}


def _systemprompt_lesen():
    jetzt = time.time()
    if _SYSTEMPROMPT["text"] is not None and jetzt - _SYSTEMPROMPT["wann"] < 300:
        return _SYSTEMPROMPT["text"]
    # Eigene Fassung zuerst - sie liegt im Datenordner und ueberlebt Updates.
    eigen = os.path.join(EINGANG_ORDNER, SYSTEMPROMPT_EIGEN)
    for pfad, eigene in ((eigen, True), (SYSTEMPROMPT_DATEI, False)):
        try:
            with open(pfad, encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            continue
        except Exception as e:
            print("[Bereich] systemprompt nicht lesbar (%s): %s"
                  % (pfad, str(e)[:120]), file=sys.stderr, flush=True)
            continue
        if eigene and not text.strip():
            continue        # leere Datei ist keine Anweisung - Repo-Fassung gilt
        _SYSTEMPROMPT["text"] = text
        _SYSTEMPROMPT["wann"] = jetzt
        if eigene:
            print("[Bereich] eigener Kern-Prompt aus %s (%d Zeichen) - die "
                  "Fassung aus dem Paket wird nicht verwendet."
                  % (SYSTEMPROMPT_EIGEN, len(text)), file=sys.stderr, flush=True)
        return text
    print("[Bereich] systemprompt nicht lesbar (%s)" % SYSTEMPROMPT_DATEI,
          file=sys.stderr, flush=True)
    _SYSTEMPROMPT["text"] = None
    _SYSTEMPROMPT["wann"] = jetzt
    return None


_ROLLEN_STAND = {}      # slug -> (mtime_ns, size) der eingespielten prompt.md
_MODUS_JE_BEREICH = {}  # slug -> (chatMode, wann)


def _bereich_modus(slug):
    """chatMode des Bereichs aus AnythingLLM (query/chat/automatic), 5 min gemerkt."""
    if not slug or not API_SCHLUESSEL:
        return "query"
    alt = _MODUS_JE_BEREICH.get(slug)
    if alt and time.time() - alt[1] < 300:
        return alt[0]
    modus = "query"
    try:
        w = (_api("GET", "/api/v1/workspace/%s" % slug, timeout=15) or {}).get("workspace")
        w = w[0] if isinstance(w, list) else (w or {})
        modus = str(w.get("chatMode") or "query")
    except Exception:
        pass
    _MODUS_JE_BEREICH[slug] = (modus, time.time())
    return modus
_FACHWISSEN_DA = {}
_ALLGEMEIN_BEREICHSNAMEN = {"fachwissen", "allgemeinwissen"}   # Name oder Slug, klein


def _fachwissen_bereich_da():
    alt = _FACHWISSEN_DA.get("da")
    if alt and time.time() < alt[1]:
        return alt[0]
    da = False
    if API_SCHLUESSEL:
        try:
            for w in (_api("GET", "/api/v1/workspaces", timeout=3) or {}).get("workspaces") or []:
                namen = {str(w.get("name") or "").strip().lower(), str(w.get("slug") or "").strip().lower()}
                if namen & _ALLGEMEIN_BEREICHSNAMEN and str(w.get("chatMode") or "") == "chat":
                    da = True
                    break
        except Exception:
            # Ein Fehler gilt nur 60 s - sonst hiesse es 5 min "kein Bereich", oder jeder Hinweis wartete erneut.
            _FACHWISSEN_DA["da"] = (False, time.time() + 60)
            return False
    _FACHWISSEN_DA["da"] = (da, time.time() + 300)
    return da


_LLM_JE_BEREICH = {}          # slug -> (chatModel, wann)
_MODELLE_DA = {"wann": 0.0, "namen": set()}


def _bereich_llm(slug):
    """Das in der Oberflaeche je Bereich eingestellte Sprachmodell (chatModel) - 5 min gemerkt."""
    if not slug or not API_SCHLUESSEL:
        return ""
    alt = _LLM_JE_BEREICH.get(slug)
    if alt and time.time() - alt[1] < 300:
        return alt[0]
    m = ""
    try:
        w = (_api("GET", "/api/v1/workspace/%s" % slug, timeout=15) or {}).get("workspace")
        w = w[0] if isinstance(w, list) else (w or {})
        m = str(w.get("chatModel") or "")
    except Exception:
        pass
    _LLM_JE_BEREICH[slug] = (m, time.time())
    return m


def modell_fuer_bereich(slug):
    m = _bereich_llm(slug)
    if not m or m == gespraechsmodus.MODELL:
        return None
    erlaubt = {x.strip() for x in (os.environ.get("KI4KI_MODELLE_ERLAUBT") or "").split(",") if x.strip()}
    if time.time() - _MODELLE_DA["wann"] > 600:
        try:
            with urllib.request.urlopen(OLLAMA_URL + "/api/tags", timeout=8) as r:
                _MODELLE_DA["namen"] = {str(x.get("name") or "") for x in (json.load(r).get("models") or [])}
        except Exception:
            pass
        _MODELLE_DA["wann"] = time.time()
    if m in _MODELLE_DA["namen"] or m in erlaubt or (m + ":latest") in _MODELLE_DA["namen"]:
        return m if m in _MODELLE_DA["namen"] or m in erlaubt else m + ":latest"
    print("[Modell] Bereich %r verlangt %r - nicht installiert, Standard bleibt" % (slug, m),
          file=sys.stderr, flush=True)
    return None


_ADMINS = {"wann": 0.0, "namen": set(), "pflegend": set(), "geladen": False}
# Rollen, die in AnythingLLM Dokumente hochladen und entfernen duerfen -
# dort steht an /workspace/:slug/upload: flexUserRoleValid([admin, manager]).
PFLEGE_ROLLEN = ("admin", "manager")


def _rollen_holen():
    """Kontenliste auffrischen (alle 5 min, nach Fehlschlag nach 60 s)."""
    if not API_SCHLUESSEL:
        return
    if time.time() - _ADMINS["wann"] <= (300 if _ADMINS["geladen"] else 60):
        return
    try:
        d = _api("GET", "/api/v1/admin/users", timeout=15) or {}
        leute = d.get("users") or []
        _ADMINS["namen"] = {str(u.get("username")) for u in leute
                            if u.get("role") == "admin"}
        _ADMINS["pflegend"] = {str(u.get("username")) for u in leute
                               if u.get("role") in PFLEGE_ROLLEN}
        _ADMINS["geladen"] = True
    except Exception:
        pass
    _ADMINS["wann"] = time.time()


def _ist_admin(kopfzeilen):
    """Hat dieses Konto in AnythingLLM die Admin-Rolle? (Liste alle 5 min
    ueber den Anlagen-Schluessel; ohne Schluessel: nein.)"""
    if not API_SCHLUESSEL:
        return False
    _rollen_holen()
    return konto_aus_anfrage(kopfzeilen) in _ADMINS["namen"]


def _darf_pflegen(kopfzeilen):
    """Darf dieses Konto Dokumente hochladen? -> (ja, grund)

    Laesst sich die Kontenliste nicht laden, wird ABGELEHNT. Lieber ein
    Betreiber, der einen Hinweis liest, als eine offene Tuer.
    """
    if not API_SCHLUESSEL:
        return False, "kein_schluessel"
    _rollen_holen()
    if not _ADMINS["geladen"]:
        return False, "unbekannt"
    return konto_aus_anfrage(kopfzeilen) in _ADMINS["pflegend"], "rolle"


def _darf_einsehen(kopfzeilen):
    """Einsicht in Kennzahlen, Rueckmeldungen, Protokoll, Selbst-Check."""
    konto = pruefprotokoll.pseudonym(konto_aus_anfrage(kopfzeilen))
    if pruefprotokoll.darf_einsehen(konto):
        return True
    if (os.environ.get("KI4KI_EINSICHT_ADMINS") or "1").strip() in ("0", "nein", "aus", "false"):
        return False
    return _ist_admin(kopfzeilen)


def _darf_rolle_setzen(kopfzeilen):
    return _darf_einsehen(kopfzeilen)


def _rolle_lesen(slug):
    """Text von dokumente/<slug>/prompt.md - oder ''."""
    if not slug:
        return ""
    try:
        with open(os.path.join(EINGANG_ORDNER, _ordnername(slug), rolle.DATEI), encoding="utf-8") as fh:
            return fh.read()
    except Exception:
        return ""


def _rolle_schreiben(slug, text):
    wurzel = os.path.join(EINGANG_ORDNER, _ordnername(slug))
    os.makedirs(wurzel, exist_ok=True)
    pfad = os.path.join(wurzel, rolle.DATEI)
    with open(pfad + ".neu", "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(pfad + ".neu", pfad)
    try:
        os.chown(pfad, 1000, int(os.environ.get("KI4KI_GID") or 1000))
        os.chmod(pfad, 0o664)
    except Exception:
        pass
    return pfad


def _bereich_konf(slug):
    try:
        with open(os.path.join(EINGANG_ORDNER, _ordnername(slug), "bereich.json"), encoding="utf-8") as fh:
            return json.load(fh) or {}
    except Exception:
        return {}


def _bereich_konf_schreiben(slug, konf):
    try:
        pfad = os.path.join(EINGANG_ORDNER, _ordnername(slug), "bereich.json")
        os.makedirs(os.path.dirname(pfad), exist_ok=True)
        with open(pfad + ".neu", "w", encoding="utf-8") as fh:
            json.dump(konf, fh, ensure_ascii=False, indent=1)
        os.replace(pfad + ".neu", pfad)
        try:
            os.chown(pfad, 1000, int(os.environ.get("KI4KI_GID") or 1000))
            os.chmod(pfad, 0o664)
        except Exception:
            pass
    except Exception:
        traceback.print_exc(file=sys.stderr)


def _rolle_aus_oberflaeche(slug, prompt):
    """Der Mensch hat den Prompt in den Einstellungen gespeichert: den
    Rollen-Abschnitt daraus in prompt.md uebernehmen, damit Datei und
    Gespraechsmodus mitziehen - und den Stand merken, damit der 5-Minuten-
    Abgleich die Oberflaeche NICHT zurueck ueberschreibt."""
    text = rolle.aus_prompt(prompt)
    if not text.strip():
        return False
    # Unter der Marke steht bei einem frischen Bereich die EINLADUNG. Die ist
    #   keine Rolle - sonst schriebe sich der Hinweistext selbst in prompt.md
    #   und der Bereich gaelte als eingerichtet, ohne dass jemand etwas tat.
    if not rolle.ist_eingerichtet(text):
        return False
    alt = _rolle_lesen(slug)
    if alt.strip() == text.strip():
        return False
    _rolle_schreiben(slug, text)
    pfad = os.path.join(EINGANG_ORDNER, _ordnername(slug), rolle.DATEI)
    try:
        st = os.stat(pfad)
        _ROLLEN_STAND[slug] = (st.st_mtime_ns, st.st_size)
    except OSError:
        pass
    print("[Rolle] '%s': Rolle aus den Einstellungen der Oberflaeche uebernommen (%d Zeichen)" % (slug, len(text)),
          file=sys.stderr, flush=True)
    return True


def _prompt_fuer_bereich(slug):
    """Kern (systemprompt.txt) + Rolle (prompt.md) - der eine Prompt eines Bereichs."""
    return rolle.zusammensetzen(_systemprompt_lesen() or "", _rolle_lesen(slug))


def _rolle_einspielen(slug, erzwingen=False):
    """prompt.md geaendert? -> Prompt in AnythingLLM nachziehen. True = eingespielt."""
    if not (API_SCHLUESSEL and slug):
        return False
    pfad = os.path.join(EINGANG_ORDNER, _ordnername(slug), rolle.DATEI)
    try:
        st = os.stat(pfad)
        stempel = (st.st_mtime_ns, st.st_size)
    except OSError:
        stempel = None
    if not erzwingen and _ROLLEN_STAND.get(slug) == stempel:
        return False
    try:
        _api("POST", "/api/v1/workspace/%s/update" % slug, {"openAiPrompt": _prompt_fuer_bereich(slug)}, timeout=30)
        _ROLLEN_STAND[slug] = stempel
        print("[Rolle] '%s': Prompt eingespielt (%s)" % (
            slug, "Rolle eingerichtet" if rolle.ist_eingerichtet(_rolle_lesen(slug)) else "nur Kern"),
            file=sys.stderr, flush=True)
        return True
    except Exception as e:
        print("[Rolle] '%s' nicht eingespielt: %s" % (slug, str(e)[:120]), file=sys.stderr, flush=True)
        return False


def bereich_setzen(slug):
    """Schreibt die gepruef-ten Werte in einen frisch angelegten Bereich."""
    if not (BEREICH_HEILEN and API_SCHLUESSEL and slug):
        return False
    werte = dict(GEPRUEFT_WERTE)
    _modus = (_bereich_konf(slug).get("rolle") or {}).get("modus")
    if _modus in rolle.MODI:
        werte["chatMode"] = _modus
    sp = _prompt_fuer_bereich(slug)
    if sp:
        werte["openAiPrompt"] = sp
    daten = json.dumps(werte).encode()
    req = urllib.request.Request(ZIEL + "/api/v1/workspace/" + slug + "/update",
                                 data=daten, method="POST")
    req.add_header("Authorization", "Bearer " + API_SCHLUESSEL)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
        print("[Bereich] '%s' auf gepruefte Einstellungen gebracht" % slug,
              file=sys.stderr, flush=True)
        return True
    except Exception as e:
        print("[Bereich] '%s' nicht gesetzt: %s" % (slug, str(e)[:150]),
              file=sys.stderr, flush=True)
        return False
# ============================================================================
#  KI4KI-LOESCHEN: Dokumente loeschen ohne zwei Handgriffe.
#
#  Ein Dokument lebt an mehreren Stellen (Textfassung + Vektoren in
#  AnythingLLM, Original-PDF im Archiv, Katalogeintrag, Vormerkliste).
#  Niemand raeumt vier Stellen von Hand auf. Deshalb: PDF nach
#  <bereich>/loeschen/ legen (FileZilla, ein Handgriff) - die Wache holt es
#  sich jede Minute, entfernt das Dokument ueberall und raeumt die PDF am
#  Ende weg. Jeder Schritt steht in <bereich>/loeschen.log.
#
#  Nur DIESER Ordner loest ein Loeschen aus. Eine aus dem Archiv
#    verschwundene PDF loescht nie etwas - versehentlich verschieben darf
#    keine Belege toeten. Abschaltbar: KI4KI_LOESCHEN=0.
# ============================================================================
LOESCH_WACHE = (os.environ.get("KI4KI_LOESCHEN", "1") != "0")


def _api(methode, pfad, daten=None, timeout=60):
    """AnythingLLM-Schnittstelle mit dem Anlagen-Schluessel - direkt an
    AnythingLLM, nicht durch die eigene Positivliste."""
    roh = json.dumps(daten).encode() if daten is not None else None
    req = urllib.request.Request(ZIEL + pfad, data=roh, method=methode)
    req.add_header("Authorization", "Bearer " + API_SCHLUESSEL)
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        antwort = r.read()
    try:
        return json.loads(antwort) if antwort else {}
    except Exception:
        return {}


def _loesch_grund(name):
    n = unicodedata.normalize("NFKD", str(name))
    n = "".join(c for c in n if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", n.lower().replace("\u00df", "ss"))


_DOKUMENT_ENDUNGEN = (".pdf", ".xlsx", ".xls", ".csv", ".docx", ".doc", ".pptx", ".ppt",
                      ".odt", ".ods", ".odp", ".txt", ".html", ".htm", ".md", ".rtf")


def _stamm(name):
    n = os.path.basename(str(name or ""))
    for e in _DOKUMENT_ENDUNGEN:
        if n.lower().endswith(e):
            return n[:-len(e)]
    return n


def _loesch_protokoll(wurzel, text):
    zeile = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), text)
    print("[Loeschen] " + text, file=sys.stderr, flush=True)
    try:
        with open(os.path.join(wurzel, "loeschen.log"), "a", encoding="utf-8") as fh:
            fh.write(zeile + "\n")
    except Exception:
        pass


def _trifft_ziel(name, ziel, alt_ziel, abdruck=None):
    """Gehoert dieser Name zum Loeschziel?

    Ein Vergleich, nicht zwei: Der Abdruck entscheidet, und nur solange es
    keinen gibt, greift der alte Namensvergleich. Dieselbe Rechnung an allen
    vier Stellen des Loeschwegs - sonst loeschen sie verschieden viel, und
    das faellt erst auf, wenn Daten fehlen.
    """
    if ziel is not None:
        if abdruck is not None:
            return abdruck == ziel
        return schluessel.abdruck_finden(name, {ziel: 1}) == ziel
    if alt_ziel is not None:
        return _loesch_grund(_stamm(name)) == alt_ziel
    return False


def _eigene_spuren_tilgen(stamm, grund_log="geloescht"):
    """Alles, was DIE ANLAGE selbst ueber ein Dokument fuehrt, entfernen:
    Katalogeintrag, Volltext-Vorrat, Vormerkliste, Archiv-PDF - in jedem
    Bereich, in dem das Dokument liegt. Liefert die betroffenen Bereiche."""
    ziel = schluessel.abdruck_finden(stamm, PDFS_ABDRUCK)
    # UEBERGANGSSTUETZE: Dokumente aus der Zeit vor dem Umbau tragen keinen
    #   Abdruck und waeren sonst nicht mehr loeschbar. Faellt mit Aufgabe 12.
    alt_ziel = _loesch_grund(stamm) if (ziel is None and altweg_aktiv()) else None
    if ziel is None and alt_ziel is None:
        # Weder Abdruck noch Altweg: NICHTS loeschen - und das sagen. Ein
        #   stilles "nichts getan" mit der Quittung "GELOESCHT" waere der
        #   schlimmere der beiden Fehler.
        print("[Loeschen] kein Abdruck zu %r - es wird NICHTS geloescht"
              % str(stamm)[:60], file=sys.stderr, flush=True)
        return []
    katalog_weg = 0
    try:
        import bestand as _bst
        katalog_weg = _bst.entfernen(stamm) or 0
    except Exception:
        pass
    try:
        for t in [t for t in list(BESTAND._pfade) if _trifft_ziel(
                t[:-3] if t.endswith(".md") else t, ziel, alt_ziel)]:
            BESTAND._pfade.pop(t, None)
            BESTAND._geladen.pop(t, None)
            if t in BESTAND._reihe:
                BESTAND._reihe.remove(t)
        BESTAND._roh = None
    except Exception:
        pass
    try:
        for d in os.listdir(MD_ABLAGE):
            if not d.lower().endswith(".md"):
                continue
            if _trifft_ziel(d[:-3], ziel, alt_ziel):
                os.remove(os.path.join(MD_ABLAGE, d))
                print("[Loeschen] Markdown-Fassung entfernt (%s)" % grund_log,
                      file=sys.stderr, flush=True)
    except FileNotFoundError:
        pass          # Ablage nicht eingehaengt - aeltere Installation
    except Exception as e:
        print("[Loeschen] Markdown-Fassung nicht entfernbar: %s" % str(e)[:80],
              file=sys.stderr, flush=True)

    betroffen = []
    try:
        bereiche = sorted(os.listdir(EINGANG_ORDNER))
    except Exception:
        bereiche = []
    for bereich in bereiche:
        wurzel = os.path.join(EINGANG_ORDNER, bereich)
        if not os.path.isdir(os.path.join(wurzel, "archiv")):
            continue
        getan = False
        teile = []
        vormerk = os.path.join(wurzel, "bilder-nachholen.txt")
        try:
            if os.path.exists(vormerk):
                alt = open(vormerk, encoding="utf-8").read().splitlines()
                neu = [z for z in alt
                       if not _trifft_ziel(z.strip(), ziel, alt_ziel)]
                if len(neu) != len(alt):
                    with open(vormerk, "w", encoding="utf-8") as fh:
                        fh.write("\n".join(neu) + ("\n" if neu else ""))
                    getan = True
                    teile.append("Vormerkliste")
        except Exception:
            pass
        try:
            # os.walk statt listdir: Das Archiv spiegelt seit dem Umbau die
            # Unterordner des Eingangs. Ein flaches listdir saehe die
            # Kundenordner gar nicht und loeschte nichts - lautlos.
            for ordner, _u, dateien in os.walk(os.path.join(wurzel, "archiv")):
                for d in dateien:
                    if d.startswith("."):
                        continue
                    sl, ab = _schluessel_der_datei(ordner, d)
                    if not _trifft_ziel(sl or d, ziel, alt_ziel, abdruck=ab):
                        continue
                    os.remove(os.path.join(ordner, d))
                    getan = True
                    if "Archivdatei" not in teile:
                        teile.insert(0, "Archivdatei")
        except Exception as e:
            _loesch_protokoll(wurzel, "%s: Archivdatei nicht loeschbar (%s)" % (stamm, str(e)[:80]))
        if getan:
            betroffen.append(wurzel)
            if katalog_weg:
                teile.append("Katalog")
            _loesch_protokoll(wurzel, "%s: bereinigt: %s (%s)" % (stamm, ", ".join(teile), grund_log))
    try:
        n = pdfstelle.aufraeumen(sofort=True)
        if n:
            print("[Loeschen] %d Seitenspeicher-Eintrag/Eintraege entfernt (%s)"
                  % (n, grund_log), file=sys.stderr, flush=True)
    except Exception as e:
        print("[Loeschen] Seitenspeicher nicht bereinigt: %s" % str(e)[:80],
              file=sys.stderr, flush=True)
    _pdfs_erneuern_wenn_faellig()
    return betroffen


_LOESCH_UI = re.compile(r"^/api/(?:v1/)?system/remove-documents/?(?:\?.*)?$")


def _nach_ui_loeschung(names):
    """Nach einem Papierkorb-Klick in der Oberflaeche: AnythingLLM hat die
    Textfassung entfernt - jetzt die eigenen Spuren nachziehen. Nur, wenn
    die Textfassung wirklich weg ist (sonst hat AnythingLLM abgelehnt)."""
    for docpath in names or []:
        if os.path.exists(os.path.join(BESTAND_ORDNER, docpath)):
            continue
        # ohne_uuid statt split(".md-"): Der Uploadname ist jetzt der
        # Schluessel, und der traegt selbst Bindestriche. Ein Split an
        # ".md-" schnitte bei einem Schluessel ohne Endung zu frueh.
        stamm = schluessel.ohne_uuid(os.path.basename(str(docpath)))
        if stamm:
            _eigene_spuren_tilgen(stamm, "aus der Oberflaeche geloescht")


_AUSTRAGEN_PAUSE = {}
_AUSTRAGEN_PAUSE_S = 600


def _dokument_loeschen(pdf):
    """Eine Datei (PDF, Excel, Word, ...) aus <bereich>/loeschen/ ueberall
    entfernen. True = fertig."""
    wurzel = _loesch_wurzel(pdf)
    name = os.path.basename(pdf)
    stamm = _stamm(name)
    # Der Schluessel dieser Datei, nicht ihr Name: Erst damit trifft der
    # Vergleich genau EIN Dokument statt aller Namensvettern.
    sl, abdruck = _schluessel_der_datei(os.path.dirname(pdf), os.path.basename(pdf))
    ziel = abdruck if abdruck else schluessel.abdruck_finden(stamm, PDFS_ABDRUCK)
    alt_ziel = _loesch_grund(stamm) if (ziel is None and altweg_aktiv()) else None

    # 1) Textfassungen in AnythingLLM finden (ueber alle Ablageordner).
    docpaths = []
    for w, _, dateien in os.walk(BESTAND_ORDNER):
        for d in dateien:
            if not d.endswith(".json"):
                continue
            if _trifft_ziel(schluessel.ohne_uuid(d), ziel, alt_ziel):
                docpaths.append(os.path.relpath(os.path.join(w, d), BESTAND_ORDNER))
    # 2) Aus allen Arbeitsbereichen austragen (Vektoren weg), dann aus dem System.
    if docpaths:
        try:
            ws = (_api("GET", "/api/v1/workspaces") or {}).get("workspaces") or []
        except Exception as e:
            _loesch_protokoll(wurzel, "%s: Arbeitsbereiche nicht abfragbar (%s) - naechster Versuch in einer Minute" % (name, str(e)[:80]))
            return False
        nicht_ausgetragen = []
        _jetzt = time.time()
        _pausiert = [w.get("slug") for w in ws if w.get("slug") and
                     _jetzt - _AUSTRAGEN_PAUSE.get(w.get("slug"), 0) < _AUSTRAGEN_PAUSE_S]
        if _pausiert:
            return False     # still warten - die Pause wurde beim Scheitern gemeldet
        for w in ws:
            slug = w.get("slug")
            if not slug:
                continue
            try:
                _api("POST", "/api/v1/workspace/%s/update-embeddings" % slug,
                     {"adds": [], "deletes": docpaths}, timeout=120)
            except Exception as e:
                nicht_ausgetragen.append(slug)
                _AUSTRAGEN_PAUSE[slug] = time.time()
                _loesch_protokoll(wurzel, "%s: aus Bereich '%s' nicht ausgetragen (%s) - "
                                  "Bereich %d Minuten zurueckgestellt"
                                  % (name, slug, str(e)[:80], _AUSTRAGEN_PAUSE_S // 60))
                break
        if nicht_ausgetragen:
            _loesch_protokoll(
                wurzel, "%s: NICHT geloescht - aus %d Bereich(en) nicht "
                "ausgetragen (%s), naechster Versuch in einer Minute"
                % (name, len(nicht_ausgetragen), ", ".join(nicht_ausgetragen)))
            return False
        try:
            _api("DELETE", "/api/v1/system/remove-documents", {"names": docpaths})
            _geblieben = [d for d in docpaths
                          if os.path.exists(os.path.join(BESTAND_ORDNER, d))]
            if _geblieben:
                _loesch_protokoll(
                    wurzel, "%s: AnythingLLM hat %d von %d Textfassungen NICHT "
                    "entfernt - naechster Versuch in einer Minute"
                    % (name, len(_geblieben), len(docpaths)))
                return False
            _loesch_protokoll(wurzel, "%s: Textfassung + Vektoren entfernt (%s)" % (name, ", ".join(docpaths)))
        except Exception as e:
            _loesch_protokoll(wurzel, "%s: Textfassung nicht entfernt (%s) - naechster Versuch in einer Minute" % (name, str(e)[:80]))
            return False
    else:
        _loesch_protokoll(wurzel, "%s: keine Textfassung im Bestand (war nie aufgenommen oder schon weg)" % name)
    # 3) Eigene Spuren ueberall tilgen (Katalog, Vorrat, Vormerkliste, Archiv-PDF).
    betroffen = _eigene_spuren_tilgen(sl or stamm, "ueber loeschen/")
    # 4) Zuletzt die Datei im Loesch-Ordner selbst.
    try:
        if os.path.exists(pdf):
            os.remove(pdf)
    except Exception as e:
        _loesch_protokoll(wurzel, "%s: %s nicht loeschbar (%s)" % (name, pdf, str(e)[:80]))
    _pdfs_erneuern_wenn_faellig()
    # Die Quittung muss sagen, was WIRKLICH geschah. Bis hierher stand
    #   "GELOESCHT" bedingungslos da - auch wenn weder eine Textfassung noch
    #   eine Archivdatei gefunden wurde. Dann verschwand nur die Datei aus
    #   loeschen/, das Dokument blieb im Bestand, und die Quittung behauptete
    #   das Gegenteil. Fuer einen Loeschauftrag ist das der gefaehrlichste
    #   aller Ausgaenge: Er sieht erledigt aus.
    if docpaths or betroffen:
        _loesch_protokoll(wurzel, "%s: GELOESCHT (Bereich %s, %d Textfassung(en), "
                          "%d Bereich(e) bereinigt)"
                          % (name, os.path.basename(wurzel), len(docpaths),
                             len(betroffen)))
    else:
        _loesch_protokoll(wurzel, "%s: NICHTS GELOESCHT - weder Textfassung noch "
                          "Archivdatei gefunden. Die Datei aus loeschen/ wurde entfernt. "
                          "Bitte pruefen, ob der Dateiname genau dem Dokument im Bestand "
                          "entspricht." % name)
    return True


def _gleicher_inhalt(a, b):
    """Zwei Dateien byteweise gleich? (Groesse zuerst, dann Hash.)"""
    try:
        if os.path.getsize(a) != os.path.getsize(b):
            return False
        import hashlib
        h = []
        for p in (a, b):
            m = hashlib.md5()
            with open(p, "rb") as fh:
                for block in iter(lambda: fh.read(1 << 20), b""):
                    m.update(block)
            h.append(m.hexdigest())
        return h[0] == h[1]
    except Exception:
        return True          # im Zweifel KEIN Tausch


# Wie lange ein leerer Unterordner unberuehrt sein muss, bevor die Wache ihn
# entfernt. Kurz genug, dass nach einem Durchgang aufgeraeumt ist; lang
# genug, dass niemandem der Ordner unter den Haenden wegkommt, waehrend er
# noch Dateien hineinlaedt.
KARENZ_LEERER_ORDNER = 15 * 60


def _leere_eingangsordner_raeumen():
    """Unterordner im Eingang entfernen, sobald sie leer und ruhig sind.

    Seit dem Umbau spiegeln Archiv und Aussortiert die Unterordner des
    Eingangs. Nach einem Durchgang liegt der Inhalt im Archiv und im
    Eingang bleibt die leere Huelle stehen.

    Nur LEERE Ordner, nur UNTERHALB von input/, und nur nach einer
      Karenz. Ohne die Karenz raeumt die Wache einem Menschen den Ordner
      weg, waehrend er per SFTP noch Dateien hineinlaedt - der Upload liefe
      dann ins Leere. Der Eingang selbst bleibt immer stehen, auch leer:
      Ihn legt niemand neu an, und n8n sieht jede Minute dort nach.
    """
    try:
        bereiche = sorted(os.listdir(EINGANG_ORDNER))
    except Exception:
        return 0
    jetzt = time.time()
    weg = 0
    # Ordner, die DIESER Durchgang selbst geleert hat. Entfernt man
    #   Normen/Kleben, bekommt Normen dadurch einen frischen Zeitstempel und
    #   sieht aus wie eben angefasst - die Karenz wuerde sich selbst
    #   aussperren, und verschachtelte Huellen braeuchten je Ebene einen
    #   weiteren Durchgang. Bei diesen Ordnern kennen wir den Grund der
    #   Aenderung, also gilt die Karenz fuer sie nicht.
    selbst_geleert = set()
    for bereich in bereiche:
        eingang = os.path.join(EINGANG_ORDNER, bereich, "input")
        if not os.path.isdir(eingang):
            continue
        # Von unten nach oben, damit verschachtelte leere Ordner in EINEM
        # Durchgang zusammenfallen (Normen/Kleben/ vor Normen/).
        for wurzel, _unter, _dateien in os.walk(eingang, topdown=False):
            if os.path.abspath(wurzel) == os.path.abspath(eingang):
                continue
            try:
                if os.listdir(wurzel):
                    continue
                jung = (jetzt - os.path.getmtime(wurzel)
                        < KARENZ_LEERER_ORDNER)
                if jung and wurzel not in selbst_geleert:
                    continue
                os.rmdir(wurzel)
                weg += 1
                selbst_geleert.add(os.path.dirname(wurzel))
            except OSError:
                pass          # Rechte oder Wettlauf - beim naechsten Mal
    if weg:
        print("[Eingang] %d leere Unterordner entfernt" % weg,
              file=sys.stderr, flush=True)
    return weg


def _liegengebliebene_einraeumen():
    """PDFs, die laenger als eine Stunde in input/ liegen, obwohl ihre
    Textfassung laengst im Bestand ist, an ihren Platz bringen."""
    try:
        bereiche = sorted(os.listdir(EINGANG_ORDNER))
    except Exception:
        return
    jetzt = time.time()
    for bereich in bereiche:
        wurzel = os.path.join(EINGANG_ORDNER, bereich)
        eingang = os.path.join(wurzel, "input")
        if not os.path.isdir(eingang):
            continue
        ablage = bereich
        try:
            with open(os.path.join(wurzel, "bereich.json"), encoding="utf-8") as fh:
                ablage = (json.load(fh).get("ablage") or bereich)
        except Exception:
            pass
        try:
            im_bestand = {schluessel.ohne_uuid(d)
                          for d in os.listdir(os.path.join(BESTAND_ORDNER, ablage))
                          if d.endswith(".json")}
        except Exception:
            continue
        dateien = []
        for w, _dirs, ds in os.walk(eingang):          # auch Unterordner (Kategorie-Vorgabe)
            for d in ds:
                dateien.append((d, os.path.join(w, d)))
        for d, pfad in sorted(dateien):
            if d.startswith(".") or _stamm(d) == d:
                continue          # keine Dokumentdatei
            # Der Unterpfad unterhalb des Eingangs - Archiv und
            #   Aussortiert spiegeln ihn. Flach ("archiv/<name>") passten
            #   zwei gleichnamige Dateien nicht nebeneinander, und genau
            #   daran ging die Kundenzuordnung verloren (BUGS 6).
            unter = os.path.relpath(pfad, eingang)
            sl, abdruck = _schluessel_der_datei(os.path.dirname(pfad), d)
            if not any(_trifft_ziel(b, abdruck, None) for b in im_bestand):
                continue
            ziel_archiv = os.path.join(wurzel, "archiv", unter)
            if os.path.exists(ziel_archiv) and not _gleicher_inhalt(pfad, ziel_archiv):
                try:
                    lo = os.path.join(wurzel, "loeschen", os.path.dirname(unter))
                    os.makedirs(lo, exist_ok=True)
                    os.replace(ziel_archiv, os.path.join(lo, d))
                    zeit = time.strftime("%Y-%m-%d %H:%M:%S")
                    _loesch_protokoll(wurzel, "%s: NEUE FASSUNG im Eingang erkannt - alte Fassung wird "
                                      "entfernt, die neue kommt beim naechsten Durchgang in den Bestand" % d)
                    log = os.path.join(wurzel, "aussortiert", "aussortiert.log")
                    os.makedirs(os.path.dirname(log), exist_ok=True)
                    with open(log, "a", encoding="utf-8") as fh:
                        fh.write("[%s] %s | neue Fassung erkannt \u2013 alte wird gelöscht, neue wird aufgenommen\n" % (zeit, d))
                except Exception as e:
                    print("[Eingang] %s: neue Fassung nicht tauschbar: %s" % (d, str(e)[:100]), file=sys.stderr, flush=True)
                continue
            try:
                if jetzt - os.stat(pfad).st_ctime < 3600:
                    continue
            except OSError:
                continue
            zeit = time.strftime("%Y-%m-%d %H:%M:%S")
            ziel_archiv = os.path.join(wurzel, "archiv", unter)
            log = os.path.join(wurzel, "aussortiert", "aussortiert.log")
            try:
                os.makedirs(os.path.dirname(log), exist_ok=True)
                if not os.path.exists(ziel_archiv):
                    os.makedirs(os.path.dirname(ziel_archiv), exist_ok=True)
                    os.replace(pfad, ziel_archiv)
                    zeile = ("[%s] %s | war schon im Bestand, aber ohne Archivdatei \u2013 "
                             "jetzt ins Archiv gelegt" % (zeit, d))
                else:
                    ziel_aus = os.path.join(wurzel, "aussortiert", unter)
                    # Der Unterordner muss da sein - os.replace legt ihn
                    # nicht an, und ein Fehlschlag hier liesse die Datei
                    # stumm im Eingang liegen.
                    os.makedirs(os.path.dirname(ziel_aus), exist_ok=True)
                    os.replace(pfad, ziel_aus)
                    zeile = ("[%s] %s | identische Datei ist schon im Bestand \u2013 nicht "
                             "erneut aufgenommen. Nichts zu tun; eine geänderte Fassung "
                             "gleichen Namens ersetzt die alte automatisch." % (zeit, d))
                with open(log, "a", encoding="utf-8") as fh:
                    fh.write(zeile + "\n")
                print("[Eingang] " + zeile, file=sys.stderr, flush=True)
            except Exception as e:
                print("[Eingang] %s nicht einraeumbar: %s" % (d, str(e)[:100]),
                      file=sys.stderr, flush=True)
    _pdfs_erneuern_wenn_faellig()


def bereich_ordner_anlegen(slug):
    if not slug:
        return False
    try:
        wurzel = os.path.join(EINGANG_ORDNER, _ordnername(slug))
        neu = not os.path.isdir(wurzel)
        gid = int(os.environ.get("KI4KI_GID") or 1000)
        for unter in ("", "input", "parkplatz", "archiv", "aussortiert", "loeschen"):
            d = os.path.join(wurzel, unter) if unter else wurzel
            if not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
                try:
                    os.chown(d, 1000, gid)
                    os.chmod(d, 0o2775)
                except Exception:
                    pass
        konf = os.path.join(wurzel, "bereich.json")
        if not os.path.exists(konf):
            with open(konf, "w", encoding="utf-8") as fh:
                json.dump({"bereich": _ordnername(slug), "ablage": _ordnername(slug)}, fh, ensure_ascii=False)
            try:
                os.chown(konf, 1000, gid)
                os.chmod(konf, 0o664)
            except Exception:
                pass
        # Kategorien des Bereichs (Standardliste, zum Bearbeiten)
        kt = os.path.join(wurzel, kategorie.DATEI)
        if not os.path.exists(kt):
            with open(kt, "w", encoding="utf-8") as fh:
                fh.write(kategorie.datei_text())
            try:
                os.chown(kt, 1000, gid)
                os.chmod(kt, 0o664)
            except Exception:
                pass
        # Rolle des Bereichs: Datei mit Anleitung, solange nicht eingerichtet
        pr = os.path.join(wurzel, rolle.DATEI)
        if not os.path.exists(pr):
            with open(pr, "w", encoding="utf-8") as fh:
                fh.write(rolle.platzhalter(_ordnername(slug)))
            try:
                os.chown(pr, 1000, gid)
                os.chmod(pr, 0o664)
            except Exception:
                pass
        if neu:
            print("[Bereich] Ordner angelegt: dokumente/%s" % _ordnername(slug), file=sys.stderr, flush=True)
        return True
    except Exception as e:
        print("[Bereich] Ordner fuer %r nicht anlegbar: %s" % (slug, str(e)[:100]), file=sys.stderr, flush=True)
        return False


def ablage_sicherstellen(slug):
    """Die Ablage des Bereichs IM DOKUMENTENFENSTER anlegen, wenn sie fehlt.

    bereich_ordner_anlegen() erzeugt seit fa65f50 den Ordnerbaum auf der
    Platte - die zweite Haelfte fehlte: die Ablage in AnythingLLM. Folge:
    Die Aufnahme laedt nach /v1/document/upload/<ablage>; ohne den Ordner
    nimmt AnythingLLM die Datei nicht an - auch nicht ersatzweise in
    custom-documents. Danach sucht die Aufnahme das Dokument im
    Arbeitsbereich, findet nichts und sortiert mit "im Arbeitsbereich
    nicht wiedergefunden - Aufnahme unvollstaendig" aus. Jede Minute
    erneut, fuer jede Datei.

    True = vorhanden oder angelegt.
    """
    if not slug or not API_SCHLUESSEL:
        return False
    try:
        ablage = _ordnername(slug)
        konf = os.path.join(EINGANG_ORDNER, ablage, "bereich.json")
        if os.path.exists(konf):
            try:
                with open(konf, encoding="utf-8") as fh:
                    ablage = (json.load(fh).get("ablage") or ablage)
            except Exception:
                pass
        ziel = os.path.join(BESTAND_ORDNER, ablage)
        if os.path.isdir(ziel):
            return True
        _api("POST", "/api/v1/document/create-folder", {"name": ablage})
        # Nicht der Antwort glauben, sondern nachsehen: AnythingLLM meldet
        # einen bereits vorhandenen Ordner ebenfalls als Misserfolg.
        if os.path.isdir(ziel):
            print("[Bereich] Ablage angelegt: %s" % ablage, file=sys.stderr, flush=True)
            return True
        print("[Bereich] Ablage %r fehlt und war nicht anzulegen - die Aufnahme "
              "dieses Bereichs wird jede Datei als 'Aufnahme unvollstaendig' "
              "aussortieren" % ablage, file=sys.stderr, flush=True)
        return False
    except Exception as e:
        print("[Bereich] Ablage fuer %r nicht anlegbar: %s" % (slug, str(e)[:100]),
              file=sys.stderr, flush=True)
        return False


_BEREICHE_ABGLEICH = [0.0]
VERWAISTE_BEREICHE = []
BEREICH_LOESCHEN = re.compile(r"^/api/(?:v1/)?workspace/([^/]+)/?$")


def bereich_ordner_aufraeumen(slug):
    if not slug:
        return None
    wurzel = os.path.join(EINGANG_ORDNER, _ordnername(slug))
    if not os.path.isdir(wurzel):
        return None
    inhalt = []
    for w, _dirs, dateien in os.walk(wurzel):
        for d in dateien:
            if d == "bereich.json":
                continue
            if d == rolle.DATEI or d.endswith(".neu"):
                continue
            if d == kategorie.DATEI or d == "bilder-nachholen.txt" or d.endswith(".log"):
                continue
            try:
                if os.path.getsize(os.path.join(w, d)) > 0:
                    inhalt.append(os.path.relpath(os.path.join(w, d), wurzel))
            except OSError:
                inhalt.append(d)
    if inhalt:
        print("[Bereich] dokumente/%s behalten - Bereich geloescht, aber %d Datei(en) darin (z.B. %s)"
              % (_ordnername(slug), len(inhalt), inhalt[0]), file=sys.stderr, flush=True)
        return "behalten"
    try:
        import shutil
        shutil.rmtree(wurzel)
        print("[Bereich] dokumente/%s geloescht (Bereich entfernt, Ordner war leer)" % _ordnername(slug),
              file=sys.stderr, flush=True)
        return "geloescht"
    except Exception as e:
        print("[Bereich] dokumente/%s nicht loeschbar: %s" % (_ordnername(slug), str(e)[:80]),
              file=sys.stderr, flush=True)
        return "behalten"


def _bereiche_abgleichen():
    """Alle fuenf Minuten: fuer jeden Arbeitsbereich in AnythingLLM den
    Ordnerbaum sicherstellen - auch fuer Bereiche, die vor dieser Fassung
    angelegt wurden oder an der Heilung vorbei entstanden sind."""
    if not API_SCHLUESSEL or time.time() - _BEREICHE_ABGLEICH[0] < 300:
        return
    _BEREICHE_ABGLEICH[0] = time.time()
    try:
        req = urllib.request.Request(ZIEL + "/api/v1/workspaces",
                                     headers={"Authorization": "Bearer " + API_SCHLUESSEL})
        with urllib.request.urlopen(req, timeout=20) as r:
            ws = (json.load(r) or {}).get("workspaces") or []
        slugs = set()
        for w in ws:
            if w.get("slug"):
                bereich_ordner_anlegen(w["slug"])
                ablage_sicherstellen(w["slug"])
                slugs.add(_ordnername(w["slug"]))
                try:
                    _rolle_einspielen(w["slug"])      # prompt.md geaendert -> Prompt nachziehen
                except Exception:
                    traceback.print_exc(file=sys.stderr)
        # Verwaiste Ordner (Bereich geloescht oder neu angelegt): leer -> weg,
        # sonst nur melden - darin koennen Archiv-PDFs liegen.
        verwaist = []
        for d in sorted(os.listdir(EINGANG_ORDNER)):
            if os.path.isdir(os.path.join(EINGANG_ORDNER, d)) and d not in slugs and \
                    os.path.exists(os.path.join(EINGANG_ORDNER, d, "bereich.json")):
                if bereich_ordner_aufraeumen(d) == "behalten":
                    verwaist.append(d)
        VERWAISTE_BEREICHE[:] = verwaist
        if verwaist:
            print("[Bereich] verwaist (kein Arbeitsbereich mehr dazu): %s - belassen; "
                  "bei Bedarf von Hand verschieben" % ", ".join("dokumente/" + v for v in verwaist),
                  file=sys.stderr, flush=True)
    except Exception as e:
        print("[Bereich] Abgleich nicht moeglich: %s" % str(e)[:100], file=sys.stderr, flush=True)


def _aufnahme_uebersicht(wurzelordner=None):
    """Zustand der Dokumenten-Aufnahme je Bereich - fuer /kpi."""
    wurzelordner = wurzelordner or EINGANG_ORDNER
    aus = []
    try:
        bereiche = sorted(os.listdir(wurzelordner))
    except OSError:
        return aus
    jetzt = time.time()
    for bereich in bereiche:
        wurzel = os.path.join(wurzelordner, bereich)
        if not os.path.isdir(os.path.join(wurzel, "input")):
            continue          # kein Dokumenten-Bereich

        def _zaehlen(unter):
            n = 0
            for w, _d, ds in os.walk(os.path.join(wurzel, unter)):
                n += sum(1 for d in ds if not d.startswith(".") and not d.endswith(".log"))
            return n

        eintrag = {"bereich": bereich, "archiv": _zaehlen("archiv"),
                   "eingang": 0, "eingang_wartet_min": 0,
                   "aussortiert": [], "letzte_meldungen": []}
        aelteste = 0.0
        for w, _d, ds in os.walk(os.path.join(wurzel, "input")):
            for d in ds:
                if d.startswith("."):
                    continue
                eintrag["eingang"] += 1
                try:
                    # ctime, nicht mtime: "seit wann liegt sie HIER" (siehe Claim-Garantie)
                    aelteste = max(aelteste, jetzt - os.stat(os.path.join(w, d)).st_ctime)
                except OSError:
                    pass
        eintrag["eingang_wartet_min"] = int(aelteste // 60)
        gruende = {}
        zeilen = []
        try:
            with open(os.path.join(wurzel, "aussortiert", "aussortiert.log"), encoding="utf-8") as fh:
                zeilen = fh.readlines()[-400:]
        except OSError:
            pass
        for z in zeilen:
            m = re.match(r"\[([^\]]+)\]\s*([^|]+?)\s*\|\s*(.+)", z.strip())
            if m:
                gruende[m.group(2)] = {"zeit": m.group(1), "grund": m.group(3)}
        try:
            liegend = sorted(d for d in os.listdir(os.path.join(wurzel, "aussortiert"))
                             if not d.startswith(".") and not d.endswith(".log"))
        except OSError:
            liegend = []
        for d in liegend:
            w = gruende.get(d) or {}
            eintrag["aussortiert"].append({"datei": d, "zeit": w.get("zeit", ""),
                                           "grund": w.get("grund", "kein Log-Eintrag")})
        eintrag["letzte_meldungen"] = [z.strip() for z in zeilen[-8:]]
        aus.append(eintrag)
    return aus


# Wie viele PDFs das Vorwaermen je Minute mit pdftotext liest. 3 laesst die
# Anlage nebenbei antwortfaehig. Fuer den einmaligen Fuellauf nach dem
# Einspielen des Seitenspeichers hoch setzen (2.200 x 1,5 s = rund 1 h, in
# der Zeit antwortet der Chat zaeher und das Loeschen wartet), danach zurueck.
VORWAERMEN_JE_MINUTE = int(os.environ.get("KI4KI_VORWAERMEN_JE_MINUTE") or "3")


def _seiten_vorwaermen(hoechstens=None):
    getan = 0
    try:
        # Umzuege input -> archiv und ersetzte Dateien hinterlassen Eintraege,
        # die zu nichts mehr passen. Hoechstens alle zehn Minuten.
        pdfstelle.aufraeumen()
    except Exception:
        pass
    try:
        with pdfstelle._SPERRE:
            fehlend = [k for k in list(PDFS) if k not in pdfstelle._SEITEN]
    except Exception:
        return
    zurueck, offen = 0, []
    for k in fehlend:
        try:
            if pdfstelle.aus_speicher(k):
                zurueck += 1
                continue
        except Exception:
            pass
        offen.append(k)
    if hoechstens is None:
        hoechstens = VORWAERMEN_JE_MINUTE
    for k in offen[:hoechstens]:
        try:
            pdfstelle.seitentexte(k)
            getan += 1
        except Exception:
            continue
    if zurueck:
        print("[Vorwaermen] %d Dokument(e) aus dem Seitenspeicher zurueck"
              % zurueck, file=sys.stderr, flush=True)
    if getan:
        print("[Vorwaermen] %d Dokument(e) fuer die Belegpruefung gelesen, %d offen"
              % (getan, max(0, len(offen) - getan)), file=sys.stderr, flush=True)


OLLAMA_URL = (os.environ.get("KI4KI_OLLAMA_URL") or "http://ollama:11434").rstrip("/")
GPU_STAND = {"wann": 0, "modelle": [], "warnung": ""}


def _gpu_pruefen():
    try:
        with urllib.request.urlopen(OLLAMA_URL + "/api/ps", timeout=8) as r:
            d = json.loads(r.read() or b"{}")
    except Exception as e:
        GPU_STAND.update({"wann": time.time(), "modelle": [],
                          "warnung": "Ollama nicht erreichbar (%s)" % str(e)[:60]})
        return GPU_STAND
    modelle, warn = [], []
    for m in d.get("models") or []:
        size = float(m.get("size") or 0)
        vram = float(m.get("size_vram") or 0)
        anteil = (vram / size) if size else 1.0
        modelle.append({"modell": m.get("name"), "gb": round(size / 1e9, 1),
                        "vram_gb": round(vram / 1e9, 1), "gpu_anteil": round(anteil, 2)})
        if size and anteil < 0.9:
            warn.append("%s rechnet %s auf der CPU (%.1f von %.1f GB im VRAM)" % (
                m.get("name"), "ganz" if vram == 0 else "teilweise", vram / 1e9, size / 1e9))
    neu = "; ".join(warn)
    if neu and neu != GPU_STAND.get("warnung"):
        print("[GPU] ⚠ " + neu, file=sys.stderr, flush=True)
    elif not neu and GPU_STAND.get("warnung"):
        print("[GPU] wieder alles auf der Grafikkarte", file=sys.stderr, flush=True)
    GPU_STAND.update({"wann": time.time(), "modelle": modelle, "warnung": neu})
    return GPU_STAND


_KATALOG_LAEUFT = threading.Lock()


def _katalog_nachziehen():
    if not _KATALOG_LAEUFT.acquire(blocking=False):
        return

    def lauf():
        try:
            import bestand as _b
            BESTAND.aktualisiere()
            namen = list(BESTAND.titel())
            # alles hier, in diesem Thread; hintergrund=True: wartet, solange
            # eine Chatfrage laeuft (Trichter-Entwurf 0.5)
            n = _b.nachtragen(namen, hoechstens=len(namen) or 1, hintergrund=True)
            if n:
                print("[Katalog] %d Eintraege nachgetragen" % n, file=sys.stderr, flush=True)
        except Exception:
            traceback.print_exc(file=sys.stderr)
        finally:
            _KATALOG_LAEUFT.release()
    threading.Thread(target=lauf, daemon=True).start()


def _loesch_wache():
    """Jede Minute nach <bereich>/loeschen/* sehen (jede Dokumentdatei) - und liegengebliebene
    Eingangsdateien einraeumen. Alle 10 Minuten: Grafikkarten-Pruefung, alle 5 Minuten: Katalog."""
    runde = 0
    while True:
        runde += 1
        if runde % 10 == 1:
            try:
                _gpu_pruefen()
            except Exception:
                traceback.print_exc(file=sys.stderr)
        if runde % 5 == 2:
            try:
                _katalog_nachziehen()
            except Exception:
                traceback.print_exc(file=sys.stderr)
        try:
            _liegengebliebene_einraeumen()
            _leere_eingangsordner_raeumen()
        except Exception:
            traceback.print_exc(file=sys.stderr)
        try:
            _seiten_vorwaermen()
        except Exception:
            traceback.print_exc(file=sys.stderr)
        try:
            _bereiche_abgleichen()
        except Exception:
            traceback.print_exc(file=sys.stderr)
        try:
            for bereich in sorted(os.listdir(EINGANG_ORDNER)):
                wurzel = os.path.join(EINGANG_ORDNER, bereich)
                lo = os.path.join(wurzel, "loeschen")
                # Bestehende Bereiche (vor dieser Fassung angelegt) bekommen
                # den Ordner hier nachgereicht - mit denselben Rechten wie
                # die anderen, damit der Mensch per SFTP hineinlegen kann.
                if os.path.isdir(os.path.join(wurzel, "archiv")) and not os.path.isdir(lo):
                    try:
                        os.makedirs(lo, exist_ok=True)
                        try:
                            os.chown(lo, 1000, int(os.environ.get("KI4KI_GID") or 1000))
                            os.chmod(lo, 0o2775)
                        except Exception:
                            pass
                    except Exception:
                        continue
                if not os.path.isdir(lo):
                    continue
                # os.walk, NICHT listdir. Hier stand eine flache
                #   Schleife mit os.path.isfile - Unterordner fielen durch.
                #   Das ist kein Randfall: Der Schluessel eines Dokuments wird
                #   aus dem Pfad UNTERHALB des ersten Ordners gerechnet
                #   (_schluessel_der_datei). "loeschen/Kunde/Rechnung.pdf"
                #   ergibt denselben Schluessel wie
                #   "archiv/Kunde/Rechnung.pdf" - flach hingelegt ergaebe es
                #   einen anderen und traefe gar nichts.
                #
                # Und die Anlage legt selbst Unterordner an: Erkennt die
                #   Aufnahme eine neue Fassung, verschiebt sie die alte nach
                #   loeschen/<unterordner>/ und protokolliert "alte Fassung
                #   wird entfernt". Entfernt wurde sie nie - eine Seite
                #   schrieb Unterordner, die andere las sie nicht.
                for _w, _u, _dateien in os.walk(lo):
                    for f in sorted(_dateien):
                        if f.startswith(".") or f == "loeschen.log":
                            continue
                        try:
                            _dokument_loeschen(os.path.join(_w, f))
                        except Exception:
                            traceback.print_exc(file=sys.stderr)
                # Leergeraeumte Unterordner mitnehmen - sonst waechst unter
                # loeschen/ ein Skelett aus leeren Kundenordnern, und niemand
                # sieht mehr, ob dort noch etwas liegt.
                for _w, _u, _d in os.walk(lo, topdown=False):
                    if _w != lo and not os.listdir(_w):
                        try:
                            os.rmdir(_w)
                        except OSError:
                            pass
        except Exception:
            traceback.print_exc(file=sys.stderr)
        time.sleep(60)


BESTAND_ORDNER = (os.environ.get("KI4KI_BESTAND")
                  or os.path.expanduser(
                      "~/ki4ki/anythingllm/storage/documents"))
MODELL_ZIEL = (os.environ.get("KI4KI_MODELL")
               or "http://ollama:11434/api/chat")
MODELL_NAME = os.environ.get("KI4KI_MODELL_NAME") or "gemma4:12b"
PDF_ORDNER = (os.environ.get("KI4KI_PDFS")
              or os.path.expanduser("~/ki4ki/dokumente"))
# Wohin der Hochladen-Knopf legt. Im Container ein eigener, SCHREIBBARER Weg
# in denselben Eingang - der Lesepfad oben bleibt schreibgeschuetzt.
EINGANG_ORDNER = os.environ.get("KI4KI_EINGANG") or PDF_ORDNER
MD_ABLAGE = os.environ.get("KI4KI_MD_ABLAGE") or "/daten/mdablage"

# Wer fragt, braucht die Grafikkarte. Diese Marke sagt dem Massenlauf
# Bescheid, damit Docling zurueck tritt. Sie ersetzt das starre
# Sperrfenster Mo-Fr 7-19 Uhr, das abends genau die zwei Menschen
# aussperrte, fuer die die Anlage gebaut ist.
# Der Pfad folgt demselben Muster wie ZUGANG_DATEI weiter unten:
# im Container /app, auf dem Host ~/ki4ki/reextract - beides dasselbe
# Verzeichnis. Ein "~" waere hier falsch: im Container zeigt es woanders
# hin, und der Zyklus auf dem Host saehe die Marke nie.
CHAT_MARKE = (os.environ.get("KI4KI_CHAT_MARKE")
              or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              ".chat-aktiv"))


def chat_gemeldet():
    """Zeitstempel setzen: gerade fragt jemand.

    Schlaegt das fehl, tritt Docling nicht zurueck und die naechste
    Frage laeuft ins Zeitlimit. Deshalb wird der Fehler gemeldet und
    nicht verschluckt - eine Antwort kosten darf er trotzdem nicht.
    """
    try:
        with open(CHAT_MARKE, "w") as fh:
            fh.write(str(int(time.time())))
    except Exception as e:
        print("[Marke] konnte nicht geschrieben werden (%s): %s"
              % (CHAT_MARKE, str(e)[:100]), file=sys.stderr, flush=True)

# Genau diese Anfragen werden abgefangen. Alles andere fliesst durch.
#  - stream-chat: die Oberflaeche im Browser (Datenstrom, SSE)
#  - /api/v1/.../chat: der Weg fuer Maschinen, u. a. n8n (schlichtes JSON)
# Beide bekommen dieselbe Pruefung, damit die Belege ueberall gleich sind.
CHAT = re.compile(r"^/api/workspace/[^/]+(?:/thread/[^/]+)?/stream-chat/?$")
CHAT_JSON = re.compile(r"^/api/v1/workspace/[^/]+(?:/thread/[^/]+)?/chat/?$")
FEEDBACK = re.compile(r"^/api/workspace/([^/]+)/chat-feedback/(-?\d+)/?$")
_RUECKMELDUNG_CHAT = re.compile(
    r"^\s*(?:feedback|r(?:ü|ue)ckmeldung|falsche\s+quelle|falscher\s+beleg|quelle\s+falsch)\s*[:\-–]\s*(.+)$",
    re.I | re.S)

# KI4KI-BEREICH-HEILEN: das Anlegen eines neuen Arbeitsbereichs abfangen,
# um ihn direkt danach auf die gepruef-ten Werte zu bringen.
ERSTELLEN = re.compile(r"^/api/(?:v1/)?workspace/new/?$")
# Der geladene Gespraechsverlauf - hier werden die gemerkten gepruefton
# Fassungen wieder eingesetzt.
VERLAUF = re.compile(
    r"^/api/workspace/[^/]+(?:/thread/[^/]+)?/chats/?$"
    r"|^/api/workspace/workspace-chats/")

# Der Hochladen-Knopf der Oberflaeche. Wird abgefangen, damit die Datei
# durch unsere Aufbereitung laeuft statt durch AnythingLLMs einfachen
# Textauszug - sonst fehlen Seitenmarken, Formeln und Verschlagwortung.
UPLOAD = re.compile(r"^/api/workspace/([^/]+)/upload(?:-and-embed)?/?$")

# ============================================================================
#  KI4KI-ANHANG-WEG-A: Eine direkt an den Chat angehaengte Datei (Bueroklammer)
#  geht ueber /parse an AnythingLLM, landet dort aber im Agentenmodus, der sie
#  ignoriert. Deshalb: Der Proxy merkt sich den Text der Datei (ueber Tika) und
#  beantwortet die Folge-Frage DIREKT daraus - ohne Agent, ohne Suche, ohne
#  Belege. Gilt fuer JEDEN Bereich (Kennung aus der URL), auch kuenftige.
# ============================================================================
PARSE = re.compile(r"^/api/workspace/([^/]+)/parse/?$")
TIKA_ZIEL = os.environ.get("KI4KI_TIKA") or "http://tika:9998/tika"

# ============================================================================
#  KI4KI-META: Begruessungen und Fragen UEBER die Anlage selbst ("Was kannst
#  du?", "Wer bist du?", "Wie geht's?") freundlich beantworten - fest
#  hinterlegt, ohne Beleg, ohne Modell. Nur wenn die Nachricht GANZ so eine
#  Meta-Nachricht ist (End-Anker), damit echte Fachfragen NICHT abgefangen
#  werden. Abschaltbar mit KI4KI_META_ANTWORT=0.
# ============================================================================
META_ANTWORT = (os.environ.get("KI4KI_META_ANTWORT", "1") != "0")

# ============================================================================
# ============================================================================
ALLROUNDER = (os.environ.get("KI4KI_ALLROUNDER", "1") != "0")
ALLGEMEIN_FACHFRAGE = (os.environ.get("KI4KI_ALLGEMEIN_FACHFRAGE", "0") == "1")
BELEGRUNDE = (os.environ.get("KI4KI_BELEGRUNDE", "1") != "0")
BELEGLESER = (os.environ.get("KI4KI_BELEGLESER", "1") != "0")
BELEGLESER_AUFRUFE = 8
BELEGLESER_SAETZE = 12
_META_GRUSS = re.compile(
    r"^\s*(hallo|hi|hey|moin|servus|na|danke(\s+dir)?|"
    r"guten\s+(tag|morgen|abend)|wie\s+geht'?s?(\s+dir|\s+ihnen)?|"
    r"wie\s+l(ae|\u00e4)uft'?s?)[\s,.!?]*$", re.I)
_META_KANN = re.compile(
    r"^\s*(was\s+kannst\s+du(\s+(alles|so|hier|denn))?|"
    r"was\s+k(oe|\u00f6)nnt\s+ihr(\s+alles)?|"
    r"was\s+kann\s+(diese[rs]?|das|die|dein[e]?)\s+"
    r"(anlage|system|programm|werkzeug|tool|ding|datenbank|"
    r"wissensdatenbank|anwendung|ki)"
    r"(\s+hier)?(\s+(im|in)\s+(diesem\s+)?"
    r"(workspace|arbeitsbereich|bereich))?|"
    r"was\s+kann\s+(ki4ki|das\s+hier)|"
    r"was\s+(sind|ist)\s+deine\s+funktion(en)?|"
    r"welche\s+funktionen\s+(hast|habt|gibt\s+es)(\s+(du|ihr|hier))?|"
    r"was\s+kann\s+(ich|man)\s+(dich|euch|hier)\s+(alles\s+)?fragen|"
    r"wer\s+bist\s+du|was\s+bist\s+du|"
    r"wie\s+funktionierst\s+du|wobei\s+(kannst|hilfst)\s+du(\s+mir)?|"
    r"wozu\s+bist\s+du\s+da|"
    r"was\s+machst\s+du)[\s,.!?]*$", re.I)
_SATZ_TEILER = re.compile(r"[.!?\n]+|\s+und\s+")


def _kann_frage(f):
    """Steht in der Eingabe (als ganzer Satz) eine Selbstauskunfts-Frage?"""
    if _META_KANN.match(f):
        return True
    teile = [t.strip() for t in _SATZ_TEILER.split(f)]
    return any(t and _META_KANN.match(t) for t in teile[:3])
META_TEXT_KANN = (
    "Ich bin die **Wissensdatenbank** dieses Bereichs. Ich beantworte "
    "Fachfragen zu den hinterlegten Dokumenten und verlinke meine Aussagen auf "
    "die Seite im Original. Was ich nicht pr\u00fcfen konnte, kennzeichne ich.\n\n"
    "So kannst du fragen:\n"
    "- **\u00dcberblick:** \u201eWelche Dissertationen gibt es zum Thema Kleben?\u201c\n"
    "- **Ein Dokument:** Nenn Verfasser oder Kennung (\u201edie Arbeit von "
    "Mustermann\u201c). Folgefragen beziehen sich dann auf dieses Dokument.\n"
    "- **Eigene PDF:** H\u00e4ng eine PDF an und sag, was ich damit tun soll, "
    "z. B. \u201eErstelle eine Gliederung\u201c.\n"
    "- **Vergleichen:** \u201eVergleiche die Methodik von Mustermann und Musterfrau\u201c\n"
    "- **Kennwerte:** \u201eWelche E-Modul-Werte nennt die Arbeit?\u201c\n"
    "- **Nachpr\u00fcfen:** \u201eStimmt das?\u201c \u2013 ich beantworte die letzte "
    "Frage noch einmal, nur aus dem gew\u00e4hlten Dokument.\n"
    "- **Export:** \u201eals CSV\u201c oder \u201eals BibTeX\u201c\n"
    "- **Alles durchsuchen:** Beginn die Frage mit \u201eim ganzen Bestand:\u201c\n\n"
    "In Bereichen mit Pr\u00fcfungskatalog oder St\u00f6rfallunterlagen auch: "
    "\u201eStell mir eine Pr\u00fcfungsfrage\u201c oder \u201eAn der SGM-3 kommt E42, "
    "die D\u00fcse tropft\u201c.")
# Gruss, Dank und Befindensfrage bekommen je eine eigene, kurze Antwort.
META_TEXT_GRUSS = "Hallo. Was m\u00f6chtest du zu den Dokumenten wissen?"
META_TEXT_DANK = "Gern."
META_TEXT_BEFINDEN = "Gut, danke. Was m\u00f6chtest du zu den Dokumenten wissen?"
_META_DANK = re.compile(r"^\s*danke\b", re.I)
_META_BEFINDEN = re.compile(r"\bwie\s+(?:geht|l(?:ae|\u00e4)uft)", re.I)


def _meta_gruss_text(f):
    """Die passende Antwort auf Gruss, Dank oder Befindensfrage."""
    f = f or ""
    if _META_BEFINDEN.search(f):
        return META_TEXT_BEFINDEN
    if _META_DANK.match(f):
        return META_TEXT_DANK
    return META_TEXT_GRUSS
_ANHANG = {}
_ANHANG_HALTBAR = 1200
_ANHANG_MAX = 4000000   # praktisch unbegrenzt; nur Schutz vor Extremen


def _tika_text(roh):
    # Content-Type MUSS gesetzt sein - sonst schickt urllib
    # form-urlencoded und Tika liefert leer. octet-stream laesst Tika den
    # Typ selbst erkennen (PDF, Word, PowerPoint, ...).
    req = urllib.request.Request(TIKA_ZIEL, data=roh, method="PUT",
                                 headers={"Accept": "text/plain",
                                          "Content-Type": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return r.read().decode("utf-8", "replace")

BESTAND = None
PDFS = {}
# Zweites Verzeichnis nach GRUNDFORM (klein, nur Buchstaben und Ziffern).
#   Vier Arbeiten heissen auf der Platte anders, als ein Modell sie
#   schreibt - "DS-00-000 " mit Leerzeichen, "DS-00-000\xa0" mit einem
#   GESCHUETZTEN Leerzeichen, das man nicht sieht. Der exakte Vergleich
#   findet sie nie, und der Verweis bleibt tot.
PDFS_GRUND = {}
# Drittes Verzeichnis nach ABDRUCK - der einzige Teil des Schluessels, der
#   alle neun Normalisierungen des Hauses uebersteht (sie werfen jedes Zeichen
#   ausser A-Za-z0-9 weg, der Abdruck besteht nur aus solchen). Verglichen
#   wird ausschliesslich hierueber; der lesbare Teil darf verstuemmelt sein.
PDFS_ABDRUCK = {}

# Was als Dokument gilt.
#
# Was die Anlage ANZEIGT, muss sie auch LIEFERN koennen. Eine Liste,
#   deren Eintraege sich nicht oeffnen lassen, verspricht mehr als da ist.
#
# Bilder bleiben draussen. Waere hier "alles" eingetragen, zaehlte
#   jeder Schnappschuss als Dokument und nur_altweg erreichte nie die Null.
#
# Sie steht damit an ZWEI Stellen, weil n8n kein Python liest. Laeuft
#   sie auseinander, faellt es nicht auf: Die Aufnahme nimmt ein Format an,
#   der Index kennt es nicht - und das Dokument liegt im Bestand, ist aber
#   unauffindbar. Wer eine Endung ergaenzt, ergaenzt sie hier UND dort.
DOKUMENTENDUNGEN = (".pdf", ".doc", ".docx", ".odt", ".rtf",
                    ".ppt", ".pptx", ".odp",
                    ".xls", ".xlsx", ".xlsm",
                    ".csv", ".txt", ".md", ".html", ".htm",
                    ".msg", ".eml")
# Wie oft ein Beleg NICHT ueber den Abdruck, sondern ueber den alten
# Namensvergleich zustande kam. Steht der Zaehler ueber eine Woche
# normalen Betriebs auf 0, wird der Altweg nicht mehr gebraucht.
_ALTWEG_BELEG = [0]
# Ollama vertraegt keine zehn gleichzeitigen Pruefungen; die Pruefung selbst
# ist schnell, aber der Bestand soll nicht mehrfach parallel geladen werden.
PRUEFSPERRE = threading.Lock()


# HIER STAND EINE ZEITVORHERSAGE. Sie wurde bewusst wieder entfernt -
#   mit gutem Grund: Bei DS-00-000 zaehlte
#   pdfimages 952 Bildobjekte, Docling erkannte daraus 27 Abbildungen. Die
#   Anzeige versprach "7,6 bis 18,8 Stunden", in Wahrheit waren es Minuten.
#   Der Fehler lag nicht in der Zeit je Bild, sondern in der Menge: Eine
#   einzige Kurvenschar besteht aus dreissig Bildobjekten.
#
#   Eine Vorhersage, die auf einem einzigen Dokument kalibriert ist, waere
#   wieder nur eine Vermutung mit Nachkommastelle. Keine Angabe ist besser
#   als eine, der man nicht trauen kann.
def _pdf_seiten(pfad):
    """Seitenzahl eines PDF, 0 wenn nicht lesbar."""
    try:
        aus = subprocess.run(["pdfinfo", pfad], capture_output=True,
                             text=True, timeout=30).stdout
        for z in aus.split("\n"):
            if z.startswith("Pages"):
                return int(z.split()[1])
    except Exception:
        pass
    return 0


def _ordnername(bereich):
    """Aus dem Arbeitsbereich wird der Unterordner im Eingang.

    Der Unterordner bestimmt spaeter, wohin das fertige Dokument gehoert -
    eine Regel, die man niemandem erklaeren muss.
    """
    sauber = re.sub(r"[^A-Za-z0-9_-]+", "-", unquote(bereich or "")).strip("-")
    return sauber or "sonstiges"


def _fassung_vergleichen(wurzel, dateiname, inhalt):
    """Liegt unter diesem NAMEN schon etwas - und ist es dasselbe?

    Gibt "gleich" (byte-identisch), "anders" (gleicher Name, anderer Inhalt =
    neue Fassung) oder None (nichts gefunden) zurueck. Wirft nie.
    """
    try:
        stamm = _loesch_grund(os.path.splitext(dateiname)[0])
        for unter in ("archiv", "input", "parkplatz"):
            ordner = os.path.join(wurzel, unter)
            try:
                eintraege = sorted(os.listdir(ordner))
            except OSError:
                continue
            for name in eintraege:
                pfad = os.path.join(ordner, name)
                if not os.path.isfile(pfad):
                    continue
                if _loesch_grund(os.path.splitext(name)[0]) != stamm:
                    continue
                if os.path.getsize(pfad) != len(inhalt):
                    return "anders"
                h = hashlib.sha256()
                with open(pfad, "rb") as fh:
                    for stueck in iter(lambda: fh.read(1 << 20), b""):
                        h.update(stueck)
                return ("gleich" if h.hexdigest() == hashlib.sha256(inhalt).hexdigest()
                        else "anders")
    except Exception:
        pass
    return None


def _inhaltsgleich(wurzel, inhalt):
    """Liegt dieselbe Datei (byte-gleich) schon in diesem Bereich?

    Der Namensvergleich beim Hochladen kennt nur FERTIG aufgenommene
    Dokumente. Eine Datei, die noch in der Aufbereitung steckt (input/)
    oder als Original im Archiv liegt, sah er nicht - der zweite Klick
    auf dieselbe Datei wurde zu "-1" umbenannt und als NEUES Dokument
    eingebettet. Deshalb hier byteweise vergleichen, unabhaengig vom Namen.

    Erst die Groesse (billig, sortiert fast alles aus), dann SHA-256 -
    nur bei gleicher Groesse. Rueckgabe (unterordner, dateiname) oder
    None. Lesefehler gelten als "nicht vorhanden": Eine Stoerung darf
    das Hochladen nicht verhindern, die Aufnahmekette prueft ohnehin.
    """
    laenge = len(inhalt)
    pruefsumme = None
    for unter in ("input", "parkplatz", "archiv"):
        ordner = os.path.join(wurzel, unter)
        try:
            eintraege = sorted(os.listdir(ordner))
        except OSError:
            continue
        for name in eintraege:
            pfad = os.path.join(ordner, name)
            try:
                if (not os.path.isfile(pfad)
                        or os.path.getsize(pfad) != laenge):
                    continue
                if pruefsumme is None:
                    pruefsumme = hashlib.sha256(inhalt).hexdigest()
                h = hashlib.sha256()
                with open(pfad, "rb") as fh:
                    for stueck in iter(lambda: fh.read(1 << 20), b""):
                        h.update(stueck)
                if h.hexdigest() == pruefsumme:
                    return unter, name
            except OSError:
                continue
    return None


def _dateien_aus_formular(roh, art):
    """Dateien aus einem multipart/form-data-Rumpf holen.

    Von Hand, weil im Abbild nur die Standardbibliothek liegt - und weil die
    fertigen Helfer den Rumpf als Text behandeln wuerden. PDFs sind aber
    keine Zeichen, sondern Bytes; ein einziger falsch gedeuteter Wert macht
    die Datei unbrauchbar.
    """
    m = re.search(r"boundary=(?:\"([^\"]+)\"|([^;]+))", art or "")
    if not m:
        return []
    grenze = ("--" + (m.group(1) or m.group(2)).strip()).encode()
    dateien = []
    for teil in roh.split(grenze):
        if not teil or teil in (b"--\r\n", b"--", b"\r\n"):
            continue
        kopf, _, rumpf = teil.partition(b"\r\n\r\n")
        if not rumpf:
            continue
        kopftext = kopf.decode("utf-8", "replace")
        d = re.search(r'filename="([^"]*)"', kopftext)
        if not d or not d.group(1):
            continue
        # der Rumpf endet mit dem Zeilenumbruch vor der naechsten Grenze
        if rumpf.endswith(b"\r\n"):
            rumpf = rumpf[:-2]
        dateien.append((d.group(1), rumpf))
    return dateien


# Mehr als das nimmt der Hochladen-Knopf nicht an. Der Rumpf wird am Stueck
# in den Arbeitsspeicher gelesen - ohne Grenze koennte eine einzige Anfrage
# den Rechner zum Stillstand bringen.
HOECHSTGROESSE = int(os.environ.get("KI4KI_MAX_UPLOAD") or 200 * 1024 * 1024)


def angemeldet(kopfzeilen):
    """Ist die Anfrage angemeldet? AnythingLLM entscheidet, nicht wir.

    Der Proxy sitzt VOR AnythingLLM. Was er selbst beantwortet, prueft
    AnythingLLM nie - also muss er dort nachfragen. /system/check-token
    antwortet ohne gueltige Anmeldung mit 401.
    """
    erlaubnis = kopfzeilen.get("Authorization")
    if not erlaubnis:
        return False
    # Zwei Anmeldewege, zwei Pruefstellen: die Oberflaeche schickt ein
    # Benutzer-Token, Maschinen (n8n, eigene Skripte) einen API-Schluessel.
    for weg in ("/api/system/check-token", "/api/v1/auth"):
        req = urllib.request.Request(ZIEL + weg, method="GET")
        req.add_header("Authorization", erlaubnis)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                if r.status == 200:
                    return True
        except urllib.error.HTTPError:
            continue
        except Exception as e:
            # Erreichen wir AnythingLLM nicht, wird NICHT durchgewunken.
            print("[Zugang] Pruefung nicht moeglich: %s" % str(e)[:120],
                  file=sys.stderr, flush=True)
            return False
    return False


# --- Zugang zu den eigenen Routen ------------------------------------------
# Der Schluessel wird einmal erzeugt und bleibt liegen; sonst waeren nach
# jedem Neustart alle offenen Verweise ungueltig.
ZUGANG_DATEI = (os.environ.get("KI4KI_ZUGANG_SCHLUESSEL")
                or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".zugang-schluessel"))
ZUGANG_DAUER = int(os.environ.get("KI4KI_ZUGANG_DAUER") or 12 * 3600)
ZUGANG_PRUEFEN_SEKUNDEN = int(os.environ.get("KI4KI_ZUGANG_PRUEFEN") or 60)
# Ein gescheitertes Nachpruefen kurz merken, damit eine Seite mit vielen
# Belegen bei nicht erreichbarem AnythingLLM nicht jeden einzeln nachfragt.
# Merkt nur ein NEIN - verlaengert also nie einen Zugang.
ZUGANG_NEIN_SEKUNDEN = 10
_ZUGANG = None


def zugang_schluessel():
    global _ZUGANG
    if _ZUGANG is None:
        try:
            with open(ZUGANG_DATEI, "rb") as fh:
                _ZUGANG = fh.read().strip()
        except Exception:
            _ZUGANG = binascii.hexlify(os.urandom(32))
            try:
                with open(ZUGANG_DATEI, "wb") as fh:
                    fh.write(_ZUGANG)
                os.chmod(ZUGANG_DATEI, 0o600)
                print("[Zugang] Schluessel neu erzeugt: %s" % ZUGANG_DATEI,
                      file=sys.stderr, flush=True)
            except Exception as e:
                print("[Zugang] Schluessel nicht ablegbar (%s) - nach einem "
                      "Neustart sind offene Verweise ungueltig"
                      % str(e)[:100], file=sys.stderr, flush=True)
    return _ZUGANG


def marke_bauen(kennung=""):
    """Zeitlich begrenzte Marke: <ablauf>.<kennung>.<unterschrift>.

    Die Kennung sagt, ZU WEM die Marke gehoert. Ohne sie wusste der Proxy
    beim Klick auf einen Beleg nur, dass irgendwer angemeldet war - nicht,
    welche Dokumente diese Sitzung sehen darf. Genau daran scheiterten
    sonst alle Fundstellen-Links.
    """
    bis = str(int(time.time()) + ZUGANG_DAUER)
    kennung = re.sub(r"[^A-Za-z0-9]", "", kennung or "")[:16]
    stoff = bis + ("." + kennung if kennung else "")
    sig = hmac.new(zugang_schluessel(), stoff.encode(),
                   hashlib.sha256).hexdigest()[:32]
    return stoff + "." + sig


def marke_kennung(marke):
    """Die Kennung aus einer Marke - leer bei der alten Form."""
    teile = (marke or "").split(".")
    return teile[1] if len(teile) == 3 else ""


def marke_gilt(marke):
    """Gueltig? Beide Formen werden akzeptiert.

    Neu:  <ablauf>.<kennung>.<unterschrift>
    Alt:  <ablauf>.<unterschrift>   - solange gueltig, damit niemand
                                      ausgesperrt wird, der die Seite noch
                                      nicht neu geladen hat.
    """
    teile = (marke or "").split(".")
    if len(teile) == 3:
        bis, kennung, sig = teile
        stoff = bis + "." + kennung
    elif len(teile) == 2:
        bis, sig = teile
        stoff = bis
    else:
        return False
    try:
        if int(bis) < time.time():
            return False
    except ValueError:
        return False
    soll = hmac.new(zugang_schluessel(), stoff.encode(),
                    hashlib.sha256).hexdigest()[:32]
    # compare_digest, damit die Laufzeit nichts ueber den Schluessel verraet
    return hmac.compare_digest(soll, sig)


def marke_aus_kopf(kopfzeilen):
    for teil in (kopfzeilen.get("Cookie") or "").split(";"):
        name, _, wert = teil.strip().partition("=")
        if name == "ki4ki_zugang":
            return wert
    return ""


def darf_sehen(kopfzeilen):
    """Cookie ODER gueltige Kopfzeile - der Browser hat nur das eine, ein
    Maschinen-Aufruf nur das andere."""
    return (marke_gilt(marke_aus_kopf(kopfzeilen))
            or angemeldet(kopfzeilen))


# Wie viele Dokumente haengen im gefragten Arbeitsbereich? Kurz gemerkt,
# damit nicht jede Frage einen zusaetzlichen Aufruf kostet.
_ANZAHL = {}
# Titel je Arbeitsbereich, gleiche Haltbarkeit wie die Anzahl.
_TITEL = {}
# Was gerade besprochen wird - je Unterhaltung, damit Folgefragen wissen,
# worum es geht.
GESPRAECHE = assistent.Verlauf()
ANZAHL_HALTBAR = 300



# Welche Bereiche eine Anmeldung sehen darf. Getrennt vom Titel-Speicher,
# weil hier die ANTWORT des Servers zaehlt und nicht ihr Inhalt.
# NICHT _ZUGANG nennen - der Name ist ab Zeile 198 fuer den
# Zugangs-Schluessel belegt, und eine zweite Zuweisung auf Modulebene
# haette ihn ueberdeckt.
_BEREICHSZUGANG = {}


def bereich_sichtbar(pfad, kopfzeilen):
    """Liefert AnythingLLM diesen Arbeitsbereich fuer diese Anmeldung?

    KI4KI-ZUGANGSPRUEFUNG. Notwendig, weil der Proxy zwei Faelle selbst
    beantwortet - Bestandsauskunft und Zusammenfassung - und AnythingLLM
    dabei nie zu Wort kommt. Ohne diese Pruefung bekam ein Konto ohne
    Bereichszuweisung sonst vier echte Dokumenttitel und die Groesse
    des Gesamtbestands.

    Rueckgabe True nur, wenn der Server den Bereich fuer genau diese
    Anmeldung ausliefert. Bei 401, 403, 404 und auch bei einem technischen
    Fehler False: Im Zweifel wird nicht gezeigt.

    Der Zwischenspeicher haengt an Bereich UND Anmeldung - sonst wuerde die
    Erlaubnis eines Berechtigten fuer den naechsten Fragenden gelten.
    """
    m = re.match(r"^/api/(?:v1/)?workspace/([^/]+)", pfad or "")
    if not m:
        return False
    slug = m.group(1)
    ausweis = _ausweis(kopfzeilen)
    if not ausweis.strip("|"):
        return False
    schluessel = _bereichszugang_schluessel(slug, ausweis)
    jetzt = time.time()
    gemerkt = _BEREICHSZUGANG.get(schluessel)
    if gemerkt and jetzt - gemerkt[1] < (ZUGANG_PRUEFEN_SEKUNDEN if gemerkt[0] else 30):
        return gemerkt[0]

    erlaubt = False
    abgelaufen = False
    schluessel_abgelehnt = False
    for weg in ("/api/workspace/", "/api/v1/workspace/"):
        req = urllib.request.Request(ZIEL + weg + slug, method="GET")
        for kopf in ("Authorization", "Cookie"):
            wert = kopfzeilen.get(kopf)
            if wert:
                req.add_header(kopf, wert)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                if r.status == 200 and (json.load(r) or {}).get("workspace"):
                    erlaubt = True
                    break
        except urllib.error.HTTPError as e:
            if e.code == 401 and weg == "/api/workspace/":
                abgelaufen = True
            if e.code in (401, 403) and weg == "/api/v1/workspace/":
                schluessel_abgelehnt = True
            if e.code in (401, 403, 404):
                continue
            print("[Zugang] %s%s: HTTP %s" % (weg, slug, e.code),
                  file=sys.stderr, flush=True)
        except Exception as e:
            print("[Zugang] %s%s: %s" % (weg, slug, str(e)[:90]),
                  file=sys.stderr, flush=True)
    grund = "ja" if erlaubt else ("anmeldung" if (abgelaufen and schluessel_abgelehnt
                                                    and not angemeldet(kopfzeilen)) else "nein")
    if grund == "anmeldung":
        print("[Zugang] %s: Anmeldung fehlt oder ist abgelaufen (401)" % slug,
              file=sys.stderr, flush=True)
    _BEREICHSZUGANG[schluessel] = (erlaubt, jetzt, grund)
    return erlaubt


def _ausweis(kopfzeilen):
    """Anmeldung + Sitzung einer Anfrage - Teil des Schluessels in _BEREICHSZUGANG."""
    return (kopfzeilen.get("Authorization") or "") + "|" + (kopfzeilen.get("Cookie") or "")


def _bereichszugang_schluessel(slug, ausweis):
    """Schluessel fuer _BEREICHSZUGANG (nicht zu verwechseln mit
    zugang_schluessel, dem HMAC-Schluessel der Zugangsmarken)."""
    return (slug, hashlib.sha256(ausweis.encode()).hexdigest()[:16])


def _zugang_abgelaufen_merken(slug, kopfzeilen):
    ausweis = _ausweis(kopfzeilen)
    if not slug or not ausweis.strip("|") or angemeldet(kopfzeilen):
        return              # Aussetzer: die Anmeldung gilt noch, das "ja" bleibt
    _BEREICHSZUGANG[_bereichszugang_schluessel(slug, ausweis)] = (False, time.time(), "anmeldung")


def zugang_grund(pfad, kopfzeilen):
    """Warum bereich_sichtbar zuletzt nein sagte: "ja" | "anmeldung" | "nein"."""
    m = re.match(r"^/api/(?:v1/)?workspace/([^/]+)", pfad or "")
    ausweis = _ausweis(kopfzeilen)
    if not m or not ausweis.strip("|"):
        return "nein"
    gemerkt = _BEREICHSZUGANG.get(_bereichszugang_schluessel(m.group(1), ausweis))
    if not gemerkt:
        return "nein"
    if gemerkt[0]:
        return "ja"
    return gemerkt[2] if len(gemerkt) > 2 else "nein"


# Welche Dokumente eine Anmeldung sehen darf. Wie _BEREICHSZUGANG an die
# Anmeldung gebunden, nicht nur an den Namen.
_DOKZUGANG = {}

_DOKZUGANG_DATEI = (os.environ.get("KI4KI_DOKZUGANG")
                    or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    ".dokzugang.json"))


_KONTEN_JE_MARKE = {}


def _konten_speichern():
    try:
        jetzt = time.time()
        raus = {k: v for k, v in _KONTEN_JE_MARKE.items() if jetzt - v[1] < ZUGANG_DAUER}
        pfad = _DOKZUGANG_DATEI + ".konten.json"
        with open(pfad + ".neu", "w", encoding="utf-8") as f:
            json.dump(raus, f)
        os.chmod(pfad + ".neu", 0o600)
        os.replace(pfad + ".neu", pfad)
    except Exception:
        traceback.print_exc(file=sys.stderr)


def _konten_laden():
    try:
        with open(_DOKZUGANG_DATEI + ".konten.json", encoding="utf-8") as f:
            roh = json.load(f) or {}
        jetzt = time.time()
        for k, v in roh.items():
            if isinstance(v, list) and len(v) == 2 and jetzt - float(v[1]) < ZUGANG_DAUER:
                _KONTEN_JE_MARKE[k] = (str(v[0]), float(v[1]))
    except Exception:
        pass


def _konto_merken(kopfzeilen):
    try:
        if not (kopfzeilen.get("Authorization") or "").strip():
            return
        marke = marke_aus_kopf(kopfzeilen)
        k = marke_kennung(marke)
        if not k or k in _KONTEN_JE_MARKE:
            return
        if not marke_gilt(marke) or _marken_kennung_der_anfrage(kopfzeilen) != k:
            return
        if not angemeldet(kopfzeilen):
            return               # ungeprueften Kopf nie dauerhaft an eine Marke binden
        konto = pruefprotokoll.konto_aus(kopfzeilen)
        if not konto or konto.startswith(("sitzung-", "dienst-", "unbekannt")):
            return
        _KONTEN_JE_MARKE[k] = (konto, time.time())
        _konten_speichern()
        print("[Einsicht] Marke %s gehoert zu Konto %s" % (k[:6], pruefprotokoll.pseudonym(konto)),
              file=sys.stderr, flush=True)
    except Exception:
        pass


def konto_aus_anfrage(kopfzeilen):
    """Das Konto hinter einer Anfrage - aus der Anmeldungskopfzeile, sonst
    ueber die Marke im Cookie (Browser-Tab ohne Kopfzeile)."""
    try:
        if (kopfzeilen.get("Authorization") or "").strip():
            return pruefprotokoll.konto_aus(kopfzeilen)
    except Exception:
        pass
    try:
        marke = marke_aus_kopf(kopfzeilen)
        k = marke_kennung(marke)
        if k and k in _KONTEN_JE_MARKE and marke_gilt(marke) and _konto_bestaetigt(k):
            return _KONTEN_JE_MARKE[k][0]
    except Exception:
        pass
    return pruefprotokoll.konto_aus(kopfzeilen)


# --- S2: Anmeldung hinter einer Marke (nur im Speicher) ---------------------
# Beim Belegklick schickt der Browser NUR das Cookie. Um die Rechte dahinter
# trotzdem binnen ZUGANG_PRUEFEN_SEKUNDEN nachpruefen zu koennen, merkt sich der
# Proxy zur Kennung die Anmeldung, mit der die Marke entstand (Authorization
# und die uebrigen Cookies, ohne die Marke). Mit ihr fragt er AnythingLLM, ob
# das Konto noch aktiv ist und welche Bereiche es hat.
# NIE auf Platte und nie ins Protokoll: Das ist ein Anmeldetoken. Nach einem
#   Neustart ist der Speicher leer - dann heisst es nein, bis die Oberflaeche
#   die naechste Anfrage mit Anmeldung schickt (siehe _anmeldung_merken).
# Gebunden wird nur, wenn die Kennung der Marke genau aus DIESER Anmeldung
# entsteht (rolle.marken_kennung) - eine fremde Anmeldung kann sich so nicht
# unter eine Marke schieben, und eine zufaellige Kopfzeile fuellt nichts.
_ANMELDUNG_JE_MARKE = {}
# Kennung -> (bestaetigt?, wann) fuer das Konto hinter einer Marke.
_KONTO_GEPRUEFT = {}
# Kennung -> wann zuletzt das Nachpruefen der Dokumentrechte scheiterte.
_ZUGANG_NEIN = {}
# Kennung -> (Bereiche, wann), gleichzeitig mit dem gemerkten Dokumentzugang
# gesetzt, aber nur im Speicher (I-2: Altweg prueft den Bereich der Datei).
_BEREICHE_JE_ZUGANG = {}


def _cookie_ohne_marke(cookie):
    """Die Cookies einer Anfrage ohne ki4ki_zugang - so, wie sie in die Kennung eingehen."""
    teile = []
    for stueck in (cookie or "").split(";"):
        name, _, wert = stueck.strip().partition("=")
        if name and name != "ki4ki_zugang":
            teile.append(name + "=" + wert)
    return "; ".join(teile)


def _marken_kennung_der_anfrage(kopfzeilen):
    """Die Kennung, die eine Marke fuer DIESE Anmeldung traegt ('' ohne Anmeldung)."""
    return rolle.marken_kennung(kopfzeilen.get("Authorization"), kopfzeilen.get("Cookie"))


def _anmeldung_merken(kopfzeilen, kennung=None):
    """Die Anmeldung zur Kennung merken (nur im Speicher).

    Ohne `kennung` (bei jeder Anfrage aus do_GET/do_POST): nur, wenn die
    Anfrage eine GUELTIGE Marke traegt, deren Kennung aus genau dieser
    Anmeldung entsteht - so frischt jede Anfrage der Oberflaeche den Eintrag
    auf, auch nach einem Neustart. Mit `kennung` (beim Ausstellen): AnythingLLM
    hat den Verlauf eben ausgeliefert, die Kennung ist die dieser Anmeldung."""
    try:
        auth = (kopfzeilen.get("Authorization") or "").strip()
        if not auth:
            return
        eigene = _marken_kennung_der_anfrage(kopfzeilen)
        if kennung is None:
            marke = marke_aus_kopf(kopfzeilen)
            if not marke_gilt(marke):
                return
            kennung = marke_kennung(marke)
        if not kennung or kennung != eigene:
            return
        jetzt = time.time()
        if len(_ANMELDUNG_JE_MARKE) > 5000:
            # list(): andere Anfragen (Faeden) schreiben parallel in das Woerterbuch
            for k in [k for k, v in list(_ANMELDUNG_JE_MARKE.items()) if jetzt - v[1] >= ZUGANG_DAUER]:
                _ANMELDUNG_JE_MARKE.pop(k, None)
        _ANMELDUNG_JE_MARKE[kennung] = (
            {"Authorization": auth, "Cookie": _cookie_ohne_marke(kopfzeilen.get("Cookie"))}, jetzt)
    except Exception:
        traceback.print_exc(file=sys.stderr)


def _anmeldung_der_marke(kennung):
    """Die gemerkte Anmeldung zu einer Kennung - oder None."""
    eintrag = _ANMELDUNG_JE_MARKE.get(kennung or "")
    if not eintrag or time.time() - eintrag[1] >= ZUGANG_DAUER:
        return None
    return eintrag[0]


def _konto_bestaetigt(kennung):
    """Gilt die Anmeldung hinter dieser Marke noch? Hoechstens alle
    ZUGANG_PRUEFEN_SEKUNDEN eine Nachfrage (angemeldet -> /api/system/check-token);
    ein Nein der Anlage wird ZUGANG_NEIN_SEKUNDEN gemerkt. Ohne gemerkte
    Anmeldung: nein (ungemerkt - sie kann mit der naechsten Anfrage kommen)."""
    jetzt = time.time()
    gemerkt = _KONTO_GEPRUEFT.get(kennung)
    if gemerkt is not None:
        alter = jetzt - gemerkt[1]
        if 0 <= alter < (ZUGANG_PRUEFEN_SEKUNDEN if gemerkt[0] else ZUGANG_NEIN_SEKUNDEN):
            return gemerkt[0]
    anmeldung = _anmeldung_der_marke(kennung)
    if not anmeldung:
        return False
    ok = angemeldet(anmeldung)
    if not ok:
        print("[Einsicht] Marke %s: Anmeldung nicht bestaetigt - kein Konto" % (kennung or "")[:6],
              file=sys.stderr, flush=True)
    _KONTO_GEPRUEFT[kennung] = (ok, jetzt)
    return ok


def anmeldung_bestaetigt(kopfzeilen):
    """Wie darf_sehen, aber die Marke allein genuegt nicht: Eine mitgeschickte
    Anmeldung muss AnythingLLM bestaetigen (angemeldet), eine Marke ohne Kopf
    braucht ein bestaetigtes Konto dahinter (_konto_bestaetigt, Pruef-Fenster)."""
    if (kopfzeilen.get("Authorization") or "").strip():
        return angemeldet(kopfzeilen)
    marke = marke_aus_kopf(kopfzeilen)
    kennung = marke_kennung(marke)
    return bool(kennung) and marke_gilt(marke) and _konto_bestaetigt(kennung)


def marke_ausstellen(kopfzeilen):
    """Die Marke fuer eine Antwort, die AnythingLLM eben ausgeliefert hat
    (Verlauf, 200). '' = keine Marke ausstellen.

    KI4KI-MARKE-MERKEN: Jetzt liegt eine gueltige Anmeldung vor - der
    einfachste Zeitpunkt, die erlaubten Dokumente zu ermitteln. Beim
    spaeteren Klick auf einen Beleg schickt der Browser nur noch das Cookie.
    """
    kennung = _marken_kennung_der_anfrage(kopfzeilen)
    if not kennung:
        return ""
    bestaetigt_um = time.time()
    try:
        _anmeldung_merken(kopfzeilen, kennung)
        anmeldung = _anmeldung_der_marke(kennung) or kopfzeilen
        # fuellt _DOKZUGANG[kennung] (gleicher Schluessel, siehe erlaubte_dokumente)
        if erlaubte_dokumente(anmeldung) is None:
            print("[Dokzugang] Marke %s: Zugang beim Ausstellen unbekannt - wird beim Klick erfragt"
                  % kennung[:6], file=sys.stderr, flush=True)
        _k = pruefprotokoll.konto_aus(kopfzeilen)
        if _k and not _k.startswith(("sitzung-", "dienst-", "unbekannt")):
            _KONTEN_JE_MARKE[kennung] = (_k, time.time())
            # AnythingLLM hat diese Anmeldung eben bedient: fuer ein Fenster bestaetigt.
            _KONTO_GEPRUEFT[kennung] = (True, bestaetigt_um)
            _konten_speichern()
    except Exception:
        traceback.print_exc(file=sys.stderr)
    return marke_bauen(kennung)


def _dokzugang_speichern():
    """Den aktuellen Zugang atomar auf Platte schreiben (0600)."""
    try:
        jetzt = time.time()
        raus = {k: [sorted(v[0]), v[1]] for k, v in _DOKZUGANG.items()
                if jetzt - v[1] < ZUGANG_DAUER}
        vorlaeufig = _DOKZUGANG_DATEI + ".neu"
        with open(vorlaeufig, "w", encoding="utf-8") as f:
            json.dump(raus, f)
        os.chmod(vorlaeufig, 0o600)
        os.replace(vorlaeufig, _DOKZUGANG_DATEI)
    except Exception:
        traceback.print_exc(file=sys.stderr)


def _dokzugang_laden():
    """Beim Start den gemerkten Zugang zurueckholen, Abgelaufenes weglassen."""
    try:
        if not os.path.exists(_DOKZUGANG_DATEI):
            return
        with open(_DOKZUGANG_DATEI, encoding="utf-8") as f:
            d = json.load(f) or {}
        jetzt = time.time()
        geladen = 0
        for k, v in d.items():
            try:
                titel, wann = v[0], float(v[1])
            except (TypeError, ValueError, IndexError):
                continue
            if jetzt - wann < ZUGANG_DAUER:
                _DOKZUGANG[k] = (set(titel or []), wann)
                geladen += 1
        print("[Dokzugang] %d Zugaenge aus Platte geladen" % geladen,
              file=sys.stderr, flush=True)
    except Exception:
        traceback.print_exc(file=sys.stderr)


_dokzugang_laden()
_konten_laden()


def erlaubte_dokumente(kopfzeilen):
    """Alle Dokumenttitel, die diese Anmeldung sehen darf.

    KI4KI-DOKZUGANG. Der Weg: erst die Arbeitsbereiche dieser Anmeldung
    erfragen, dann je Bereich die Dokumente. Ein Administrator bekommt so
    alle, ein Konto ohne Zuweisung keine - beides ohne Sonderfall im Code.

    Rueckgabe eine Menge kleingeschriebener Titel ohne Endung, oder None,
    wenn sich die Bereiche nicht ermitteln liessen. None bedeutet NICHT
    "alles erlaubt", sondern "unbekannt" - der Aufrufer lehnt dann ab.
    """
    marke = _marken_kennung_der_anfrage(kopfzeilen)
    if not marke:
        return None
    jetzt = time.time()
    gemerkt = _DOKZUGANG.get(marke)
    # S2: hoechstens das Pruef-Fenster aus dem Gemerkten (vorher 300 s).
    if gemerkt and 0 <= jetzt - gemerkt[1] < ZUGANG_PRUEFEN_SEKUNDEN:
        return gemerkt[0]

    bereiche = None
    for weg in ("/api/workspaces", "/api/v1/workspaces"):
        req = urllib.request.Request(ZIEL + weg, method="GET")
        for kopf in ("Authorization", "Cookie"):
            wert = kopfzeilen.get(kopf)
            if wert:
                req.add_header(kopf, wert)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                d = json.load(r) or {}
            liste = d.get("workspaces")
            if liste is None:
                continue
            bereiche = [w.get("slug") for w in liste if w.get("slug")]
            break
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404):
                continue
        except Exception as e:
            print("[Dokzugang] %s: %s" % (weg, str(e)[:80]),
                  file=sys.stderr, flush=True)
    if bereiche is None:
        return None

    erlaubt = set()
    for slug in bereiche:
        titel = titel_im_bereich("/api/workspace/" + slug, kopfzeilen)
        for t in (titel or []):
            stamm = re.sub(r"\.(md|pdf|docx?|xlsx?)$", "", t,
                           flags=re.I).strip().lower()
            if stamm:
                erlaubt.add(stamm)
    _DOKZUGANG[marke] = (erlaubt, jetzt)
    # I-2: die Bereiche dazu (nur im Speicher) - der Altweg prueft daran, ob
    #   die ausgelieferte Datei in einem Bereich dieser Anmeldung liegt.
    _BEREICHE_JE_ZUGANG[marke] = (set(bereiche), jetzt)
    _dokzugang_speichern()   # A4: den Zugang ueber Neustarts hinweg halten
    return erlaubt


def _wurzel_von(schluessel):
    """Der Bereichsordner (dokumente/<bereich>) zu einem PDF-Schluessel - oder None."""
    pfad = PDFS.get(schluessel or "") or _archivdatei(schluessel or "")   # auch Excel/Word (K3-Sperre)
    if not pfad:
        return None
    b = metadaten.bereich_von_pfad(pfad, PDF_ORDNER)
    return os.path.join(PDF_ORDNER, b) if b else None


def _wurzeln_von(schluessel_liste):
    """{Schluessel: Bereichsordner oder None} wie _wurzel_von - die Dokumente
    ohne PDF in EINEM Durchlauf statt je einem durch alle Ablagestufen."""
    pfade = {s: PDFS.get(s or "") for s in schluessel_liste}
    fehlend = [s for s, pfad in pfade.items() if s and not pfad]
    if fehlend:
        pfade.update(_archivdateien(fehlend))
    aus = {}
    for s, pfad in pfade.items():
        b = metadaten.bereich_von_pfad(pfad, PDF_ORDNER) if pfad else None
        aus[s] = os.path.join(PDF_ORDNER, b) if b else None
    return aus


def _ki_frei(s, w):
    if not w:
        return True
    try:
        return metadaten.fuer_ki(s, w)
    except Exception:
        return True


def fuer_ki_freigegeben(name):
    """K3: Sperrt die Metadaten dieses Dokument fuer die KI? True = darf."""
    s = _pdf_schluessel_roh(name) or name
    return _ki_frei(s, _wurzel_von(s))


def dokument_status(name):
    """Kurzer Metadaten-Status fuer Listen ('freigegeben · v3 · gültig bis …') oder ''."""
    s = _pdf_schluessel_roh(name) or name
    w = _wurzel_von(s)
    if not w:
        return ""
    try:
        return metadaten.status_zeile(s, w)
    except Exception:
        return ""


def _teil_dazu(teile, schritt, t0):
    if isinstance(teile, dict):
        teile[schritt] = teile.get(schritt, 0) + int((time.monotonic() - t0) * 1000)


def dokument_stati(namen):
    schl = {n: (_pdf_schluessel_roh(n) or n) for n in namen}
    wurzeln = _wurzeln_von(list(dict.fromkeys(schl.values())))
    aus = {}
    for n, s in schl.items():
        try:
            aus[n] = metadaten.status_zeile(s, wurzeln.get(s)) if wurzeln.get(s) else ""
        except Exception:
            aus[n] = ""
    return aus


def dokument_warnung(name):
    s = _pdf_schluessel_roh(name) or name
    w = _wurzel_von(s)
    if not w:
        return ""
    try:
        return metadaten.warnung(s, w)
    except Exception:
        return ""


ZF_DECKEL = ("Nicht ausgefuehrt: Die Frage meint ein bestimmtes Dokument, sagt aber nicht, welches. Zusammengefasst "
             "ist bereits %s - fasse kein weiteres zusammen. Antworte nur aus diesem Dokument und frag am Ende in "
             "einem Satz, ob es gemeint war oder welches sonst (Kennung, Kunde oder Auftragsnummer).")


def _nach_relevanz(frage, kandidaten):
    woerter = [w for w in re.findall(r"[A-Za-zÄÖÜäöüß0-9][\w\-]{2,}", frage or "") if not _such_fuellwort(w)
               and not re.search(r"bericht|dokument|unterlage|zusammenfass", w, re.I)]
    if not woerter or not kandidaten:
        return []

    def stamm(t):
        return _flach_stamm(re.sub(r"\.(md|pdf|docx?|xlsx?)$", "", str(t or ""), flags=re.I).lower())
    je_stamm = {stamm(k): k for k in kandidaten}
    rang, treffer = [], {}
    try:
        import wortsuche as _ws
        for w in woerter[:3]:           # Schlussreview 9: hoechstens drei Fragewoerter
            try:
                gef, _n = _ws.ueber_verzeichnis(BESTAND, w, hoechstens_arbeiten=12, je_arbeit=1,
                                                erlaubt=lambda t: stamm(t) in je_stamm)
            except Exception:
                gef = []
            for g in gef or []:
                k = je_stamm.get(stamm(g.get("titel")))
                if k:
                    treffer[k] = treffer.get(k, 0) + 1
                    if k not in rang:
                        rang.append(k)
    except Exception:
        traceback.print_exc(file=sys.stderr)
    try:
        kp = assistent.katalog_punkte(woerter, kandidaten)
    except Exception:
        kp = {}
    for k in sorted((k for k in kp if kp[k] and k not in rang), key=lambda k: -kp[k]):
        rang.append(k)
    # Mehr Fragewoerter getroffen zuerst; bei Gleichstand die Reihenfolge des Wortverzeichnisses.
    return sorted(rang, key=lambda k: (-(treffer.get(k, 0) + kp.get(k, 0)), rang.index(k)))


def _hersteller_vermerk(name):
    try:
        return (" [%s]" % gespraechsmodus.HERSTELLER_VERMERK) if assistent.ist_herstellerdatenblatt(name) else ""
    except Exception:
        return ""


def _kunden_vermerk(name):
    try:
        k = assistent.kundenordner(name)
    except Exception:
        k = ""
    return (" [%s: %s]" % (gespraechsmodus.KUNDE_ORDNER, k)) if k else ""


def _modell_vermerke(name):
    """Alle Vermerke hinter einem Dokumentnamen, der zum Modell geht (F8 Kunde/Ordner, F3 Herstellerdatenblatt)."""
    return _kunden_vermerk(name) + _hersteller_vermerk(name)


def _kunden_zeile(name):
    v = _kunden_vermerk(name).strip()
    return (v + "\n") if v else ""


def _dokumentzeile_fuers_modell(name):
    return assistent.dokument_zeile(name) + _modell_vermerke(name)


def _dokzugang_der_marke(kennung):
    """Die Dokumenttitel, die die Anmeldung hinter einer Marke sehen darf - oder None.

    Aus dem Gemerkten nur, solange es juenger als ZUGANG_PRUEFEN_SEKUNDEN ist.
    Danach (oder wenn nichts gemerkt ist) neu bei AnythingLLM erfragt, mit der
    beim Ausstellen gemerkten Anmeldung - das prueft zugleich, ob das Konto
    noch aktiv ist (gesperrt/geloescht: 401) und welche Bereiche es hat.
    None = nicht bestaetigt (keine Anmeldung gemerkt, Anlage nicht erreichbar,
    Konto abgelehnt); der Aufrufer lehnt dann ab. Ein solches Nein wird
    ZUGANG_NEIN_SEKUNDEN gemerkt."""
    jetzt = time.time()
    gemerkt = _DOKZUGANG.get(kennung)
    if gemerkt is not None and 0 <= jetzt - gemerkt[1] < ZUGANG_PRUEFEN_SEKUNDEN:
        return gemerkt[0]
    anmeldung = _anmeldung_der_marke(kennung)
    if not anmeldung:
        return None          # nichts zum Nachfragen - kostet nichts, darum nicht gemerkt
    nein = _ZUGANG_NEIN.get(kennung)
    if nein is not None and 0 <= jetzt - nein < ZUGANG_NEIN_SEKUNDEN:
        return None
    erlaubt = erlaubte_dokumente(anmeldung)
    if erlaubt is None:
        _ZUGANG_NEIN[kennung] = jetzt
    else:
        _ZUGANG_NEIN.pop(kennung, None)
    return erlaubt


def dokument_erlaubt(stamm, kopfzeilen):
    """Darf diese Anmeldung dieses Dokument sehen?

    Im Zweifel nein. Ohne diese Pruefung kam ein Konto ohne jeden
    Bereichszugang an das vollstaendige PDF (11,6 MB), sobald es
    den Namen kannte - und Richtliniennamen sind oeffentlich.

    Beim Klick auf einen Beleg gibt es KEINE Kopfzeilen von AnythingLLM -
    der Browser oeffnet einen neuen Tab und schickt nur das Cookie. Deshalb
    zuerst ueber die Marke nachsehen: Beim Ausstellen wurde gemerkt, was
    diese Sitzung sehen darf. Ohne diesen Weg war jeder
    Fundstellen-Link tot.
    """
    # K3: "fuer KI ausschliessen" / nicht freigegeben gilt fuer alle Wege,
    #   auch fuer den Fundstellen-Link.
    if not fuer_ki_freigegeben(stamm):
        return False
    marke = marke_aus_kopf(kopfzeilen)
    if marke_gilt(marke):
        kennung = marke_kennung(marke)
        if not kennung:
            # S1a: Bis d07d734 liess eine Marke ohne Kennung JEDES Dokument durch.
            print("[Dokzugang] Marke ohne Kennung - abgelehnt (%s)" % (stamm or "")[:40],
                  file=sys.stderr, flush=True)
            return False
        eigene = _marken_kennung_der_anfrage(kopfzeilen) \
            if (kopfzeilen.get("Authorization") or "").strip() else ""
        if eigene and eigene != kennung:
            print("[Dokzugang] Marke gehoert zu anderer Anmeldung - eigene Rechte (%s)"
                  % (stamm or "")[:40], file=sys.stderr, flush=True)
            erlaubt = erlaubte_dokumente(kopfzeilen)
            quelle = eigene
        else:
            erlaubt = _dokzugang_der_marke(kennung)
            quelle = kennung
            if erlaubt is None and eigene:
                # Die Anfrage traegt selbst DIESE Anmeldung (Oberflaeche): die
                # echte Pruefung mit ihr - AnythingLLM entscheidet.
                erlaubt = erlaubte_dokumente(kopfzeilen)
        if erlaubt is None:
            # S1b: Bis d07d734 hiess "nichts gemerkt" hier "lasse durch".
            print("[Dokzugang] Marke gueltig, Zugang nicht bestaetigt - "
                  "abgelehnt (%s)" % (stamm or "")[:40],
                  file=sys.stderr, flush=True)
            return False
    else:
        erlaubt = erlaubte_dokumente(kopfzeilen)
        quelle = _marken_kennung_der_anfrage(kopfzeilen)
    # Auch eine LEERE Liste ist eine Antwort: Dieses Konto darf nichts sehen.
    if not erlaubt:
        return False
    gesucht = re.sub(r"\.(md|pdf|docx?|xlsx?)$", "", stamm or "",
                     flags=re.I).strip().lower()
    if not gesucht:
        return False
    # Verglichen wird AUSSCHLIESSLICH der Abdruck. Der lesbare Teil darf
    #   verstuemmelt sein - er ist Bequemlichkeit fuer Menschen.
    #   fail-closed: Ohne Abdruck auf BEIDEN Seiten kein Zugang. Ein
    #     Rueckfall auf den Namensvergleich waere genau das Loch, das hier
    #     geschlossen wird - Zugang zu EINEM "Angebot" erlaubte bisher ALLE
    #     gleichnamigen, ueber alle Bereiche hinweg. Zulaessig ist das, weil
    #     jedes Dokument durch die Aufnahmekette laeuft und einen Schluessel
    #     bekommt; auch das ueber den Hochladen-Knopf, das nach input/
    #     geschrieben wird.
    meiner = schluessel.abdruck_finden(gesucht, PDFS_ABDRUCK)
    if meiner:
        return any(schluessel.abdruck_finden(t, {meiner: 1}) == meiner
                   for t in erlaubt)
    # UEBERGANGSSTUETZE fuer Dokumente aus der Zeit vor dem Umbau: Sie
    #   tragen keinen Abdruck, und ohne diesen Zweig waeren sie waehrend des
    #   Neu-Einlesens fuer jeden gesperrt. Sie faellt mit Aufgabe 12 weg -
    #   und mit ihr die Fehlerklasse, denn dann hat jedes Dokument einen
    #   Abdruck und der Zweig wird nie mehr erreicht.
    if altweg_aktiv():
        flach = _flach_stamm(gesucht)
        if not (gesucht in erlaubt or any(_flach_stamm(t) == flach for t in erlaubt)):
            return False
        return _altweg_datei_erlaubt(stamm, gesucht, quelle)
    return False


def _altweg_datei_erlaubt(stamm, gesucht, quelle):
    try:
        if len(_grundform_bereiche().get(_grundform(gesucht), ())) > 1:
            print("[Dokzugang] Altname in mehreren Bereichen - abgelehnt (%s)" % (stamm or "")[:40],
                  file=sys.stderr, flush=True)
            return False
        wurzel = _wurzel_von(_pdf_schluessel_roh(stamm) or stamm)
        if not wurzel:
            return True
        gemerkt = _BEREICHE_JE_ZUGANG.get(quelle or "")
        if not gemerkt:
            print("[Dokzugang] Altname, Bereiche der Anmeldung unbekannt - abgelehnt (%s)" % (stamm or "")[:40],
                  file=sys.stderr, flush=True)
            return False
        if os.path.basename(wurzel) in {_ordnername(b) for b in gemerkt[0]}:
            return True
        print("[Dokzugang] Altname, Datei in fremdem Bereich - abgelehnt (%s)" % (stamm or "")[:40],
              file=sys.stderr, flush=True)
        return False
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return False


_GRUNDFORM_BEREICHE = {"index": None, "von": None}


def _grundform_bereiche():
    """{Grundform eines PDF-Dateistamms: Bereiche, in denen eine PDF so heisst} -
    neu gebaut, sobald pdfs_einlesen den Index ersetzt (Vergleich ueber die Identitaet)."""
    pdfs = PDFS
    if _GRUNDFORM_BEREICHE["von"] is not pdfs:
        idx = {}
        for pfad in set(pdfs.values()):
            b = metadaten.bereich_von_pfad(pfad, PDF_ORDNER)
            if not b:
                continue
            name = os.path.basename(pfad)
            name = name[:-4] if name.lower().endswith(".pdf") else name
            idx.setdefault(_grundform(name), set()).add(b)
        _GRUNDFORM_BEREICHE.update(index=idx, von=pdfs)
    return _GRUNDFORM_BEREICHE["index"] or {}


def _flach_stamm(text):
    t = (text or "").lower()
    for alt, neu in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        t = t.replace(alt, neu)
    return re.sub(r"[^a-z0-9]", "", t)


def _ohne_ki_sperre(namen):
    try:
        paare = [(n, _pdf_schluessel_roh(n) or n) for n in (namen or [])]
        wurzeln = _wurzeln_von([s for _n, s in paare])
        return [n for n, s in paare if _ki_frei(s, wurzeln.get(s))]
    except Exception:
        return list(namen or [])


def nur_erlaubte(titel, kopfzeilen):
    """Aus einer Titelliste nur die, die diese Anmeldung sehen darf.

    A2-Fix: Der Rueckfall auf den Gesamtbestand - wenn ein
    Bereich keine eigene Titelliste hat (leer oder Weltenkonflikt der
    beiden Anmeldearten) - oeffnete sonst ALLE 1256 Dokumente. Die Anlage
    fasste dann ein fremdes Dokument zusammen oder zaehlte fremde Titel
    auf, obwohl bereich_sichtbar nur den Bereich IM PFAD prueft, nicht das
    einzelne Dokument. Hier liegt die volle AnythingLLM-Sitzung vor (der
    Nutzer chattet gerade), darum sieben wir direkt ueber
    erlaubte_dokumente - nicht ueber den Marken-Weg mit seinem
    Uebergangsnetz, das im Chat-Kontext zu grosszuegig waere.

    Laesst sich der Zugang nicht ermitteln (None), wird nichts
    durchgelassen - im Zweifel nein.
    """
    erlaubt = erlaubte_dokumente(kopfzeilen)
    if not erlaubt:
        return []
    flach_erlaubt = {_flach_stamm(x) for x in erlaubt}
    raus = []
    for t in (titel or []):
        gesucht = re.sub(r"\.(md|pdf|docx?|xlsx?)$", "", t or "",
                         flags=re.I).strip().lower()
        if gesucht and (gesucht in erlaubt
                        or _flach_stamm(gesucht) in flach_erlaubt):
            raus.append(t)
    return raus


def bereichs_pruefer(pfad, kopfzeilen):
    namen = namen_der_anfrage(pfad, kopfzeilen)
    if not namen:
        return None
    grund = {re.sub(r"\.(md|pdf|docx?|xlsx?)$", "", n or "", flags=re.I).strip().lower() for n in namen}
    flach = {_flach_stamm(g) for g in grund if g}

    def pruef(name):
        g = re.sub(r"\.(md|pdf|docx?|xlsx?)$", "", name or "", flags=re.I).strip().lower()
        return bool(g) and (g in grund or _flach_stamm(g) in flach)
    return pruef


def erlaubt_pruefer(kopfzeilen):
    """Ein Pruefer name->bool fuer die woertliche Suche (A3).

    Liefert None, wenn sich der Zugang nicht ermitteln laesst - dann soll
    der Aufrufer die woertliche Suche ganz auslassen (im Zweifel nichts
    beilegen), statt aus dem ganzen Bestand zu zitieren. Wie nur_erlaubte
    ueber die volle Chat-Sitzung, nicht ueber den Marken-Weg.
    """
    erlaubt = erlaubte_dokumente(kopfzeilen)
    if not erlaubt:
        return None
    flach_erlaubt = {_flach_stamm(x) for x in erlaubt}

    def pruef(name):
        g = re.sub(r"\.(md|pdf|docx?|xlsx?)$", "", name or "",
                   flags=re.I).strip().lower()
        return bool(g) and (g in erlaubt or _flach_stamm(g) in flach_erlaubt)

    return pruef


# --- KI4KI-POSITIVLISTE: destruktive Verwaltungsbefehle -------------------
# AnythingLLM reicht ueber Schluessel + Port 3001 die VOLLE Verwaltung durch:
# Nutzer anlegen/loeschen, Instanz-Einstellungen aendern, API-Schluessel
# ausstellen. Der Proxy ist die einzige Tuer - hier gehoert der Riegel.
#
# NICHT betroffen (bewusst): Chat, Belege, Dokument-Upload und Einbettung
#   (die Aufnahme ueber n8n braucht sie), und die Oberflaeche der Nutzer,
#   die ueber /api/... spricht - NICHT ueber /api/v1/admin. Getroffen wird
#   nur die entwickler-seitige Verwaltung (/api/v1/admin, /api/v1/system)
#   mit aendernden Methoden.
#
# Standard "melden": NICHTS wird gesperrt, jeder solche Aufruf steht nur im
# Protokoll. So bricht nichts Legitimes, bevor jemand die Meldungen gesehen
# hat. Erst wenn dort nur die erwarteten Aufrufe stehen, auf "sperren"
# stellen (KI4KI_POSITIVLISTE=sperren).
POSITIVLISTE = (os.environ.get("KI4KI_POSITIVLISTE") or "melden").strip().lower()
_VERWALTUNG = re.compile(r"^/api/v1/(admin|system)(/|$)")
_AENDERNDE_METHODEN = ("POST", "PUT", "PATCH", "DELETE")


def verwaltungsbefehl(methode, pfad):
    """Ein aendernder Verwaltungsbefehl an AnythingLLMs Entwickler-Schnittstelle?"""
    return methode in _AENDERNDE_METHODEN and \
        bool(_VERWALTUNG.match((pfad or "").split("?")[0]))


# Wohin n8n seinen Anstoss legt. Der Waechter sieht in dieselbe Datei.
ANSTOSS_DATEI = (os.environ.get("KI4KI_ANSTOSS")
                 or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 ".anstoss"))
ANSTOSS = re.compile(r"^/anstoss/?$")


# Der Weg, auf dem n8n von aussen angestossen wird. Leer = kein Aufruf.
#
# Zwei Anlagen, zwei Wege zur selben Sache:
#   Auf dem Ursprungssystem macht die Verarbeitung die Skript-Kette (Zyklus), und
#   der Waechter liest die Anstoss-Datei. n8n weckt nur.
#   Im Partner-Paket gibt es weder Waechter noch Zyklus - dort MUSS n8n
#   die Arbeit tun, und eine Datei liest niemand.
# Deshalb legt der Upload beides ab: die Datei fuer den Waechter UND, wenn
# dieser Weg gesetzt ist, einen Aufruf an n8n. Wer nur eins von beidem
# betreibt, setzt das andere einfach nicht.
AUFNAHME_HAKEN = os.environ.get("KI4KI_AUFNAHME_HAKEN") or ""


def aufnahme_anstossen(grund=""):
    """n8n von aussen anstossen. Wirft nie - ein Upload ist auch dann
    angekommen, wenn die Aufnahme gerade nicht erreichbar ist."""
    if not AUFNAHME_HAKEN:
        return False, "kein Aufnahme-Weg eingestellt"
    try:
        daten = json.dumps({"grund": (grund or "Upload")[:120]}).encode()
        a = urllib.request.Request(
            AUFNAHME_HAKEN, data=daten,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(a, timeout=20) as r:
            return True, "n8n angestossen (HTTP %s)" % r.status
    except Exception as e:
        # Kein Abbruch: Die Datei liegt im Eingang, der Zeitplan holt sie
        # spaetestens beim naechsten Durchgang.
        return False, str(e)[:120]


def anstoss_ablegen(grund=""):
    """Die Anstoss-Datei schreiben. Rueckgabe (ok, Meldung).
    """
    try:
        with open(ANSTOSS_DATEI, "w", encoding="utf-8") as fh:
            fh.write("%d %s\n" % (int(time.time()), (grund or "n8n")[:120]))
        return True, "Anstoss abgelegt"
    except Exception as e:
        return False, str(e)[:150]

def dokumente_im_bereich(pfad, kopfzeilen):
    """Zahl fuer die Zwischenstandszeile - oder None, wenn unbekannt."""
    m = re.match(r"^/api/workspace/([^/]+)/", pfad or "")
    if not m:
        return None
    slug = m.group(1)
    jetzt = time.time()
    gemerkt = _ANZAHL.get(slug)
    if gemerkt and jetzt - gemerkt[1] < (ANZAHL_HALTBAR if gemerkt[0] else 15):
        return gemerkt[0]
    # AnythingLLM hat zwei getrennte Anmeldewelten:
    #   /api/v1/...  erwartet einen API-Schluessel  (n8n, Wartungsskripte)
    #   /api/...     erwartet den Sitzungs-Token    (Browser-Oberflaeche)
    # Gemessen: /api/v1/workspace/auw antwortet mit
    # API-Schluessel 200, ohne 403 - und /api/workspace/auw weist denselben
    # API-Schluessel mit 401 ab. Wer nur /api/v1/ fragt, bekommt aus dem
    # Browser also nie eine Antwort, und die Zwischenstandszeile faellt auf
    # den Gesamtbestand zurueck (1094 statt 47).
    # Deshalb beide Wege der Reihe nach - der erste, der antwortet, zaehlt.
    n = None
    letzter_fehler = "keine Antwort"
    for weg in ("/api/workspace/", "/api/v1/workspace/"):
        req = urllib.request.Request(ZIEL + weg + slug, method="GET")
        for kopf in ("Authorization", "Cookie"):
            wert = kopfzeilen.get(kopf)
            if wert:
                req.add_header(kopf, wert)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                w = json.load(r).get("workspace")
            w = w[0] if isinstance(w, list) else w
            n = len((w or {}).get("documents") or [])
            break
        except Exception as e:
            letzter_fehler = "%s -> %s" % (weg, str(e)[:70])
    try:
        if n is None:
            raise RuntimeError(letzter_fehler)
    except Exception as e:
        # Vorher still. Wenn das hier fehlschlaegt, nennt die
        # Zwischenstandszeile den Gesamtbestand statt der Dokumente des
        # Bereichs - und niemand sieht, warum.
        # Bleibt als Meldung stehen: Wenn diese Abfrage scheitert, nennt
        # die Zwischenstandszeile den Gesamtbestand statt der Dokumente des
        # Bereichs - und ohne diese Zeile sieht niemand, warum.
        print("[Anzahl] %s: %s" % (slug, str(e)[:150]),
              file=sys.stderr, flush=True)
        return None
    _ANZAHL[slug] = (n, jetzt)
    return n


def titel_im_bereich(pfad, kopfzeilen):
    """Titel dieses Bereichs ohne KI-gesperrte - oder None, wenn der Bereich
    unbekannt ist. [] heisst: der Bereich ist bekannt und LEER."""
    roh = _titel_im_bereich_roh(pfad, kopfzeilen)
    if roh is None:
        return None
    return _ohne_ki_sperre(roh)


def namen_der_anfrage(pfad, kopfzeilen):
    """Die Dokumente, aus denen DIESE Anfrage antworten darf.

    Massgeblich ist der Arbeitsbereich der Anfrage: Ein Bereich antwortet
    nur aus seinen eigenen Dokumenten. Ein leerer Bereich bleibt leer -
    dann antwortet der Chat-Modus aus Allgemeinwissen, der Abfrage-Modus
    sagt "nicht gefunden".

    Nur wenn sich der Bereich gar nicht ermitteln laesst (None), gilt die
    kontoweite Menge der erlaubten Dokumente als Rueckfall."""
    namen = titel_im_bereich(pfad, kopfzeilen)
    if namen is None:
        return nur_erlaubte(BESTAND.titel(), kopfzeilen) or []
    return namen


def _titel_im_bereich_roh(pfad, kopfzeilen):
    """Die Dokumenttitel eines Arbeitsbereichs - oder None.

    Fast dieselbe Abfrage wie dokumente_im_bereich, aber mit den Titeln
    statt nur der Zahl. Bewusst als eigene Funktion mit eigenem
    Zwischenspeicher: dokumente_im_bereich laeuft bei JEDER Anfrage und
    darf nicht umgebaut werden, nur damit Bestandsfragen (die selten sind)
    etwas mehr bekommen.

    Auch hier beide Anmeldewelten der Reihe nach - aus dem Browser kommt
    ein Sitzungs-Token, aus n8n ein API-Schluessel, und jede der beiden
    Routen weist die jeweils andere ab.
    """
    m = re.match(r"^/api/(?:v1/)?workspace/([^/]+)", pfad or "")
    if not m:
        return None
    slug = m.group(1)
    jetzt = time.time()
    gemerkt = _TITEL.get(slug)
    # Ein leerer Bereich nur 15 s gemerkt: nach dem ersten Upload soll die
    # Anlage nicht 5 Minuten lang 'noch keine Dokumente' sagen.
    if gemerkt and jetzt - gemerkt[1] < (ANZAHL_HALTBAR if gemerkt[0] else 15):
        return gemerkt[0]
    fehler = False
    codes = {}
    for weg in ("/api/workspace/", "/api/v1/workspace/"):
        req = urllib.request.Request(ZIEL + weg + slug, method="GET")
        for kopf in ("Authorization", "Cookie"):
            wert = kopfzeilen.get(kopf)
            if wert:
                req.add_header(kopf, wert)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                w = json.load(r).get("workspace")
            w = w[0] if isinstance(w, list) else w
            titel = []
            for d in ((w or {}).get("documents") or []):
                # Zuerst der lesbare Titel aus der abgelegten Datei. Was
                # ueber die Schnittstelle kommt, ist der normalisierte
                # Dateiname - fuer eine Liste, die jemand liest, ist das
                # die schlechtere Wahl.
                name = _titel_aus_json(d.get("docpath"))
                if not name:
                    name = d.get("title") or d.get("filename") or ""
                    if not name and d.get("metadata"):
                        try:
                            name = (json.loads(d["metadata"]) or {}).get("title") or ""
                        except Exception:
                            name = ""
                # Aus "BS-00-000.md-<uuid>.json" wieder "BS-00-000.md" machen.
                name = re.sub(r"\.md-[0-9a-f-]{36}\.json$", ".md", name)
                if name:
                    titel.append(name)
            if isinstance(w, dict):
                _TITEL[slug] = (titel, jetzt)
                return titel
        except Exception as e:
            if isinstance(e, urllib.error.HTTPError):
                codes[weg] = e.code
            if "403" in str(e):
                continue     # kein Zugang dieser Sitzung zu dem Bereich - normal, kein Fehler
            print("[Titel] %s%s: %s" % (weg, slug, str(e)[:90]),
                  file=sys.stderr, flush=True)
            fehler = True
    if codes.get("/api/workspace/") == 401 and codes.get("/api/v1/workspace/") in (401, 403):
        _zugang_abgelaufen_merken(slug, kopfzeilen)
    # Technischer Fehler (Zeitablauf, 5xx): lieber "keine Dokumente" als der
    # Rueckfall auf alle Bereiche des Kontos. None nur bei "kein Zugang".
    return [] if fehler else None


_TITELNAMEN = {}
_TITELNAMEN_STAND = [0.0]


def titelnamen():
    """Lesbarer Titel -> Name, unter dem die Datei abgelegt ist.

    Vorgabe: Das Modell soll den Titel lesen, die Verlinkungen
       aber immer an den Dateinamen haengen.

    Die Ablage traegt beides: Der Dateiname ist der Speichername, das Feld
    "title" darin ist, was das Modell zu sehen bekommt.

        XY00-Beispiel-Handbuch.md-<uuid>.json
        "title": "[XY00] Beispiel-Handbuch.md"

    Es werden ZWEI Formen eingetragen: der Titel selbst und derselbe
      ohne fuehrendes Klammer-Kuerzel. Das Modell laesst "[HW14] " weg -
      es haelt die Klammer fuer eine Literaturangabe. Ohne die zweite Form
      bleibt genau der Fall unverlinkt, der am haeufigsten vorkommt.

    Wird hoechstens alle fuenf Minuten neu gelesen. Bei 1249 Dokumenten
      sind das 1249 Dateizugriffe; bei jeder Antwort waere das zu teuer.
    """
    global _TITELNAMEN
    jetzt = time.time()
    if _TITELNAMEN and jetzt - _TITELNAMEN_STAND[0] < 300:
        return _TITELNAMEN
    mehrdeutig = set()
    neu = {}
    try:
        for wurzel, _, dateien in os.walk(BESTAND_ORDNER):
            for d in dateien:
                if not d.endswith(".json"):
                    continue
                stamm = re.sub(r"\.md-[0-9a-f-]{36}\.json$", "", d)
                if stamm == d:
                    continue
                titel = _titel_aus_json(
                    os.path.relpath(os.path.join(wurzel, d), BESTAND_ORDNER))
                if not titel:
                    continue
                if titel.endswith(".md"):
                    titel = titel[:-3]
                formen = [titel]
                # Zweite Form: ohne fuehrendes "[XY] ". Genau die
                #   schreibt das Modell.
                ohne = re.sub(r"^\[[^\]]{1,12}\]\s*", "", titel)
                if ohne != titel and len(ohne) >= 6:
                    formen.append(ohne)
                for f in formen:
                    if f == stamm:
                        continue
                    if f in neu and neu[f] != stamm:
                        mehrdeutig.add(f)
                    neu[f] = stamm
    except Exception as e:
        print("[Titelnamen] %s" % str(e)[:100], file=sys.stderr, flush=True)
        return _TITELNAMEN
    for f in mehrdeutig:
        neu.pop(f, None)
    # Austauschen statt leeren: wer das alte Verzeichnis gerade durchlaeuft, laeuft weiter.
    _TITELNAMEN = neu
    _TITELNAMEN_STAND[0] = jetzt
    return _TITELNAMEN


def bestandsschluessel(anzeigetitel, nachladen=True, eindeutig=False):
    """Vom lesbaren Titel zurueck auf den Namen, unter dem der Bestand
    das Dokument fuehrt.

    Die Anzeige zeigt "LE Klangpruefung" (aus dem Feld "title"), der
    Bestand fuehrt "LE-Klangpruefung.md" (nach Dateiname). Ohne diese
    Umrechnung findet BESTAND.hol() nichts, und die Zusammenfassung faellt
    unbemerkt auf den gewoehnlichen Suchweg zurueck.
    """
    if not anzeigetitel:
        return None
    try:
        if nachladen:
            BESTAND.aktualisiere()
        alle = BESTAND.titel()
    except Exception:
        return anzeigetitel
    if anzeigetitel in alle:
        return anzeigetitel
    # Ueber den ABDRUCK, nicht ueber die Grundform: assistent._flach wirft
    #   alles ausser a-z0-9 weg und macht aus zwei gleichnamigen Dokumenten
    #   wieder eines - genau die Fehlerklasse, die dieser Umbau beseitigt.
    meiner = schluessel.abdruck_finden(anzeigetitel, PDFS_ABDRUCK)
    if meiner:
        for t in alle:
            if schluessel.abdruck_finden(schluessel.ohne_uuid(t),
                                         {meiner: 1}) == meiner:
                return t
    # UEBERGANGSSTUETZE fuer Titel aus der Zeit vor dem Umbau. Faellt weg,
    #   sobald nur_ueber_altweg() 0 meldet.
    ziel = assistent._flach(
        anzeigetitel[:-3] if anzeigetitel.endswith(".md") else anzeigetitel)
    treffer = [t for t in alle
               if assistent._flach(t[:-3] if t.endswith(".md") else t) == ziel]
    if eindeutig:
        return treffer[0] if len(treffer) == 1 else None
    return treffer[0] if treffer else None


def _titel_aus_json(docpath):
    """Den lesbaren Titel aus der Dokument-Ablage holen.

    AnythingLLM gibt ueber die Schnittstelle den normalisierten Dateinamen
    zurueck ("DVS-2290-praktischer-Leitfaden"). Der lesbare Titel
    ("DVS 2290 praktischer Leitfaden") steht im Feld "title" der abgelegten
    JSON-Datei, und "docpath" sagt, wo sie liegt.

    Die Dateien tragen den vollen Dokumenttext; deshalb wird nur der Anfang
    gelesen. Der Titel steht in den ersten Zeilen, der Rest waere bei 1249
    Dokumenten unnoetiger Aufwand.
    """
    if not docpath:
        return None
    pfad = os.path.join(BESTAND_ORDNER, docpath)
    if not os.path.exists(pfad):
        return None
    try:
        with open(pfad, encoding="utf-8") as fh:
            kopf = fh.read(4000)
        m = re.search(r'"title"\s*:\s*"((?:[^"\\]|\\.)*)"', kopf)
        if not m:
            return None
        return json.loads('"%s"' % m.group(1))
    except Exception:
        return None


_OFFICE_ORIGINAL = (".docx", ".doc", ".odt", ".rtf", ".pptx", ".ppt", ".odp")


def _basis_von(pfad):
    """Unter welcher der beiden Wurzeln liegt dieser Pfad?

    Derselbe Ordner ist ZWEIMAL eingehaengt: ./dokumente steht im
      Container einmal nur lesbar (KI4KI_PDFS) und einmal schreibbar
      (KI4KI_EINGANG). Wer einen Pfad aus dem einen Baum gegen die andere
      Wurzel rechnet, bekommt "../<zweiter name>/<bereich>/..." - der
      Bereich heisst dann ".." und der Schluessel trifft nie.

    os.path.abspath, NICHT realpath: Im Container sind die beiden
      Einhaengepunkte getrennt, realpath fuehrt sie nicht zusammen; auf der
      Platte waere eine davon ein Verweis, und realpath machte aus dem
      Eingangsbaum wieder den Lesebaum. Die laengere Wurzel gewinnt, damit
      eine Wurzel unterhalb der anderen richtig zugeordnet wird.
    """
    p = os.path.abspath(str(pfad or ""))
    for w in sorted({PDF_ORDNER, EINGANG_ORDNER}, key=len, reverse=True):
        if not w:
            continue
        a = os.path.abspath(w)
        if p == a or p.startswith(a + os.sep):
            return w
    return PDF_ORDNER


def _loesch_wurzel(pdf):
    """Der BEREICHSORDNER zu einer Datei unter <bereich>/loeschen/...

    Hier stand zweimal os.path.dirname() - "der Ordner ueber
      loeschen/". Richtig, solange die Datei FLACH dort lag. Seit die Wache
      auch Unterordner abgeht, ist es falsch: Bei
      loeschen/Kunde/470099/x.pdf kam "loeschen/Kunde" heraus statt des
      Bereichs.
    """
    basis = _basis_von(os.path.dirname(pdf))
    rel = os.path.relpath(pdf, basis).replace(os.sep, "/").split("/", 1)
    if len(rel) > 1:
        return os.path.join(basis, rel[0])
    return os.path.dirname(os.path.dirname(pdf))


def _schluessel_der_datei(wurzel, dateiname):
    """(Schluessel, Abdruck) dieses Dokuments - oder (None, None).

    Der Abdruck wird AUS DEM KENNPFAD gerechnet, nicht aus dem fertigen
      Schluessel herausgeschnitten. Im Schluessel steht hinter dem Abdruck
      noch die Endung; die letzten zehn alphanumerischen Zeichen sind dort
      also NICHT der Abdruck. Beim Wiederfinden faellt das nicht auf, weil
      abdruck_finden alle Fenster durchgeht - beim ANLEGEN des Verzeichnisses
      wuerde es jeden Eintrag falsch machen.
    """
    basis = _basis_von(wurzel)
    rel = os.path.relpath(os.path.join(wurzel, dateiname), basis)
    teile = rel.replace(os.sep, "/").split("/", 1)
    if len(teile) < 2:
        return None, None
    if dateiname.lower().endswith(".pdf"):
        stamm = dateiname[:-4]
        for e in _OFFICE_ORIGINAL:
            if os.path.exists(os.path.join(wurzel, stamm + e)):
                teile = os.path.relpath(
                    os.path.join(wurzel, stamm + e),
                    basis).replace(os.sep, "/").split("/", 1)
                break
    try:
        kpfad = schluessel.kennpfad(teile[0], teile[1])
        return schluessel.schluessel(teile[0], teile[1]), \
            schluessel.fingerabdruck(kpfad)
    except ValueError:
        return None, None


def _bereiche_melden():
    """Die Bereichsnamen an bestand.py geben - einmal je Index-Lauf.

    Ohne sie kann _anzeige() den Bereichsvorspann nicht erkennen und wirft
    nichts ab; Katalog und Kennung blieben dann leer. Absichtlich hier und
    nicht beim Start: Ein neu angelegter Bereich ist damit sofort dabei.
    """
    try:
        import bestand as _bst
        _bst.bereiche_setzen(sorted(os.listdir(EINGANG_ORDNER)))
    except Exception:
        pass


def pdfs_einlesen():
    """Alle Quell-PDFs einlesen - auch die in den Abteilungsordnern.

    Frueher stand hier glob("*.pdf") ueber die oberste Ebene. Damit fehlten
    dem Proxy alle Dokumente aus inbox/<abteilung>/: Ihre Zitate liessen
    sich nicht im Original nachschlagen, und jede Antwort daraus trug
    "Fundstelle nicht automatisch bestimmbar" - obwohl der Inhalt stimmte.

    os.walk statt glob hat einen zweiten Grund: In Dateinamen wie
    "[Ehr06] Faserverbundkunststoffe..." liest glob die eckigen Klammern
    als Zeichenklasse.
    """
    global PDFS, PDFS_GRUND, PDFS_ABDRUCK
    _bereiche_melden()
    _pdfs_geaendert()
    # Neu gebaut wird abseits und erst am Ende ausgetauscht: Der Katalog-Faden
    # liest parallel und hielte einen halb gefuellten Index fuer den Bestand.
    pdfs, grund, abdruck = {}, {}, {}
    for wurzel, _, dateien in os.walk(PDF_ORDNER):
        for d in dateien:
            klein = d.lower()
            if not klein.endswith(DOKUMENTENDUNGEN):
                continue
            voll = os.path.join(wurzel, d)
            sl, ab = _schluessel_der_datei(wurzel, d)
            if sl:
                # WIEDERFINDEN gilt fuer jedes Dokument ...
                abdruck.setdefault(ab, sl)
            if not klein.endswith(".pdf"):
                # ... ANZEIGEN nur fuer PDF: Nur sie hat Seiten, auf die ein
                # Beleg springen kann. Ein Eintrag in PDFS ohne Datei
                # brächte den Sprung ins Leere.
                continue
            if sl:
                pdfs[sl] = voll
                grund.setdefault(_grundform(sl), sl)
            pdfs.setdefault(d[:-4], voll)
            grund.setdefault(_grundform(d[:-4]), d[:-4])
    PDFS, PDFS_GRUND, PDFS_ABDRUCK = pdfs, grund, abdruck
    try:
        import bestand as _bst
        _bst.abdruecke_setzen(PDFS_ABDRUCK)
    except Exception:
        pass
    _pdfs_geaendert()
    return len(PDFS)


def nur_ueber_altweg():
    """Wie viele Dokumente im Bestand tragen KEINEN Abdruck?

    Gezaehlt werden Ablagedateien, nicht Protokollzeilen. Ein Log, das je
      Versuch anhaengt, war in diesem Projekt schon einmal als Mengenzaehler
      gelesen worden.

    Rueckgabe -1 heisst "nicht lesbar". NICHT 0 - eine 0 hiesse "die Stuetze
    darf weg", und das waere aus einem Lesefehler geschlossen.
    """
    ohne = 0
    try:
        for w, _u, dateien in os.walk(BESTAND_ORDNER):
            for d in dateien:
                if not d.endswith(".json"):
                    continue
                # NUR echte Ablage-Eintraege zaehlen. AnythingLLM haengt
                #   an jeden Uploadnamen '-<kennung>.json'; wo nichts
                #   abgeschnitten wird, ist es eine fremde Datei. Ohne diese
                #   Zeile hielte eine einzige beliebige .json im Ordner die
                #   Uebergangsstuetze fuer immer am Leben - genau das
                #   Versagen, das die Kopplung verhindern soll. Gefunden,
                #   weil die Pruefung ihren eigenen Katalog dort ablegte.
                if schluessel.ohne_uuid(d) == d[:-len(".json")]:
                    continue
                if not schluessel.abdruck_finden(schluessel.ohne_uuid(d),
                                                 PDFS_ABDRUCK):
                    ohne += 1
    except Exception:
        return -1
    return ohne


def altweg_aktiv():
    """Steht die Uebergangsstuetze noch im Code?
    """
    return any(schluessel.abdruck_finden(k, PDFS_ABDRUCK) is None for k in PDFS)


def _grundform(name):
    """Kleinschreibung, nur Buchstaben und Ziffern.

    Damit fallen Leerzeichen (auch geschuetzte), Binde- und Unterstriche
    weg - genau die Zeichen, an denen der exakte Vergleich scheitert.
    """
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


# Nutzermeldungen bei nicht erreichbarer Gegenstelle; der Grund steht nur im Protokoll.
TEXT_NICHT_ERREICHBAR = "Die Wissensdatenbank ist gerade nicht erreichbar. Versuch es gleich noch einmal."

_AKADEMISCHE_TITEL = {"prof", "dr", "dipl", "ing", "habil", "rer", "nat", "med", "phil", "mult",
                      "msc", "bsc", "mba", "jun", "priv", "doz"}

_PDFS_SPERRE = threading.Lock()
_PDFS_STAND = [0.0]
# Zaehlt jeden Neuaufbau von PDFS; abgeleitete Verzeichnisse bauen sich daran neu.
_PDFS_GENERATION = [0]


def _pdfs_geaendert():
    _PDFS_GENERATION[0] += 1

# Die laufende Frage und ihre Quellen - fuer die Abbildungs-Auswahl unter
# der Antwort (ThreadingHTTPServer: ein Thread je Anfrage).
_ANFRAGE = threading.local()


def _pdfs_erneuern_wenn_faellig():
    """Das PDF-Verzeichnis nachladen - gedrosselt.

    Der Index entsteht beim Start. Auf einer frischen Anlage startet der
    Proxy aber IMMER, bevor das erste PDF existiert - ohne Nachladen
    blieben gelbe Markierung, Beleg-Sprung und Abbildungs-Ausgabe
    dauerhaft ohne Original ("Fundstelle nicht automatisch bestimmbar"),
    bis jemand den Proxy von Hand neu startet. Dieselbe Fehlerklasse wie
    beim Wortverzeichnis: abgesichert war, was da ist - nicht, was noch
    fehlt. Und: Die Aufnahme VERSCHIEBT Dateien (input/ -> archiv/), auch
    ein gemerkter Pfad kann also veralten.

    Hoechstens alle 15 Sekunden, sonst bezahlt jede vergebliche Suche
    einen kompletten Verzeichnislauf.
    """
    jetzt = time.time()
    with _PDFS_SPERRE:
        if jetzt - _PDFS_STAND[0] < 15:
            return
        _PDFS_STAND[0] = jetzt
        pdfs_einlesen()


def _beleg_tor(route, tor, dok):
    """Welches Tor hat den Beleg-Klick abgewiesen?

    Die entscheidende Angabe ist `abdruck`: Traegt der geschriebene
      Name einen Abdruck, den PDFS_ABDRUCK kennt, ist der Name in Ordnung
      und es liegt an Datei oder Recht. Kennt ihn niemand, ist schon der
      Name in der Antwort falsch - dann ist es derselbe Fehler wie der
      Schluesselsalat im Antworttext, nicht ein zweiter.

    Gibt KEINEN Dokumentnamen aus - nur Laenge und Ja/Nein. Diese
      Zeile landet im Protokoll, und Protokolle werden weitergereicht.
    """
    try:
        bekannt = "ja" if schluessel.abdruck_finden(dok or "",
                                                    PDFS_ABDRUCK) else "nein"
        print("[Beleg-Tor] %s abgewiesen bei '%s' (Name %d Zeichen, "
              "Abdruck bekannt: %s)" % (route, tor, len(dok or ""), bekannt),
              file=sys.stderr, flush=True)
    except Exception:
        pass


def _pdf_schluessel_roh(name):
    """Den echten Schluessel in PDFS zu einem geschriebenen Namen finden.

    Drei Wege, in dieser Reihenfolge:
      1. genau so geschrieben,
      2. ueber den ABDRUCK - die einzige Form, die alle neun
         Normalisierungen des Hauses uebersteht,
      3. ueber die Grundform (Uebergangsstuetze fuer Namen aus der Zeit vor
         dem Umbau; faellt weg, sobald nur_ueber_altweg() 0 meldet).

    EINE Funktion fuer 32 Aufrufstellen - nachgezaehlt, nicht behauptet.
      Die Vergleiche in mit_verweisen, dokument_erlaubt und im Loeschweg
      gehen daran VORBEI und sind einzeln umgestellt; der Kommentar, der hier
      frueher "alle sieben Nachschlagestellen" versprach, stimmte nie.
    """
    if not name:
        return None
    if name in PDFS:
        return name
    treffer = schluessel.abdruck_finden(name, PDFS_ABDRUCK)
    if treffer:
        return PDFS_ABDRUCK[treffer]
    for endung in (".pdf", ".md"):
        if name.lower().endswith(endung):
            kurz = name[:-len(endung)]
            if kurz in PDFS:
                return kurz
            name = kurz
            break
    return PDFS_GRUND.get(_grundform(name))


def _pdf_schluessel(name):
    """Wie _pdf_schluessel_roh - aber bei Fehlschlag einmal nachladen.

    Fehlschlag heisst: Schluessel unbekannt ODER der gemerkte Pfad
    existiert nicht mehr (Datei von der Aufnahme verschoben).
    """
    s = _pdf_schluessel_roh(name)
    if s and os.path.exists(PDFS.get(s, "")):
        return s
    if not name:
        return None
    _pdfs_erneuern_wenn_faellig()
    return _pdf_schluessel_roh(name)


_SEITENZAHLEN = {}


class _Dauerspeicher(object):

    HOECHSTENS = 20000      # Eintraege je Art; darueber fallen die aeltesten weg
    _gemeldet = set()

    @classmethod
    def _melden(cls, art, text):
        if art not in cls._gemeldet:
            cls._gemeldet.add(art)
            print("[Bestand] %s" % text, file=sys.stderr, flush=True)

    def __init__(self, pfad):
        self.pfad = pfad or ""
        self._daten = None
        self._neu = False
        self._sperre = threading.Lock()

    @staticmethod
    def schluessel(*teile):
        return hashlib.sha1(repr(teile).encode("utf-8", "replace")).hexdigest()[:24]

    def _laden(self):
        if self._daten is not None:
            return
        d = {}
        if self.pfad:
            try:
                with open(self.pfad, encoding="utf-8") as fh:
                    d = json.load(fh) or {}
            except Exception:
                d = {}
        # M1: gueltiges JSON vom falschen Typ ([1], {"s": 5}) gilt als leer - der naechste Sichern-Lauf repariert es.
        daten = {"s": {}, "k": {}}
        try:
            if not isinstance(d, dict) or any(d.get(a) is not None and not isinstance(d.get(a), dict) for a in daten):
                raise TypeError("Zusatzdatei vom falschen Typ")
            for a in daten:
                daten[a] = {k: v for k, v in (d.get(a) or {}).items() if isinstance(v, int)}
        except Exception:
            daten = {"s": {}, "k": {}}
            self._neu = True
            self._melden("typ", "Zusatzdatei hat die falsche Form - gilt als leer")
        self._daten = daten

    def hole(self, art, schluessel):
        with self._sperre:
            self._laden()
            return self._daten[art].get(schluessel)

    def setze(self, art, schluessel, wert):
        with self._sperre:
            self._laden()
            if self._daten[art].get(schluessel) != int(wert):
                self._daten[art].pop(schluessel, None)          # ans Ende: juengster Eintrag
                self._daten[art][schluessel] = int(wert)
                self._neu = True

    def sichern(self):
        with self._sperre:
            if not self._neu or not self.pfad or self._daten is None:
                return
            try:
                for a in self._daten:
                    while len(self._daten[a]) > self.HOECHSTENS:
                        self._daten[a].pop(next(iter(self._daten[a])))
                os.makedirs(os.path.dirname(self.pfad) or ".", exist_ok=True)
                with open(self.pfad + ".neu", "w", encoding="utf-8") as fh:
                    json.dump(self._daten, fh)
                os.replace(self.pfad + ".neu", self.pfad)
                self._neu = False
            except Exception as e:
                # M5: einmal je Prozess melden; _neu bleibt - der naechste Lauf versucht es still wieder.
                self._melden("schreiben", "Zusatz nicht gesichert: %s" % type(e).__name__)


_ZUSATZ = _Dauerspeicher(os.environ.get("KI4KI_BESTAND_ZUSATZ") or "")
_KATALOG_STEMPEL = {}


def _katalog_stempel():
    fn = pruefungskatalog.fragen_aus_text
    st = _KATALOG_STEMPEL.get(fn)
    if st is None:
        import inspect
        import marshal
        teile = []
        try:
            teile.append(inspect.getsource(pruefungskatalog))
        except Exception:
            teile.append(str(getattr(pruefungskatalog, "__file__", "")))
        try:
            teile.append(marshal.dumps(fn.__code__).hex())
        except Exception:
            teile.append(repr(fn))
        st = hashlib.sha1("\n".join(teile).encode("utf-8", "replace")).hexdigest()[:12]
        _KATALOG_STEMPEL[fn] = st
    return st


def _seitenzahl_schnell(pfad):
    """Seitenzahl per pdfinfo (Millisekunden) - NICHT ueber den Volltext,
    sonst zieht die Index-Tabelle eines Bereichs mit 60 Arbeiten beim
    ersten Aufruf minutenlang pdftotext hinter sich her."""
    if not pfad:
        return 0
    try:
        st = os.stat(pfad)
    except OSError:
        return 0
    k = (pfad, st.st_mtime_ns, st.st_size)
    if k in _SEITENZAHLEN:
        return _SEITENZAHLEN[k]
    fp = _Dauerspeicher.schluessel(*k)
    gemerkt = _ZUSATZ.hole("s", fp)
    if gemerkt:
        _SEITENZAHLEN[k] = gemerkt
        return gemerkt
    n = 0
    try:
        import subprocess
        aus = subprocess.run(["pdfinfo", pfad], capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"^Pages:\s+(\d+)", aus, re.M)
        n = int(m.group(1)) if m else 0
    except Exception:
        n = 0
    _SEITENZAHLEN[k] = n
    if n > 0:
        # Ein Fehlschlag (0, etwa Zeitablauf unter Last) wird nie dauerhaft gemerkt.
        _ZUSATZ.setze("s", fp, n)
    return n


# Wo eine Originaldatei liegen darf, wenn sie ausgeliefert werden soll.
# "loeschen" fehlt mit Absicht: Was dort liegt, ist zum Entfernen
#   vorgemerkt. Es auszuliefern waere das Gegenteil dessen, was der Ordner
#   bedeutet.
ABLAGESTUFEN = ("archiv", "aussortiert", "parkplatz")


def _archivdatei(name):
    """Die Originaldatei zu einem Stamm - in jeder Ablagestufe eines Bereichs.

    Fuer Dokumente ohne PDF (Excel, Word, Text, Post). None, wenn es keine
    gibt.
    """
    return _archivdateien([name]).get(name)


def _archivdateien(namen):
    """{Name: Originaldatei oder None} wie _archivdatei, aber fuer alle Namen in
    EINEM Durchlauf durch die Ablagestufen.
    """
    aus, offen = {}, {}
    altweg = None
    for n in namen:
        if n in aus or n in offen:
            continue
        ziel = schluessel.abdruck_finden(n, PDFS_ABDRUCK)
        alt_ziel = None
        if ziel is None:
            if altweg is None:
                altweg = altweg_aktiv()
            alt_ziel = _loesch_grund(_stamm(n)) if altweg else None
        if ziel is None and not alt_ziel:
            aus[n] = None
        else:
            offen[n] = (ziel, alt_ziel)
    try:
        bereiche = sorted(os.listdir(EINGANG_ORDNER)) if offen else []
    except Exception:
        bereiche = []
    # Vorauswahl je Datei; ob es trifft, entscheidet weiterhin _trifft_ziel.
    nach_ziel, nach_alt = {}, {}
    for n, (ziel, alt_ziel) in offen.items():
        if ziel is not None:
            nach_ziel.setdefault(ziel, []).append(n)
        else:
            nach_alt.setdefault(alt_ziel, []).append(n)

    def stufe_durchsuchen(ablage):
        # os.walk, weil jede Stufe die Unterordner des Eingangs spiegelt.
        for ordner, _u, dateien in os.walk(ablage):
            # Die Nicht-PDF zuerst (Original neben gewandelter PDF)
            for d in sorted(dateien, key=lambda x: x.lower().endswith(".pdf")):
                if d.startswith("."):
                    continue
                sl, ab = _schluessel_der_datei(ordner, d)
                if ab is not None:
                    kandidaten = list(nach_ziel.get(ab, ()))
                else:
                    kandidaten = [n for ns in nach_ziel.values() for n in ns]
                if nach_alt:
                    kandidaten += nach_alt.get(_loesch_grund(_stamm(sl or d)), ())
                for n in kandidaten:
                    ziel, alt_ziel = offen[n]
                    if _trifft_ziel(sl or d, ziel, alt_ziel, abdruck=ab):
                        aus[n] = os.path.join(ordner, d)
                        del offen[n]
                        verzeichnis, k = (nach_ziel, ziel) if ziel is not None else (nach_alt, alt_ziel)
                        verzeichnis[k].remove(n)
                        if not verzeichnis[k]:
                            del verzeichnis[k]
                if not offen:
                    return

    for bereich in bereiche:
        for stufe in ABLAGESTUFEN:
            if not offen:
                break
            try:
                stufe_durchsuchen(os.path.join(EINGANG_ORDNER, bereich, stufe))
            except Exception:
                continue
    for n in offen:
        aus[n] = None
    return aus


def _zusammenfassungstext(dok):
    """Eine Zusammenfassung ist kein Beleg; worum es in Diagrammen und
    Abbildungen geht, soll in die Uebersicht einfliessen. Belegtext
    (dok.text, Seiten aus der Aufnahme) bleibt ohne - siehe veredeln.Dokument.
    """
    if not dok:
        return ""
    return getattr(dok, "text_mit_beschreibungen", None) or getattr(dok, "text", "") or ""


def _seiten_ohne_pdf(name):
    try:
        s = bestandsschluessel(name)
        d = BESTAND.hol(s) if s else None
    except Exception:
        d = None
    return pruefungskatalog.seiten_aus_text((getattr(d, "text", "") or "") if d else "")


def _dok_aufloesen(kennung, namen):
    n = absicht._kennung_finden(kennung, namen)
    if not n:
        try:
            n, _ = assistent.dokument_gemeint(str(kennung or ""), namen)
        except Exception:
            n = None
    return n


_DIAGRAMMWORT = re.compile(r"\b(?:diagramm\w*|\w*kurve[n]?|kennlinie\w*|graph\w*|plot\w*|chart\w*|schaubild\w*)\b", re.I)


def _ja(wert):
    """Ein Wahrheitswert aus Werkzeug-Argumenten: nativ true, als Text geschriebene Aufrufe liefern "true"."""
    return wert is True or str(wert or "").strip().lower() in ("true", "ja", "1", "yes")


def _seiten_bereit(dok):
    """Liegen die Seiten von dok ohne pdftotext vor (Arbeits- oder
    Plattenspeicher)? Ohne PDF gibt es nichts Langsames zu lesen."""
    sch = _pdf_schluessel(dok)
    if not sch:
        return True
    try:
        with pdfstelle.lesegrenze(lambda: 0.0):
            pdfstelle.seitentexte(sch)
        return True
    except pdfstelle.Zeitablauf:
        return False
    except Exception:
        return True


# Was ein Werkzeug fuer Fuss, Fundstellen und Quellenleiste beitraegt.
_GELESEN_FELDER = ("dokumente", "fundstellen", "seiten", "gelesen", "zusammengefasst", "listenseiten",
                   "werkzeug_voll", "werkzeug_leer", "werkzeug_texte", "zeitgrenze", "kalt", "bestand_text",
                   "gezeigt", "seiten_gezeigt", "zf_gespeichert")


def _gelesen_stand(zustand):
    import copy
    return {k: copy.deepcopy(zustand[k]) for k in _GELESEN_FELDER if k in zustand}


def _gelesen_zuruecksetzen(zustand, stand):
    """Den Stand vor dem Zwangslesen wiederherstellen - an Ort und Stelle, andere Stellen halten Verweise."""
    for k in _GELESEN_FELDER:
        if k not in stand:
            zustand.pop(k, None)
        elif isinstance(zustand.get(k), (list, dict, set)) and type(zustand[k]) is type(stand[k]):
            zustand[k].clear()
            (zustand[k].extend if isinstance(stand[k], list) else zustand[k].update)(stand[k])
        else:
            zustand[k] = stand[k]


def _im_zug_gelesen(zustand, dok):
    """Hat ein Werkzeug in DIESEM Zug Inhalt von dok gelesen?"""
    return (any(d == dok for d, _ in zustand.get("fundstellen") or [])
            or dok in (zustand.get("zusammengefasst") or [])
            or dok in (zustand.get("gelesen") or {}))


def _seitentexte_pdf(schluessel):
    if not schluessel:
        return []
    try:
        seiten = pdfstelle.seitentexte(schluessel) or []
    except pdfstelle.Zeitablauf:
        # Unter Frist (Spec 1.3) NICHT still auf den OCR-Text ausweichen -
        #   dessen Seitenzaehlung kann abweichen, und "keine Zeit" ist nicht
        #   "kein Text". Der Aufrufer meldet es.
        raise
    except Exception:
        seiten = []
    gesamt = sum(len((t or "").strip()) for t in seiten)
    if seiten and gesamt >= 60 * len(seiten):
        return seiten
    ocr = _seiten_ohne_pdf(schluessel)
    if not ocr:
        return seiten
    if not seiten:
        return ocr
    # Scan (kein oder kaum Textlayer): OCR-Fassung als Ganzes - nur wenn die
    # Seitenzahlen zusammenpassen; sonst pdftotext, so duenn es ist.
    ocr_gesamt = sum(len(t.strip()) for t in ocr)
    if ocr_gesamt > gesamt and abs(len(ocr) - len(seiten)) <= 2:
        return ocr if len(ocr) == len(seiten) else (ocr + [""] * (len(seiten) - len(ocr)))[:len(seiten)]
    return seiten


def _belegquelle(name):
    """(Schluessel, Seitentexte) fuer die Verlinkung einer Antwort.

    Drei Faelle, und die Unterscheidung ist der ganze Punkt:

      PDF liegt vor      -> Schluessel + Seiten: Sprung auf die Seite, die
                            belegte Stelle gelb markiert.
      nur das Original   -> Schluessel + []    : Link auf das DOKUMENT.
                            Kein Sprung - eine Tabelle, eine Textdatei oder
                            eine Mail hat keine Seitenansicht -, aber der
                            Leser kommt an die Datei, aus der die Zahl stammt.
      nichts auffindbar  -> (None, [])         : kein Link.
    """
    sch = _pdf_schluessel(name)
    if not sch:
        return None, []
    pfad = PDFS.get(sch)
    if pfad and os.path.exists(pfad):
        return sch, (_seitentexte_pdf(sch) or [])
    try:
        if _archivdatei(_stamm(sch)):
            return sch, []
    except Exception:
        pass
    return None, []


def _sprungquelle(name):
    """(Schluessel, Seitentexte) - aber NUR, wenn die Seite aufschlagbar ist.

      Mein erster Anlauf am selben Tag fragte "gibt es Seiten?" und war
      deshalb wirkungslos - Seiten gab es ja. Die richtige Frage ist, ob
      eine Datei da ist, die sich aufschlagen laesst.

    Das nimmt Tabellen, Text und Mails den SPRUNG, nicht den Beleg:
      Geprueft wird weiter am Text, und der Dokumentlink fuehrt zur
      Originaldatei. Ein Sprung auf eine Seite, die es als Bild nicht gibt,
      verspricht mehr, als die Anlage halten kann.
    """
    sch = _pdf_schluessel(name)
    if not sch:
        return None, []
    pfad = PDFS.get(sch)
    if not pfad or not os.path.exists(pfad):
        return None, []
    return sch, (_seitentexte_pdf(sch) or [])


def _seitentexte_von(name):
    """(pdf_schluessel oder None, Seitentexte) - PDF ueber pdfstelle (+OCR bei
    Scans), sonst aus dem Bestandstext. EINE Stelle fuer alle Werkzeuge."""
    sch = _pdf_schluessel(name)
    if sch:
        return sch, _seitentexte_pdf(sch)
    return None, _seiten_ohne_pdf(name)


SEITE_ZEICHEN = 3500
LESE_BUDGET = 18000
# Bei einer Bildfrage haengt der Bildmodell-Block (hoechstens BILDMODELL_ZEICHEN + Zeilenkoepfe) mit dran.
LESE_BILD_RESERVE = 5000
# Unter so vielen freien Zeichen beginnt keine weitere Seite mehr - sie wird als "nicht gezeigt" benannt.
LESE_MIN_STUECK = 400
ANTWORT_LESE_ZEICHEN = 28000
NACHLESE_RESERVE = 8000
BESTAND_AUSZUG_ZEICHEN = 2500
# Ein ab, das nicht hinter einem Leerzeichen/Zeilenende steht (das Modell hat es nicht aus unserem Vermerk), zieht
#   auf den Zeilenanfang - aber nur bis so weit zurueck. Muss kleiner als LESE_MIN_STUECK sein: ein harter Schnitt in
#   einem langen Wort liegt immer weiter hinten, sein ab gilt genau (sonst laese die Fortsetzung dasselbe noch einmal).
AB_ZEILE_HOECHSTENS = 300
KURZDOK_SEITEN = 3
KURZDOK_ZEICHEN = KURZDOK_SEITEN * SEITE_ZEICHEN
# Nur Auskunft, keine Regie. Darf nie "kein Beleg fuer Fachaussagen" enthalten (NORM_ANFANG in gespraech.py).
KURZDOK_HINWEIS = ("\n\n(Die Suchbegriffe stehen woertlich auf keiner Seite. Das Dokument ist kurz und steht oben "
                   "vollstaendig; ob es die Frage beantwortet, zeigt nur sein Inhalt.)")


def kurzdok_seiten(seiten):
    """Seitennummern eines kurzen Dokuments (ohne Leerseiten) - leer, wenn es zu lang ist."""
    if not 0 < len(seiten) <= KURZDOK_SEITEN or sum(len(s or "") for s in seiten) > KURZDOK_ZEICHEN:
        return []
    return [i for i, s in enumerate(seiten, 1) if (s or "").strip()]


def _ab_zeilenanfang(text, ab):
    try:
        ab = int(ab or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not 0 < ab < len(text or ""):
        return 0
    if text[ab - 1] in " \t\n":
        return ab
    anfang = text.rfind("\n", 0, ab) + 1
    return anfang if ab - anfang <= AB_ZEILE_HOECHSTENS else ab


def _schnittstelle(text, grenze):
    grenze = max(int(grenze), 1)
    pos = tabellenzeilen.weicher_schnitt(text, grenze)
    if text[pos - 1] != "\n":
        return pos              # mitten in einer langen Zeile, nach einem Leerzeichen (oder hart): ab gilt genau
    for _ in range(2):
        vor = text.rfind("\n", 0, pos - 1)
        zeile = text[vor + 1:pos - 1]
        if vor + 1 > grenze // 2 and zeile.strip() and len(zeile) <= 80 and not re.search(r"\d", zeile):
            pos = vor + 1
        else:
            break
    return pos


def seiten_im_budget(stuecke, budget):
    geliefert, ausgelassen, rest = [], [], budget
    for seite, kopf, text, start in stuecke:
        if budget is None:
            geliefert.append((seite, kopf, text, None))
            continue
        if ausgelassen or (geliefert and geliefert[-1][3] is not None):
            ausgelassen.append(seite)
            continue
        platz = rest - len(kopf)
        if len(text) <= platz:
            geliefert.append((seite, kopf, text, None))
            rest = platz - len(text)
            continue
        if geliefert and platz < LESE_MIN_STUECK:
            ausgelassen.append(seite)
            continue
        schnitt = _schnittstelle(text, max(platz, LESE_MIN_STUECK))
        geliefert.append((seite, kopf, text[:schnitt], start + schnitt))
        rest = 0
    return geliefert, ausgelassen


def _gelesene_zahlen(werkzeug_texte, dokumente, kalt=()):
    aus = set()
    for t in werkzeug_texte or []:
        aus |= _zahlen_und_daten(_ohne_anlagennotizen(t))
    for d in dokumente or []:
        if d in kalt:
            continue
        try:
            for s in _seitentexte_von(d)[1] or []:
                aus |= _zahlen_und_daten(s)
        except Exception:
            traceback.print_exc(file=sys.stderr)
    return aus


def _ohne_anlagennotizen(text):
    t = str(text or "")
    kopf = "[" + gespraechsmodus.ANLAGENVERMERK
    if kopf not in t:
        return t
    return "\n".join(z for z in t.split("\n") if not z.lstrip().startswith(kopf))


STELLE = """<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{titel}, Seite {seite}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ margin:0; background:#2b2b28; color:#e8e8e4;
         font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; }}
  header {{ background:#3a3a3a; color:#fff; padding:.9rem 1.2rem;
        display:flex; gap:1.2rem; align-items:baseline; flex-wrap:wrap; }}
  header b {{ font-size:1rem; }}
  header .kopf {{ display:flex; flex-direction:column; }}
  header .kopf small {{ opacity:.7; font-size:.78rem; }}
  header span {{ opacity:.85; font-size:.85rem; }}
  header a {{ color:#fff; text-decoration:none; border-bottom:1px solid rgba(255,255,255,.5); }}
  nav {{ padding:.7rem 1.2rem; display:flex; gap:1.4rem; align-items:center;
        background:#3a3a36; font-size:.9rem; }}
  nav a {{ color:#9ec7ee; text-decoration:none; }}
  nav a:hover {{ text-decoration:underline; }}
  nav .aus {{ color:#7a7a74; }}
  main {{ padding:1.2rem; text-align:center; }}
  img {{ max-width:100%; height:auto; background:#fff;
        box-shadow:0 2px 18px rgba(0,0,0,.5); }}
  /* Der Hinweis stand frueher als blasses <span> im Kopf zwischen
     Seitenzahl und PDF-Verweis - und wurde uebersehen. Steht die belegte
     Stelle nicht auf der Seite, ist das die wichtigste Information der
     ganzen Ansicht: ohne sie haelt der Leser den Beleg fuer erfunden.
     Bernstein, nicht Rot - die Stelle fehlt nicht, sie steht woanders. */
  .lage {{ margin:0; padding:.6rem 1.2rem; font-size:.9rem;
        background:#33372f; color:#cfe8b8; }}
  .lage.weg {{ background:#7a4a00; color:#ffeccd; font-size:.98rem;
        font-weight:600; }}
  .lage a {{ color:#fff; }}
</style>
<header>
  <div class="kopf"><b>{titel}</b><small>{dok}.pdf</small></div>
  <span>Seite {seite} von {gesamt}</span>
  <a href="{pdf}" target="_blank" rel="noopener">Original-PDF öffnen</a>
</header>
{hinweis}
<nav>{zurueck}<span class="aus">·</span>{vor}</nav>
<main><img src="{bild}" alt="Seite {seite} von {titel}"></main>
"""


# Kleines Skript, das in die ausgelieferte Oberflaeche gehaengt wird.
# AnythingLLM stellt die Quellenspalte selbst dar und macht aus dem Titel
# keinen Verweis. Statt AnythingLLM zu veraendern (Fork), wird die Seite
# beim Durchreichen um dieses Skript ergaenzt: Es erkennt Eintraege der
# Form "NAME.pdf . Seite 13" und macht sie anklickbar.
EINHAENGER = """
<style>
.markdown table {
  display: block !important;
  max-width: 100% !important;
  overflow: auto !important;
}
</style>
<script>
(function () {
// Die alte Zeichenklasse kannte KEIN Leerzeichen.
  //   Nachgezaehlt: 61 von 1263 Arbeiten bekamen deshalb keinen Klick
  //   auf die Originalseite - 55 davon nur wegen eines Leerzeichens im
  //   Namen ("DS-0000 IV"), eine wegen eines GESCHUETZTEN
  //   Leerzeichens, das man gar nicht sieht.
  //   Jetzt: alles ausser dem Trennpunkt. Die Anker am Anfang und Ende
  //   halten das Muster trotzdem eng.
  var MUSTER = /^\\s*([^\u00b7\\n]+?)\\.pdf\\s*\u00b7\\s*Seite\\s*(\\d+)\\s*$/;

  function anklickbar(knoten) {
    if (knoten.dataset && knoten.dataset.stelleFertig) return;
    var m = MUSTER.exec(knoten.textContent || "");
    if (!m) return;
    knoten.dataset.stelleFertig = "1";
    var a = document.createElement("a");
    a.href = "/stelle?dok=" + encodeURIComponent(m[1]) + "&seite=" + m[2];
    a.target = "_blank";
    a.rel = "noopener";
    a.title = "Seite " + m[2] + " im Original-PDF ansehen";
    a.style.cssText = "color:inherit;text-decoration:underline;text-underline-offset:3px;cursor:pointer";
    a.textContent = knoten.textContent;
    knoten.textContent = "";
    knoten.appendChild(a);
  }

  function durchgehen() {
    var alle = document.querySelectorAll("div,span,p,h1,h2,h3,h4,li");
    for (var i = 0; i < alle.length; i++) {
      var k = alle[i];
      if (k.children.length === 0) anklickbar(k);
    }
  }

  // ki4ki-neuertab: Verweise auf PDFs im neuen Tab oeffnen.
  //
  // Die Bestandsliste liefert Verweise als Markdown ([DS-00008](/pdf/…)).
  //   Markdown kennt kein Ziel-Attribut, der Klick wuerde also im selben
  //   Tab oeffnen - und der Gespraechsverlauf waere weg. Die Belegspruenge
  //   weiter oben setzen es selbst; hier wird es fuer alles Uebrige
  //   nachgeholt.
  function neueTabs() {
    var alle = document.querySelectorAll(
      'a[href^="/pdf/"], a[href^="/stelle"], a[href*="/pdf/"]');
    for (var i = 0; i < alle.length; i++) {
      if (alle[i].target === "_blank") continue;
      alle[i].target = "_blank";
      alle[i].rel = "noopener";
    }
  }

  var wartend = null;
  new MutationObserver(function () {
    clearTimeout(wartend);
    wartend = setTimeout(function () { durchgehen(); neueTabs(); }, 250);
  }).observe(document.documentElement, {childList: true, subtree: true});
  setTimeout(function () { durchgehen(); neueTabs(); }, 1200);
})();
</script>

<script>
(function () {
  // ki4ki-kopieren-4: Kopieren ohne HTTPS - an DER Stelle, die der
  // Chat-Knopf wirklich benutzt.
  //
  // Die Oberflaeche kopiert per clipboard.write mit ClipboardItem:
  //     await navigator.clipboard.write([new ClipboardItem({...})])
  // Also clipboard.WRITE mit ClipboardItem, nicht writeText. Drei
  // Anlaeufe an writeText haben diese Stelle nie beruehrt.
  //
  // Der Fehler landet dort in einem catch, das ihn nur in die Konsole
  // schreibt - deshalb setzte die Oberflaeche den Haken, obwohl die
  // Zwischenablage leer blieb.
  //
  // Ohne HTTPS ist navigator.clipboard zwar VORHANDEN, lehnt aber ab.
  //   Und die Ablehnung kommt asynchron: danach ist die Benutzergeste
  //   vorbei und execCommand darf nicht mehr. Deshalb wird hier gar nicht
  //   erst probiert, sondern sofort synchron kopiert.
  if (window.isSecureContext === true) return;   // mit HTTPS ist alles gut

  // --- Text mitschreiben, bevor er im Blob verschwindet -----------------
  // Einen Blob zu LESEN ist asynchron. Also merken wir uns die
  // Zeichenkette schon beim Bauen.
  var EchtBlob = window.Blob;
  var blobText = new WeakMap();
  if (EchtBlob) {
    var MeinBlob = function (teile, o) {
      var b = new EchtBlob(teile || [], o);
      try {
        if (teile && teile.length === 1 && typeof teile[0] === "string") {
          blobText.set(b, teile[0]);
        }
      } catch (e) {}
      return b;                       // echter Blob, nur beobachtet
    };
    MeinBlob.prototype = EchtBlob.prototype;
    try { window.Blob = MeinBlob; } catch (e) {}
  }

  // Ohne HTTPS gibt es ClipboardItem in Firefox nicht. Der Umschlag
  //   darf daher NICHT nur gebaut werden, wenn die Klasse schon existiert -
  //   sonst stuerzt bereits "new ClipboardItem({...})" mit
  //       ReferenceError: ClipboardItem is not defined
  //   ab, das catch schluckt es und setzt trotzdem den Haken. Regel:
  //   absichern, was FEHLT, nicht nur, was DA ist.
  var EchtItem = window.ClipboardItem;
  var itemDaten = new WeakMap();
  var MeinItem;
  if (EchtItem) {
    MeinItem = function (daten, o) {
      var it = new EchtItem(daten, o);
      try { itemDaten.set(it, daten); } catch (e) {}
      return it;
    };
    MeinItem.prototype = EchtItem.prototype;
  } else {
    // Fehlt die Klasse, stellen wir sie selbst - ein schlichter Behaelter,
    // der sich nur merkt, was hineingelegt wurde. Mehr braucht unser
    // write() nicht.
    MeinItem = function EigenerItem(daten, o) {
      this.types = [];
      try { this.types = Object.keys(daten || {}); } catch (e) {}
      this.presentationStyle = (o && o.presentationStyle) || "unspecified";
      try { itemDaten.set(this, daten); } catch (e) {}
    };
    MeinItem.prototype.getType = function (art) {
      var d = itemDaten.get(this) || {};
      return d[art] ? Promise.resolve(d[art])
                    : Promise.reject(new Error("kein " + art));
    };
  }
  try { window.ClipboardItem = MeinItem; } catch (e) {}

  // --- Synchron kopieren, mit Formatierung ------------------------------
  function kopiereSofort(text, html) {
    if (!text && !html) return false;
    var griff = function (e) {
      try {
        if (text) e.clipboardData.setData("text/plain", text);
        if (html) e.clipboardData.setData("text/html", html);
        e.preventDefault();
      } catch (x) {}
    };
    document.addEventListener("copy", griff, true);
    var geklappt = false;
    try {
      // Eine Auswahl muss bestehen, sonst tut execCommand nichts.
      var feld = document.createElement("textarea");
      feld.value = text || " ";
      feld.setAttribute("readonly", "");
      feld.style.cssText = "position:fixed;top:0;left:-9999px;opacity:0";
      document.body.appendChild(feld);
      var vorher = document.activeElement;
      feld.focus();
      feld.select();
      geklappt = document.execCommand && document.execCommand("copy");
      document.body.removeChild(feld);
      if (vorher && vorher.focus) { try { vorher.focus(); } catch (x) {} }
    } catch (x) {}
    document.removeEventListener("copy", griff, true);
    return !!geklappt;
  }

  function sagen(text) {
    var k = document.createElement("div");
    k.textContent = text;
    k.style.cssText =
      "position:fixed;bottom:26px;left:50%;transform:translateX(-50%);" +
      "z-index:2147483647;background:#11151c;color:#e8edf5;padding:11px 18px;" +
      "border:1px solid #b45309;border-radius:8px;" +
      "font:14px system-ui,-apple-system,Segoe UI,sans-serif";
    document.body.appendChild(k);
    setTimeout(function () { k.remove(); }, 6000);
  }

  var ersatz = {
    writeText: function (t) {
      return kopiereSofort(String(t == null ? "" : t), "")
             ? Promise.resolve()
             : (sagen("Kopieren hat nicht geklappt. Bitte den Text markieren und mit Strg+C kopieren."),
                Promise.reject(new Error("execCommand")));
    },
    write: function (stuecke) {
      var text = "", html = "";
      try {
        (stuecke || []).forEach(function (it) {
          var d = itemDaten.get(it);
          if (!d) return;
          if (d["text/plain"]) text = blobText.get(d["text/plain"]) || text;
          if (d["text/html"]) html = blobText.get(d["text/html"]) || html;
        });
      } catch (e) {}
      return kopiereSofort(text, html)
             ? Promise.resolve()
             : (sagen("Kopieren hat nicht geklappt. Bitte den Text markieren und mit Strg+C kopieren."),
                Promise.reject(new Error("execCommand")));
    },
    readText: function () { return Promise.reject(new Error("nicht verfuegbar")); },
    read: function () { return Promise.reject(new Error("nicht verfuegbar")); }
  };

  try {
    Object.defineProperty(navigator, "clipboard", {
      value: ersatz, configurable: true
    });
  } catch (e) {
    try { navigator.clipboard = ersatz; } catch (e2) {}
  }
})();
</script>

<script>
(function () {
  // Bleibender Hinweis nach dem Hochladen.
  // Das Upload-Feld der Anwendung verschwindet von selbst und ist schmal -
  // der Text war oft nicht zu Ende lesbar. Diese Karte
  // bleibt stehen, bis man sie wegklickt.
  var ID = "ki4ki-hinweis";

  function zeigen(art, text) {
    var alt = document.getElementById(ID);
    if (alt) alt.remove();
    var farbe = art === "dublette" ? "#b45309" : "#15803d";
    var titel = art === "dublette" ? "Schon vorhanden, nicht hochgeladen"
                                   : "Hochgeladen, wird aufbereitet";
    var k = document.createElement("div");
    k.id = ID;
    k.setAttribute("role", "status");
    k.style.cssText =
      "position:fixed;top:24px;left:50%;transform:translateX(-50%);" +
      "z-index:2147483647;max-width:620px;width:calc(100% - 48px);" +
      "background:#11151c;color:#e8edf5;border:1px solid " + farbe + ";" +
      "border-left:5px solid " + farbe + ";border-radius:10px;" +
      "padding:18px 20px;box-shadow:0 12px 40px rgba(0,0,0,.55);" +
      "font:15px/1.55 system-ui,-apple-system,Segoe UI,sans-serif";
    var h = document.createElement("div");
    h.textContent = titel;
    h.style.cssText = "font-weight:600;font-size:16px;margin-bottom:8px;color:" + farbe.replace("#15803d", "#4ade80").replace("#b45309", "#fbbf24");
    var p = document.createElement("div");
    p.textContent = text;
    var b = document.createElement("button");
    b.textContent = "Verstanden";
    b.style.cssText =
      "margin-top:14px;padding:8px 18px;border-radius:7px;cursor:pointer;" +
      "border:1px solid #3a4454;background:#1b212b;color:#e8edf5;font:inherit";
    b.onclick = function () { k.remove(); };
    k.appendChild(h); k.appendChild(p); k.appendChild(b);
    document.body.appendChild(k);
    // KEIN Zeitschalter. Der Hinweis geht weg, wenn der Mensch das sagt -
    //   nicht wenn eine Uhr abgelaufen ist. Ein Zeitschalter war zuvor das Problem.
  }

  function istUpload(u) {
    return typeof u === "string" && /\\/api\\/workspace\\/[^/]+\\/upload/.test(u);
  }

  // KI4KI-KEIN-ROTER-KASTEN. Frueher gab der Upload 425/409 zurueck; damit
  // rendert AnythingLLMs Upload-Feld einen roten "Fehler"-Chip - alarmierend,
  // obwohl nichts schiefging, und sein Text WECHSELT (erst die Meldung, dann
  // nur der Dateiname), weshalb Ausblenden per Text-Suche nicht zuverlaessig
  // greift. Loesung: Der Upload liefert jetzt bewusst 200/Erfolg, sodass
  // AnythingLLM erst gar keinen Fehler-Chip zeigt. Der eigentliche Hinweis
  // ("angenommen, wird aufbereitet ...") steckt im Feld ki4ki_hinweis und
  // wird als EINE, lesbare gruene Karte gezeigt.
  function auswerten(roh) {
    var d = {};
    try { d = JSON.parse(roh) || {}; } catch (e) {}
    var hinweis = d.ki4ki_hinweis;
    if (!hinweis) return;
    zeigen(d.ki4ki_dublette ? "dublette" : "angenommen",
           String(hinweis).replace(/^✓\\s*/, ""));
  }

  var echtesFetch = window.fetch;
  if (echtesFetch) {
    window.fetch = function (eingabe, einst) {
      var weg = typeof eingabe === "string" ? eingabe
                : (eingabe && eingabe.url) || "";
      var antwort = echtesFetch.apply(this, arguments);
      if (istUpload(weg)) {
        antwort.then(function (a) {
          a.clone().text().then(function (t) { auswerten(t); });
        }).catch(function () {});
      }
      return antwort;
    };
  }

  var echtesOeffnen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (verb, weg) {
    this.__ki4kiUpload = istUpload(weg);
    if (this.__ki4kiUpload) {
      this.addEventListener("load", function () {
        auswerten(this.responseText);
      });
    }
    return echtesOeffnen.apply(this, arguments);
  };
})();
</script>

<script>
(function () {
  var ID = "ki4ki-rolle-felder";
  var werte = {fach: "", nutzer: "", besonderes: "", modus: "query"};
  var anmeldung = "";   // Authorization des Anlege-Aufrufs - ohne sie kennt der Proxy das Konto nicht (403)

  function kopfzeile(einst, name) {
    try {
      var h = einst && einst.headers;
      if (!h) return "";
      if (typeof h.get === "function") return h.get(name) || "";
      for (var k in h) if (k.toLowerCase() === name.toLowerCase()) return h[k];
    } catch (e) {}
    return "";
  }
  function gespeicherteAnmeldung() {
    try {
      var t = window.localStorage.getItem("anythingllm_authToken") || window.localStorage.getItem("anythingllm_authtoken");
      return t ? ("Bearer " + t.replace(/^"|"$/g, "")) : "";
    } catch (e) { return ""; }
  }

  function feld(name, beschriftung, hinweis) {
    var w = document.createElement("div");
    w.style.cssText = "margin-top:10px";
    var l = document.createElement("label");
    l.textContent = beschriftung;
    l.style.cssText = "display:block;font-size:13px;font-weight:600;margin-bottom:4px";
    var i = document.createElement("input");
    i.type = "text"; i.placeholder = hinweis; i.autocomplete = "off";
    i.setAttribute("data-ki4ki", name);
    i.style.cssText = "width:100%;box-sizing:border-box;padding:8px 10px;border-radius:8px;" +
      "border:1px solid #3a4454;background:#11151c;color:#e8edf5;font:14px system-ui,sans-serif";
    i.addEventListener("input", function () { werte[name] = i.value; });
    i.addEventListener("keydown", function (e) { if (e.key === "Enter") e.preventDefault(); });
    w.appendChild(l); w.appendChild(i);
    return w;
  }

  function modusWahl() {
    var w = document.createElement("div");
    w.style.cssText = "margin-top:12px;font-size:13px";
    var t = document.createElement("div");
    t.textContent = "Modus";
    t.style.cssText = "font-weight:600;margin-bottom:4px";
    w.appendChild(t);
    var optionen = [
      ["query", "Nur Dokumente", "antwortet nur aus den Dokumenten, mit Belegen (empfohlen)"],
      ["chat", "Dokumente und Allgemeinwissen", "ergänzt Wissen des Sprachmodells; diese Teile sind nicht belegt"],
      ["automatic", "Automatisch", "das Sprachmodell entscheidet je Frage selbst, ob es in den Dokumenten sucht; Belege nicht verlässlich, nicht empfohlen"]
    ];
    optionen.forEach(function (o) {
      var z = document.createElement("label");
      z.style.cssText = "display:flex;gap:8px;align-items:flex-start;margin:3px 0;cursor:pointer;font-weight:400";
      var r = document.createElement("input");
      r.type = "radio"; r.name = "ki4ki-modus"; r.value = o[0]; r.checked = (o[0] === "query");
      r.addEventListener("change", function () { if (r.checked) werte.modus = o[0]; });
      var s = document.createElement("span");
      s.innerHTML = "<b>" + o[1] + "</b> — " + o[2];
      z.appendChild(r); z.appendChild(s); w.appendChild(z);
    });
    return w;
  }

  function einbauen() {
    if (document.getElementById(ID)) return;
    var eingaben = document.querySelectorAll('input[name="name"]');
    for (var i = 0; i < eingaben.length; i++) {
      var inp = eingaben[i];
      var form = inp.closest("form");
      if (!form) continue;
      var kasten = form.closest('[role="dialog"], [class*="modal"], [class*="Modal"], [id*="modal"]');
      if (!kasten) {
        var el = form, schwebt = false;
        for (var t = 0; el && t < 8; t++, el = el.parentElement) {
          var pos = window.getComputedStyle(el).position;
          if (pos === "fixed" || pos === "absolute") { schwebt = true; break; }
        }
        if (!schwebt) continue;
        kasten = form.parentElement;
      }
      var text = (kasten && kasten.textContent) || "";
      if (!/workspace|arbeitsbereich/i.test(text)) continue;
      if (/thread|faden|umbenennen|rename/i.test(text) && !/new|neu/i.test(text)) continue;
      var block = document.createElement("div");
      block.id = ID;
      werte = {fach: "", nutzer: "", besonderes: "", modus: "query"};
      block.style.cssText = "margin-top:8px;padding:12px;border:1px dashed #3a4454;border-radius:10px;color:#e8edf5";
      var kopf = document.createElement("div");
      kopf.innerHTML = "<b>Rolle dieses Bereichs</b> <span style='opacity:.7'>(freiwillig) — daraus entsteht die Anweisung an das Sprachmodell. Später änderbar in den Einstellungen des Bereichs.</span>";
      kopf.style.cssText = "font-size:13px";
      block.appendChild(kopf);
      block.appendChild(feld("fach", "Fachgebiet", "z. B. Kunststoffschweißen und -kleben nach DVS"));
      block.appendChild(feld("nutzer", "Wer fragt hier?", "z. B. Prüflinge und Ausbilder / Wissenschaftler / Instandhalter"));
      block.appendChild(feld("besonderes", "Worauf achten?", "z. B. Normstellen nennen, Sicherheitshinweise immer dazu, Störfälle als Tabelle"));
      block.appendChild(modusWahl());
      var anker = inp.closest("label") || inp.parentElement;
      anker.parentElement.insertBefore(block, anker.nextSibling);
      return;
    }
  }

  function melden(text, gut) {
    var k = document.createElement("div");
    k.style.cssText = "position:fixed;top:24px;left:50%;transform:translateX(-50%);z-index:2147483647;" +
      "max-width:560px;background:#11151c;color:#e8edf5;border-left:5px solid " + (gut ? "#15803d" : "#b45309") +
      ";border-radius:10px;padding:14px 18px;font:14px/1.5 system-ui,sans-serif;box-shadow:0 12px 40px rgba(0,0,0,.55)";
    k.textContent = text;
    document.body.appendChild(k);
    setTimeout(function () { k.remove(); }, 9000);
  }

  function rolleSchicken(slug) {
    var w = {slug: slug, fach: werte.fach, nutzer: werte.nutzer, besonderes: werte.besonderes, modus: werte.modus};
    werte = {fach: "", nutzer: "", besonderes: "", modus: "query"};
    if (!w.fach && !w.nutzer && !w.besonderes && w.modus === "query") return;
    var kopf = {"Content-Type": "application/json"};
    var auth = anmeldung || gespeicherteAnmeldung();
    if (auth) kopf["Authorization"] = auth;
    fetch("/rolle", {method: "POST", headers: kopf, credentials: "include", body: JSON.stringify(w)})
      .then(function (a) { return a.json(); })
      .then(function (d) {
        if (d && d.ok) melden("Rolle für „" + slug + "“ gespeichert" + (d.geglaettet ? " (vom Modell formuliert)" : ""), true);
        else melden("Rolle nicht gespeichert: " + ((d && d.fehler) || "unbekannter Fehler") +
                    ". Du kannst sie in den Einstellungen des Bereichs nachtragen.", false);
      })
      .catch(function () { melden("Rolle nicht gespeichert: keine Verbindung zum Server. Du kannst sie in den Einstellungen des Bereichs nachtragen.", false); });
  }

  var echtesFetch = window.fetch;
  if (echtesFetch) {
    window.fetch = function (eingabe, einst) {
      var weg = typeof eingabe === "string" ? eingabe : (eingabe && eingabe.url) || "";
      var antwort = echtesFetch.apply(this, arguments);
      if (/\\/api\\/(v1\\/)?workspace\\/new\\/?(\\?|$)/.test(weg)) {
        anmeldung = kopfzeile(einst, "Authorization") || anmeldung;
        antwort.then(function (a) {
          a.clone().json().then(function (d) {
            var ws = d && d.workspace;
            if (Array.isArray(ws)) ws = ws[0];
            if (ws && ws.slug) rolleSchicken(ws.slug);
          }).catch(function () {});
        }).catch(function () {});
      }
      return antwort;
    };
  }

  // --- Einstellungen eines bestehenden Bereichs: dieselben Felder, vorausgefuellt,
  var ID2 = "ki4ki-rolle-einstellungen";
  function slugAusPfad() {
    var m = /\\/workspace\\/([^\\/]+)\\/settings/.exec(location.pathname);
    return m ? decodeURIComponent(m[1]) : "";
  }
  function einstellungenEinbauen() {
    if (document.getElementById(ID2)) return;
    var slug = slugAusPfad();
    if (!slug) return;
    var ta = document.querySelector('textarea[name="openAiPrompt"]');
    if (!ta) return;
    var block = document.createElement("div");
    block.id = ID2;
    block.style.cssText = "margin:8px 0 14px;padding:12px;border:1px dashed #3a4454;border-radius:10px;color:#e8edf5";
    var kopf = document.createElement("div");
    kopf.innerHTML = "<b>Rolle dieses Bereichs</b> <span style='opacity:.7'>— aus den drei Angaben formuliert das Sprachmodell den gleichnamigen Abschnitt im Prompt unten.</span>";
    kopf.style.cssText = "font-size:13px";
    block.appendChild(kopf);
    block.appendChild(feld("fach", "Fachgebiet", "z. B. Kunststoffanalyse und -prüfung"));
    block.appendChild(feld("nutzer", "Wer fragt hier?", "z. B. Azubis, Projektingenieure, Techniker"));
    block.appendChild(feld("besonderes", "Worauf achten?", "z. B. Normstellen, Sicherheitsdatenblätter, Reparaturen"));
    var knopf = document.createElement("button");
    knopf.type = "button";
    knopf.textContent = "Rolle speichern und neu formulieren";
    knopf.style.cssText = "margin-top:12px;padding:8px 16px;border-radius:7px;cursor:pointer;border:1px solid #3a4454;background:#1b212b;color:#e8edf5;font:inherit";
    knopf.onclick = function () {
      knopf.disabled = true; knopf.textContent = "Wird formuliert … (dauert einige Sekunden)";
      var w = {slug: slug, fach: werte.fach, nutzer: werte.nutzer, besonderes: werte.besonderes};
      var kopfz = {"Content-Type": "application/json"};
      var auth = anmeldung || gespeicherteAnmeldung();
      if (auth) kopfz["Authorization"] = auth;
      fetch("/rolle", {method: "POST", headers: kopfz, credentials: "include", body: JSON.stringify(w)})
        .then(function (a) { return a.json(); })
        .then(function (d) {
          if (d && d.ok) { melden("Rolle gespeichert, Seite wird neu geladen", true); setTimeout(function () { location.reload(); }, 1200); }
          else { melden("Rolle nicht gespeichert: " + ((d && d.fehler) || "unbekannter Fehler"), false); knopf.disabled = false; knopf.textContent = "Rolle speichern und neu formulieren"; }
        })
        .catch(function () { melden("Rolle nicht gespeichert: keine Verbindung zum Server. Bitte noch einmal versuchen.", false); knopf.disabled = false; knopf.textContent = "Rolle speichern und neu formulieren"; });
    };
    block.appendChild(knopf);
    ta.parentElement.insertBefore(block, ta);
    // vorausfuellen
    var kopfz = {};
    var auth = anmeldung || gespeicherteAnmeldung();
    if (auth) kopfz["Authorization"] = auth;
    fetch("/rolle?slug=" + encodeURIComponent(slug), {headers: kopfz, credentials: "include"})
      .then(function (a) { return a.json(); })
      .then(function (d) {
        if (!d || !d.ok) return;
        ["fach", "nutzer", "besonderes"].forEach(function (k) {
          var i = block.querySelector('input[data-ki4ki="' + k + '"]');
          if (i && d[k]) { i.value = d[k]; werte[k] = d[k]; }
        });
        if (d.darf === false) { knopf.disabled = true; knopf.textContent = "Nur Admins dürfen die Rolle ändern"; }
      }).catch(function () {});
  }

  var wartend = null;
  new MutationObserver(function () {
    clearTimeout(wartend);
    wartend = setTimeout(function () { einbauen(); einstellungenEinbauen(); }, 200);
  }).observe(document.documentElement, {childList: true, subtree: true});
})();
</script>

<script>
(function () {
  // ki4ki-daumen: AnythingLLM zeigt nur "Gute Antwort" (Daumen hoch). Der
  // Leitfaden (K2) verlangt auch das Gegenteil - mit Grund. Neben jeden
  // Daumen hoch kommt ein Daumen runter; ein Klick fragt kurz "Was war falsch?"
  // und meldet es an den Proxy (/api/workspace/<slug>/chat-feedback/<id>),
  // der es ins Pruefprotokoll und auf /rueckmeldungen bringt.
  var SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" fill="currentColor" viewBox="0 0 256 256" class="mb-1" style="transform:scaleY(-1)"><path d="M234,80.12A24,24,0,0,0,216,72H160V56a40,40,0,0,0-40-40,8,8,0,0,0-7.16,4.42L75.06,96H32a16,16,0,0,0-16,16v88a16,16,0,0,0,16,16H204a24,24,0,0,0,23.82-21l12-96A24,24,0,0,0,234,80.12ZM32,112H72v88H32ZM223.94,97l-12,96a8,8,0,0,1-7.94,7H88V105.89l36.71-73.43A24,24,0,0,1,144,56V80a8,8,0,0,0,8,8h64a8,8,0,0,1,7.94,9Z"></path></svg>';
  function slug() {
    var m = /\\/workspace\\/([^\\/]+)/.exec(location.pathname);
    return m ? decodeURIComponent(m[1]) : "";
  }
  function anmeldung() {
    try {
      var t = window.localStorage.getItem("anythingllm_authToken");
      return t ? ("Bearer " + t.replace(/^"|"$/g, "")) : "";
    } catch (e) { return ""; }
  }
  function chatIdVon(knopf) {
    var el = knopf;
    for (var i = 0; el && i < 8; i++, el = el.parentElement) {
      var t = el.querySelector && el.querySelector("[data-auto-play-chat-id]");
      if (t) return t.getAttribute("data-auto-play-chat-id");
    }
    return null;
  }
  function melden(text, gut) {
    var k = document.createElement("div");
    k.style.cssText = "position:fixed;top:24px;left:50%;transform:translateX(-50%);z-index:2147483647;max-width:520px;" +
      "background:#11151c;color:#e8edf5;border-left:5px solid " + (gut ? "#15803d" : "#b45309") +
      ";border-radius:10px;padding:12px 16px;font:14px/1.5 system-ui,sans-serif;box-shadow:0 12px 40px rgba(0,0,0,.55)";
    k.textContent = text; document.body.appendChild(k); setTimeout(function () { k.remove(); }, 6000);
  }
  function senden(id, kommentar, knopf) {
    var kopf = {"Content-Type": "application/json"};
    var a = anmeldung(); if (a) kopf["Authorization"] = a;
    fetch("/api/workspace/" + encodeURIComponent(slug()) + "/chat-feedback/" + id,
          {method: "POST", headers: kopf, credentials: "include", body: JSON.stringify({feedback: false, kommentar: kommentar || ""})})
      .then(function (r) { if (!r.ok) throw new Error(r.status); knopf.style.color = "#f87171"; melden("Danke, gespeichert. Der Betreiber sieht es in der Rückmeldungsliste.", true); })
      .catch(function () { melden("Rückmeldung nicht gespeichert: keine Verbindung zum Server. Bitte noch einmal versuchen.", false); });
  }
  function einbauen() {
    var alle = document.querySelectorAll('button[data-tooltip-id="feedback-button"]');
    for (var i = 0; i < alle.length; i++) {
      var hoch = alle[i];
      var halter = hoch.parentElement;
      if (!halter || halter.parentElement.querySelector(".ki4ki-daumen-runter")) continue;
      var w = document.createElement("div");
      w.className = "mt-3 relative ki4ki-daumen-runter";
      var b = document.createElement("button");
      b.type = "button"; b.title = "Nicht hilfreich – kurz sagen, was falsch war";
      b.setAttribute("aria-label", "Nicht hilfreich");
      b.className = hoch.className; b.innerHTML = SVG;
      b.addEventListener("click", function () {
        var id = chatIdVon(b);
        if (!id) { melden("Rückmeldung nicht gespeichert: Die Antwort lässt sich nicht zuordnen. Lade die Seite neu und versuch es noch einmal.", false); return; }
        var k = window.prompt("Was war falsch? (optional — z. B. „falsche Quelle“, „Zahl stimmt nicht“, „Bild fehlt“)", "");
        if (k === null) return;
        senden(id, k, b);
      });
      w.appendChild(b);
      halter.parentElement.insertBefore(w, halter.nextSibling);
    }
  }
  var wartend = null;
  new MutationObserver(function () { clearTimeout(wartend); wartend = setTimeout(einbauen, 250); })
    .observe(document.documentElement, {childList: true, subtree: true});
  setTimeout(einbauen, 1500);
})();
</script>
"""


EINHAENGER = EINHAENGER + r"""
<script>
/* ki4ki-sendewache */
(function (w) {
  try {
    var d = w.document, echtFetch = w.fetch;
    if (!d || typeof echtFetch !== "function") return;
    var DAUER = Number("__KI4KI_SPERRE_MS__") || 660000;
    var TAKT = 12000;
    var HINWEIS = "Die Antwort auf deine vorige Frage läuft noch. Schick diese, sobald sie da ist.";
    var EINGABE = "primary-prompt-input";
    var ENTWURF = "anythingllm_user_prompt_input_map";
    var laufend = {}, nachgefragt = {}, zaehler = 0, hinweis = null, hinweisWeg = 0;

    function jetzt() { return Date.now(); }

    // ".../api/workspace/<bereich>[/thread/<faden>]/<endung>" -> "bereich|faden"
    function apiSchluessel(url, endung) {
      var m = /\/api\/workspace\/([^\/?#]+)(?:\/thread\/([^\/?#]+))?\/([^\/?#]+)\/?(?:[?#]|$)/.exec(url);
      return m && m[3] === endung ? m[1] + "|" + (m[2] || "") : null;
    }

    function seitenSchluessel() {
      var m = /^\/workspace\/([^\/?#]+)(?:\/t\/([^\/?#]+))?\/?$/.exec(w.location.pathname);
      return m ? m[1] + "|" + (m[2] || "") : null;
    }

    function laeuft(k) {
      var e = k && laufend[k];
      if (!e) return false;
      if (jetzt() > e.bis) { delete laufend[k]; return false; }
      return true;
    }

    function starten(k) {
      var marke = ++zaehler;
      laufend[k] = {bis: jetzt() + DAUER, marke: marke};
      return function () { if (laufend[k] && laufend[k].marke === marke) delete laufend[k]; };
    }

    // Die Oberflaeche liest ihren Zweig wie bisher, der zweite zeigt das Ende.
    function stromBeobachten(versprechen, k, init) {
      var fertig = starten(k);
      try {
        var sig = init && init.signal;
        if (sig && sig.aborted) fertig();
        else if (sig) sig.addEventListener("abort", fertig);
      } catch (e) {}
      return versprechen.then(function (antwort) {
        try {
          if (!antwort || !antwort.ok || !antwort.body || typeof antwort.body.tee !== "function"
              || typeof w.Response !== "function") { fertig(); return antwort; }
          var zwei = antwort.body.tee(), leser = zwei[1].getReader();
          (function weiter() {
            leser.read().then(function (r) { if (r.done) fertig(); else weiter(); }, fertig);
          })();
          return new w.Response(zwei[0], {status: antwort.status, statusText: antwort.statusText,
                                          headers: antwort.headers});
        } catch (e) { fertig(); return antwort; }
      }, function (fehler) { fertig(); throw fehler; });
    }

    function anmeldung(init) {
      var h = init && init.headers;
      try {
        if (h && typeof h.get === "function") {
          var a = h.get("Authorization");
          return a === null ? {} : {Authorization: a};
        }
        if (h && Object.prototype.hasOwnProperty.call(h, "Authorization")) return {Authorization: String(h.Authorization)};
      } catch (e) {}
      return {};
    }

    function hatPlatzhalter(daten) {
      var h = daten && daten.history;
      if (!h || !h.length) return false;
      for (var i = 0; i < h.length; i++) if (h[i] && h[i].chatId === -999998) return true;
      return false;
    }

    function einmalErlaubt(k) {
      try {
        var name = "ki4ki_neu_geladen|" + k, alt = Number(w.sessionStorage.getItem(name)) || 0;
        if (jetzt() - alt < DAUER) return false;
        w.sessionStorage.setItem(name, String(jetzt()));
        return true;
      } catch (e) { return false; }
    }

    function neuLaden(k) {
      try {
        var feld = d.getElementById(EINGABE), teile = k.split("|");
        if (feld && feld.value) {
          var karte = JSON.parse(w.localStorage.getItem(ENTWURF) || "{}") || {};
          karte[teile[1] || teile[0]] = feld.value;
          w.localStorage.setItem(ENTWURF, JSON.stringify(karte));
        }
      } catch (e) {}
      try { w.location.reload(); } catch (e) {}
    }

    function nachfragen(k, kopf) {
      if (nachgefragt[k]) return;
      nachgefragt[k] = true;
      var teile = k.split("|"), ende = jetzt() + DAUER, sahLaufen = false;
      var url = "/ki4ki/laeuft?bereich=" + encodeURIComponent(teile[0])
                + (teile[1] ? "&faden=" + encodeURIComponent(teile[1]) : "");
      function aufhoeren() { delete nachgefragt[k]; }
      function planen() { w.setTimeout(runde, TAKT); }
      function runde() {
        try {
          if (jetzt() > ende || seitenSchluessel() !== k) return aufhoeren();
          if (laeuft(k)) return planen();   // eigene Frage in diesem Tab laeuft noch
          echtFetch.call(w, url, {headers: kopf, credentials: "same-origin", cache: "no-store"})
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (j) {
              if (!j || typeof j.laeuft !== "boolean") return aufhoeren();
              if (j.laeuft) { sahLaufen = true; return planen(); }
              aufhoeren();
              if (sahLaufen || einmalErlaubt(k)) neuLaden(k);
            }, planen);
        } catch (e) { aufhoeren(); }
      }
      planen();
    }

    function verlaufBeobachten(versprechen, k, init) {
      versprechen.then(function (antwort) {
        try {
          if (!antwort || !antwort.ok || nachgefragt[k]) return;
          antwort.clone().json().then(function (daten) {
            if (hatPlatzhalter(daten)) nachfragen(k, anmeldung(init));
          }, function () {});
        } catch (e) {}
      }, function () {});
      return versprechen;
    }

    w.fetch = function (eingabe, init) {
      var versprechen = echtFetch.apply(w, arguments);
      try {
        var url = typeof eingabe === "string" ? eingabe : (eingabe && eingabe.url) || String(eingabe || "");
        var art = String((init && init.method) || (eingabe && eingabe.method) || "GET").toUpperCase(), k;
        if (art === "POST" && (k = apiSchluessel(url, "stream-chat"))) return stromBeobachten(versprechen, k, init);
        if (art === "GET" && (k = apiSchluessel(url, "chats"))) return verlaufBeobachten(versprechen, k, init);
      } catch (e) {}
      return versprechen;
    };

    function hinweisen() {
      try {
        if (!hinweis) {
          hinweis = d.createElement("div");
          hinweis.setAttribute("role", "status");
          hinweis.style.cssText =
            "position:fixed;bottom:150px;left:50%;transform:translateX(-50%);z-index:2147483647;" +
            "max-width:min(92vw,520px);background:#11151c;color:#e8edf5;padding:9px 14px;" +
            "border:1px solid #3b4252;border-radius:8px;pointer-events:none;" +
            "font:13px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;box-shadow:0 6px 24px rgba(0,0,0,.35)";
        }
        hinweis.textContent = HINWEIS;
        if (!hinweis.parentNode) d.body.appendChild(hinweis);
        w.clearTimeout(hinweisWeg);
        hinweisWeg = w.setTimeout(function () { try { hinweis.remove(); } catch (e) {} }, 5000);
      } catch (e) {}
    }

    function gesperrt(feld) {
      return !!(feld && String(feld.value || "").trim() && laeuft(seitenSchluessel()));
    }

    function anhalten(e) {
      e.preventDefault();
      e.stopImmediatePropagation();
      hinweisen();
    }

    w.addEventListener("keydown", function (e) {
      try {
        if ((e.key === "Enter" || e.keyCode === 13) && !e.shiftKey && !e.isComposing
            && e.target && e.target.id === EINGABE && gesperrt(e.target)) anhalten(e);
      } catch (x) {}
    }, true);
    w.addEventListener("submit", function (e) {
      try {
        var f = e.target, feld = f && f.querySelector && f.querySelector("#" + EINGABE);
        if (gesperrt(feld)) anhalten(e);
      } catch (x) {}
    }, true);
  } catch (e) {}
})(window);
</script>
"""


# Gedaechtnis der geprueften Fassungen.
#
# AnythingLLM legt die ROHE Antwort in seiner Datenbank ab. Nach dem
# Neuladen oder beim Wechsel des Gespraechsfadens waeren Belege, Seiten und
# Verweise wieder weg - genau das faellt beim erneuten Oeffnen auf.
#
# In die Datenbank schreiben geht nicht: Sie gehoert einem anderen Konto,
# und an fremden Rechten wird nichts gedreht. Also merkt sich
# der Proxy die gepruefte Fassung selbst und setzt sie beim Laden des
# Verlaufs wieder ein. Der Schluessel ist der Rohtext - der steht in der
# Datenbank und kommt beim Laden zurueck.
GEDAECHTNIS = (os.environ.get("KI4KI_GEDAECHTNIS")
               or os.path.expanduser("~/ki4ki/reextract/.geprueft.json"))
HOECHSTENS = 2000
_geprueft = {}
_gsperre = threading.Lock()



def _quelle_objekt(titel, text="", seite=None):
    import uuid as _uuid
    name = titel if titel.endswith(".md") else titel + ".md"
    # Angezeigt wird die Endung des Originals, nie die der Textfassung.
    stamm = titel
    for _endung in (".md", ".pdf"):
        if stamm.endswith(_endung):
            stamm = stamm[:-len(_endung)]
    try:
        endung = ".pdf" if _pdf_schluessel_roh(stamm) else ""
    except Exception:
        endung = ""
    return {"id": str(_uuid.uuid4()),
            "url": "file:///app/collector/hotdir/%s" % name,
            "title": stamm + endung + ((" · Seite %d" % seite) if seite else ""),
            "docAuthor": "KI4KI", "description": "Fundstelle der Belegprüfung",
            "docSource": "KI4KI Belegprüfung", "chunkSource": "",
            "published": "", "wordCount": len((text or "").split()),
            "token_count_estimate": max(1, len(text or "") // 4),
            "text": text or titel, "score": 1.0}


QUELLENLEISTE = False


def _fuer_oberflaeche(pfad):
    return not re.match(r"^/api/v1/", pfad or "")


def _quellen_heilen(liste):
    """Gespeicherte Quellen auf die Form bringen, die die Oberflaeche erwartet."""
    heil = []
    for q in liste or []:
        if not isinstance(q, dict):
            continue
        if q.get("url") and q.get("id"):
            heil.append(q)
            continue
        titel = str(q.get("title") or q.get("titel") or "Quelle ohne Titel")
        seite = None
        if " · Seite " in titel:
            titel, _, rest = titel.rpartition(" · Seite ")
            seite = int(rest) if rest.isdigit() else None
        heil.append(_quelle_objekt(titel, str(q.get("text") or ""), seite))
    return heil


def _neue_marke(vorsilbe="ki4ki"):
    """Eine frische Nachrichtenkennung.

    KI4KI-MARKE. Die Oberflaeche gruppiert Chatnachrichten nach dieser
    Kennung. Feste Kennungen wie "geprueft" oder "zusammenfassung" fuehrten
    dazu, dass die Antwort auf eine Folgefrage in die Nachricht der ersten
    Frage rutschte - der Fehler trat bei jeder zweiten Frage eines
    Gespraechs auf.

    Absichtlich ohne "import uuid": Im Chatweg gibt es eine lokale
    Variable dieses Namens mit der Kennung von AnythingLLM, und ein Import
    auf Modulebene wuerde sie ueberdecken.
    """
    return "%s-%s" % (vorsilbe, binascii.hexlify(os.urandom(8)).decode())


# ---------------------------------------------------------------------------
#  Direkte Antworten im Thread halten (Persistenz OHNE DB-Schreiben)
#  AnythingLLM speichert nur, was ES erzeugt - unsere "am Modell vorbei"-
#  Antworten (Bestand, Rueckfrage, Zusammenfassung, Abriss) verschwinden sonst
#  beim Thread-Umschalten. Hier gemerkt, in _verlauf wieder eingeblendet.
# ---------------------------------------------------------------------------
_nachtrag_sperre = threading.Lock()
NACHTRAG_DATEI = (os.environ.get("KI4KI_THREAD_NACHTRAG")
                  or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  ".thread-nachtrag.json"))


def _nachtrag_alle():
    try:
        with open(NACHTRAG_DATEI, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


FADEN_LOESCHEN = re.compile(
    r"^/api/(?:v1/)?workspace/([^/]+)/thread/([^/]+)/?$")
FAEDEN_LOESCHEN = re.compile(
    r"^/api/(?:v1/)?workspace/([^/]+)/thread-bulk-delete/?$")


def _nachtrag_vergessen(schluessel):
    """Eintraege eines Fadens verwerfen. Wirft nie; meldet, wie viele es waren."""
    weg = 0
    try:
        with _nachtrag_sperre:
            alle = _nachtrag_alle()
            for s in list(schluessel):
                if s in alle:
                    weg += len(alle.pop(s) or [])
            if weg:
                tmp = NACHTRAG_DATEI + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(alle, fh, ensure_ascii=False)
                os.replace(tmp, NACHTRAG_DATEI)
    except Exception as e:
        print("[Nachtrag] Vergessen fehlgeschlagen: %s" % str(e)[:90],
              file=sys.stderr, flush=True)
    return weg


def _nachtrag_bereich_vergessen(bereich):
    """Alle Faeden eines Bereichs verwerfen - beim Loeschen des Bereichs."""
    return _nachtrag_vergessen(
        [s for s in _nachtrag_alle() if s.split("|")[0] == bereich])


ARBEITET_DATEI = (os.environ.get("KI4KI_THREAD_ARBEITET")
                  or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  ".thread-arbeitet.json"))
def _minuten(sekunden):
    return int(-(-float(sekunden) // 60))


def _wartetexte(an, frage_s, zusammenfassung_s, laengste_s):
    if an:
        m, mz = _minuten(frage_s), _minuten(zusammenfassung_s)
        dauer = "bis zu %d Minuten dauern (eine Zusammenfassung bis zu %d)" % (m, mz)
    else:
        m = _minuten(laengste_s + 60)
        dauer = "bis zu %d Minuten dauern" % m
    arbeitet = ("*Deine Frage wird noch bearbeitet. Das kann %s. Die Antwort "
                "erscheint hier von selbst, auch wenn du zwischendurch weggehst. "
                "Bitte nicht noch einmal abschicken.*" % dauer)
    warte = ("*Deine vorige Frage läuft noch und wird gleich oben beantwortet. Diese hier stell bitte "
             "danach noch einmal, oder sofort in einem neuen Thread.*")
    return arbeitet, warte


ARBEITET_TEXT, WARTE_TEXT = _wartetexte(frist.AN, frist.FRIST, frist.FRIST_ZUSAMMENFASSUNG, frist.LAENGSTE)


# Wie lange eine Gespraechssperre hoechstens gilt: laengste Frist + 60 s.
# Geloest wird sie normal vom Besitzer; der Ablauf ist nur die Sicherung.
SPERRE_DAUER = frist.LAENGSTE + 60


def _arbeitet_alle():
    try:
        with open(ARBEITET_DATEI, encoding="utf-8") as fh:
            return json.load(fh) or {}
    except Exception:
        return {}


def _arbeitet_schreiben(alle):
    tmp = ARBEITET_DATEI + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(alle, fh, ensure_ascii=False)
    os.replace(tmp, ARBEITET_DATEI)


_CHAT_AKTIV = [0]
_CHAT_ZAEHLER_SPERRE = threading.Lock()


def chat_aktiv():
    """Wie viele Chatanfragen gerade laufen (gezaehlt in do_POST)."""
    return _CHAT_AKTIV[0]


def _chat_zaehlen(schritt):
    with _CHAT_ZAEHLER_SPERRE:
        _CHAT_AKTIV[0] = max(0, _CHAT_AKTIV[0] + schritt)


def _ohne_zitat(text):
    return re.sub(r"'[^']*'|\"[^\"]*\"|\[[^\]]*\]", "…", str(text or ""))


def _hintergrund_aktiv():
    """Laeuft gerade Katalog-Hintergrundarbeit? (fuer die Messzeile)"""
    try:
        import bestand as _b
        return _b.hintergrund_aktiv()
    except Exception:
        return False


def _bestand_anbinden():
    """Der Katalog erfaehrt, ob gerade eine Chatfrage laeuft - seine
    Hintergrundarbeit wartet dann (Trichter-Entwurf 0.5)."""
    import bestand as _b
    _b.CHAT_LAEUFT = lambda: chat_aktiv() > 0


def _arbeitet_nehmen(kennung, frage, jetzt=None, angekommen=None):
    """Sperre fuer EIN Gespraech nehmen. Marke = genommen, None = dort laeuft
    schon eine Frage. Pruefen und Setzen geschehen unter EINER Sperre."""
    jetzt = time.time() if jetzt is None else jetzt
    marke = os.urandom(8).hex()
    try:
        with _gsperre:
            alle = _arbeitet_alle()
            lauf = alle.get(kennung)
            if lauf and jetzt - (lauf.get("wann") or 0) < SPERRE_DAUER:
                return None
            alle[kennung] = {"frage": frage or "", "wann": jetzt, "marke": marke}
            if angekommen is not None:
                alle[kennung]["angekommen"] = angekommen
            _arbeitet_schreiben(alle)
    except Exception:
        # Datei kaputt oder nicht beschreibbar: lieber ohne Sperre antworten
        # als gar nicht (so hielt es schon _arbeitet_setzen).
        traceback.print_exc(file=sys.stderr)
    return marke


def _arbeitet_weg(kennung, marke):
    """Nur der Besitzer gibt frei - ein verspaeteter alter Aufruf entfernt
    keine inzwischen neu genommene Sperre."""
    try:
        with _gsperre:
            alle = _arbeitet_alle()
            if (alle.get(kennung) or {}).get("marke") == marke:
                alle.pop(kennung, None)
                _arbeitet_schreiben(alle)
    except Exception:
        pass


def _arbeitet_leeren():
    """Beim Start: Sperren eines frueheren Laufs gelten nicht mehr."""
    try:
        with _gsperre:
            _arbeitet_schreiben({})
    except Exception:
        traceback.print_exc(file=sys.stderr)


def _faden_teil(slug):
    """Pfad-Slug als Schluesselteil - "api:" bleibt dem JSON-Weg vorbehalten (wie in Verlauf.kennung)."""
    return "_" + slug if slug.startswith("api:") else slug


def _nachtrag_schluessel(pfad, kopfzeilen=None):
    """Schluessel des Nachtrags: Browser "bereich|faden" bzw. "bereich|default|<konto>", JSON ohne Faden im
    Pfad "bereich|api:<sessionId>" bzw. "bereich|api:default" - nie der Browser-Standardchat."""
    m = re.match(r"^/api/(?:v1/)?workspace/([^/]+)(?:/thread/([^/]+))?", pfad or "")
    if not m:
        return None
    if m.group(2):
        return "%s|%s" % (m.group(1), _faden_teil(m.group(2)))
    if (pfad or "").startswith("/api/v1/"):
        teil = GESPRAECHE.kennung(pfad, kopfzeilen).split("|", 1)[1]
        return "%s|%s" % (m.group(1), teil if teil.startswith("api:") else "api:default")
    konto = _nachtrag_konto(kopfzeilen)
    return "%s|default|%s" % (m.group(1), konto) if konto else None


def _nachtrag_konto(kopfzeilen):
    """Das Konto fuer den Standardchat-Nachtrag (Pseudonym) - '' wenn keines bestimmbar ist."""
    try:
        konto = konto_aus_anfrage(kopfzeilen or {}) if kopfzeilen else ""
        if not konto or konto.startswith(("sitzung-", "dienst-", "unbekannt")):
            return ""
        return re.sub(r"[^A-Za-z0-9_.@-]", "_", pruefprotokoll.pseudonym(konto))[:80]
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return ""


def nachtrag_fuer_anfrage(pfad, kopfzeilen):
    """I-3: Die direkten Antworten, die DIESE Anmeldung in diesem Verlauf sehen darf - [] im Zweifel.
    Rechtefunktion fuer wegabgleich.py: Nur hierueber blendet _verlauf Gespeichertes ein."""
    schl = _nachtrag_schluessel(pfad, kopfzeilen)
    if not schl:
        return []
    return _nachtrag_alle().get(schl) or []


def _nachtrag_merken(schluessel, prompt, text, quellen, wann, anfrage=None):
    """Eine direkt beantwortete Frage fuer den Thread festhalten. Wirft nie.
    Doppelt ist nur dieselbe Antwort derselben Anfrage - wann ist der Eingang und allein nicht eindeutig."""
    # API-Schluessel liest kein Verlaufsabruf, sie wuechsen nur (je sessionId ein neuer).
    if (schluessel or "").split("|", 1)[-1].startswith("api:"):
        return
    try:
        with _nachtrag_sperre:
            alle = _nachtrag_alle()
            liste = alle.get(schluessel) or []
            for e in liste:
                if e.get("prompt") == prompt and e.get("wann") == wann and e.get("text") == text \
                        and e.get("anfrage") == anfrage:
                    return
            neu = {"prompt": prompt, "text": text, "sources": list(quellen or []) if QUELLENLEISTE else [], "wann": wann}
            if anfrage:
                neu["anfrage"] = anfrage
            liste.append(neu)
            alle[schluessel] = liste[-200:]
            tmp = NACHTRAG_DATEI + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(alle, fh, ensure_ascii=False)
            os.replace(tmp, NACHTRAG_DATEI)
    except Exception as e:
        print("[Nachtrag] %s" % str(e)[:90], file=sys.stderr, flush=True)


def _nachtrag_einblenden(history, gespeichert):
    """Fehlende direkte Antworten chronologisch einfuegen, im selben Format
    wie AnythingLLMs convertToChatHistory (user- + assistant-Objekt). Wirft nie."""
    h = history if isinstance(history, list) else []
    paare = []
    vorhanden = set()
    i = 0
    while i < len(h):
        u = h[i]
        a = h[i + 1] if i + 1 < len(h) else None
        if (isinstance(u, dict) and u.get("role") == "user"
                and isinstance(a, dict) and a.get("role") == "assistant"):
            vorhanden.add((u.get("content"), u.get("sentAt")))
            paare.append((u.get("sentAt") or 0, [u, a]))
            i += 2
        else:
            paare.append(((u.get("sentAt") if isinstance(u, dict) else 0) or 0, [u]))
            i += 1
    n = 0
    for k, e in enumerate(gespeichert or []):
        wann = int(e.get("wann") or 0)
        if (e.get("prompt"), wann) in vorhanden:
            continue
        cid = -(1000000 + k)
        u = {"role": "user", "content": e.get("prompt") or "",
             "sentAt": wann, "attachments": [], "chatId": cid}
        a = {"type": "chart", "role": "assistant", "content": e.get("text") or "",
             "sources": _quellen_heilen(e.get("sources")), "chatId": cid, "sentAt": wann,
             "feedbackScore": None, "metrics": {}}
        paare.append((wann, [u, a]))
        n += 1
    if not n:
        return history, 0
    paare.sort(key=lambda p: p[0])
    neu = []
    for _, gruppe in paare:
        neu.extend(gruppe)
    return neu, n


def _platzhalter_einsetzen(history, frage, wann, angekommen=None):
    """Die laufende Frage mit Platzhalter dort einsetzen, wo sie gefragt wurde - auch in einen nicht leeren Verlauf.
    angekommen = Eingang der laufenden Anfrage; Eintraege davor gehoeren zu frueheren Fragen."""
    ab = int(wann if angekommen is None else angekommen)

    def eigene(e):
        return (isinstance(e, dict) and e.get("role") == "user" and e.get("content") == frage
                and (e.get("sentAt") or 0) >= ab)
    for k, e in enumerate(history):
        nach = history[k + 1] if k + 1 < len(history) else None
        if eigene(e) and isinstance(nach, dict) and nach.get("role") == "assistant":
            return history          # schon festgehalten, nur die Sperre ist noch nicht frei
    i = len(history)
    for k, e in enumerate(history):
        if isinstance(e, dict) and e.get("role") == "user" and (e.get("sentAt") or 0) > wann:
            i = k
            break
    neu = [{"type": "chart", "role": "assistant", "content": ARBEITET_TEXT, "sources": [],
            "chatId": -999998, "sentAt": wann + 1, "feedbackScore": None, "metrics": {}}]
    if not (i > 0 and eigene(history[i - 1])):
        neu.insert(0, {"role": "user", "content": frage, "sentAt": ab,
                       "attachments": [], "chatId": -999998})
    history[i:i] = neu
    return history


def _schluessel(rohtext):
    import hashlib
    return hashlib.sha1(re.sub(r"\s+", " ", rohtext).strip().encode()).hexdigest()


def gedaechtnis_laden():
    global _geprueft
    try:
        with open(GEDAECHTNIS, encoding="utf-8") as fh:
            _geprueft = json.load(fh)
    except Exception:
        _geprueft = {}
    return len(_geprueft)


def gedaechtnis_merken(roh, geprueft, quellen, oberflaeche=True):
    if not roh.strip() or geprueft == roh:
        return
    with _gsperre:
        _geprueft[_schluessel(roh)] = ({"text": geprueft, "sources": quellen} if QUELLENLEISTE or not oberflaeche
                                       else {"text": geprueft, "sources": [], "ohne_quellen": True})
        if len(_geprueft) > HOECHSTENS:
            for k in list(_geprueft)[:len(_geprueft) - HOECHSTENS]:
                _geprueft.pop(k, None)
        try:
            vorlaeufig = GEDAECHTNIS + ".neu"
            with open(vorlaeufig, "w", encoding="utf-8") as fh:
                json.dump(_geprueft, fh, ensure_ascii=False)
            os.replace(vorlaeufig, GEDAECHTNIS)
        except Exception as e:
            print("[Gedaechtnis] %s" % str(e)[:90], file=sys.stderr, flush=True)


# Der Block, den die woertliche Suche an die Frage haengt. Er muss dorthin -
# AnythingLLM nimmt keinen zweiten Kanal fuer Zusatzkontext. Er darf aber
# nicht im gespeicherten Verlauf als die Frage des Menschen erscheinen.
_ZUSATZ_MARKE = "WOERTLICHE FUNDSTELLEN zu"
# Marke des Suchbegriffe-Blocks vor der Frage, siehe such_nachricht.
_SUCH_MARKE = "SUCHBEGRIFFE:"


def such_nachricht(frage, kern):
    return "%s %s\n\n%s" % (_SUCH_MARKE, kern, frage)


def frage_saeubern(text):
    """Was der Proxy an eine Frage gesetzt hat, wieder abnehmen.

    Beim Umschalten des Threads landete der angehaengte Fundstellen-Block
    faelschlich als erste Frage des Menschen im Verlauf - ueber 6.000
    Zeichen Fundstellen als seine Frage. Dasselbe gilt fuer die Suchbegriffe.

    Der Schnitt ist verlustfrei: Was abgenommen wird, ist Kopie oder Ableitung.
    """
    if not text:
        return text
    if text.startswith(_SUCH_MARKE) and "\n\n" in text:
        text = text.split("\n\n", 1)[1]
    for marke in (_ZUSATZ_MARKE, "\n\n" + _SUCH_MARKE + " "):
        if marke in text:
            text = text[:text.index(marke)].rstrip()
    kern, strich, rest = text.partition(" \u2014 ")
    if strich and rest and assistent.such_verdichten(rest) == kern:
        text = rest
    return text


MODELL_ANZEIGE = (os.environ.get("KI4KI_MODELL_ANZEIGE", "1") != "0")


def _modell_zeile(modell, sekunden=None, zeichen=None):
    """Sichtbare Fusszeile: WELCHES Modell die Antwort formuliert hat, mit
    Tempo und geschaetzter Tokenzahl. Tokens sind geschaetzt (~Zeichen/4),
    weil der Datenstrom von AnythingLLM keine echte Zahl mitliefert - lieber
    ehrlich geschaetzt als falsch genau. Abschaltbar: KI4KI_MODELL_ANZEIGE=0."""
    if not MODELL_ANZEIGE:
        return ""
    zusatz = ""
    if sekunden is not None:
        if sekunden >= 90:
            _z = "%d min %d s" % (int(sekunden // 60), int(sekunden % 60))
        else:
            _z = "%.0f s" % sekunden
        zusatz = " \u00b7 Antwortzeit %s" % _z
    return "\n\n*Sprachmodell %s%s*" % (modell, zusatz)


def _allgemein_zeile(modell, sekunden=None):
    """KI4KI-ALLROUNDER: Fusszeile fuer Allgemeinwissen-Antworten in EINER
    Zeile - WER geantwortet hat UND dass es NICHT belegt ist. Kein zweites
    Marken-Symbol und kein '(inkl. Belegpruefung)', weil nichts geprueft
    wurde. Abschaltbar wie die uebliche Zeile: KI4KI_MODELL_ANZEIGE=0."""
    if not MODELL_ANZEIGE:
        return "\n\n---\n*Allgemeinwissen, nicht aus den Dokumenten belegt.*"
    z = ""
    if sekunden is not None:
        if sekunden >= 90:
            z = " \u00b7 Antwortzeit %d min %d s" % (
                int(sekunden // 60), int(sekunden % 60))
        else:
            z = " \u00b7 Antwortzeit %.0f s" % sekunden
    return ("\n\n---\n*Allgemeinwissen des Sprachmodells **%s**, nicht aus "
            "den Dokumenten belegt%s*" % (modell, z))


def _katalog_zeile():
    """A: Katalog-Antworten sichtbar als 'ohne KI' kennzeichnen - damit klar
    ist, dass hier nichts formuliert, sondern nachgeschlagen wurde."""
    if not MODELL_ANZEIGE:
        return ""
    return "\n\n---\n*Aus dem Katalog zusammengestellt, ohne Sprachmodell.*"


E2B_ANTWORT = (os.environ.get("KI4KI_E2B_ANTWORT", "1") != "0")
# KI4KI-BILD: "Zeig mir Bild 2.1" / "Kannst du mir ein Diagramm zeigen?" direkt
# aus dem Dokument beantworten (Bildunterschrift-Seite suchen, Bild anhaengen),
# statt ueber die Aehnlichkeitssuche, die zu "2.1" nur Zufallsstellen liefert.
# Abschaltbar mit KI4KI_BILD_ANTWORT=0.
BILD_ANTWORT = (os.environ.get("KI4KI_BILD_ANTWORT", "1") != "0")
BILD_BESCHREIBEN_HINWEIS = "*Maschinell erzeugte Bildbeschreibung (aus Bildunterschrift und Seitentext, nicht aus dem Bild).*"
BILDMODELL_HINWEIS = "*Bildinhalt laut Beschreibung, die ein Bildmodell beim Einlesen aus dem Bild erstellt hat – nicht aus dem Dokumenttext.*"
BILDMODELL_ANFANG = gespraechsmodus.BILDMODELL_ANFANG
BILDMODELL_ENDE = gespraechsmodus.BILDMODELL_ENDE
# Je Werkzeugergebnis: hoechstens so viele Beschreibungen und Zeichen, je Beschreibung
# hoechstens BILDMODELL_JE_BILD Zeichen. 140 Folien wuerden sonst das Fenster fuellen.
BILDMODELL_HOECHSTENS = 12
BILDMODELL_ZEICHEN = 4000
BILDMODELL_JE_BILD = 600
_BILDMODELL_HINWEIS_IM_TEXT = re.compile(r"[ \t]*" + re.escape(BILDMODELL_HINWEIS) + r"[ \t]*\n*")


_ohne_bildmodell = gespraechsmodus.ohne_bildmodell


BILDBESCHREIBUNG_VERMERK = fadenfrage.BILDBESCHREIBUNG_VERMERK


def _bildbeschreibung_klammer(name, seite):
    """'(Name, S. n – Bildbeschreibung)' - bewusst keine Belegklammer, die ein zweiter Pruefgang erkennt."""
    return "(%sS. %d – %s)" % (("%s, " % name) if name else "", int(seite), BILDBESCHREIBUNG_VERMERK)


_BILDMETA_MASCHINELL = re.compile(r"maschinell\w*\s+(?:\w+\s+){0,4}?erzeugt", re.I)
_BILDWORT_META = re.compile(r"\b(?:bild\w*|abbildung\w*|\w*beschreibung\w*|foto\w*)", re.I)
_BILDMETA_SATZ = re.compile(
    r"\bsehe\s+(?:das|die|dieses|diese)\s+(?:bild|bilder|abbildung\w*|foto\w*|folie\w*)\s+(?:selbst\s+)?nicht\b|"
    r"\bsehe\s+(?:das|die)\s+(?:bild|bilder)\s+nicht\s+selbst\b|"
    r"stamm(?:t|en)\s+ausschlie(?:ß|ss)lich\s+aus\s+(?:dieser|der|den)\s+(?:bild)?beschreibung", re.I)
_BILDMETA_REST = re.compile(r"^[\W_]*(?:(?:wichtiger\s+)?hinweis)?[\W_]*$", re.I)
# Meta-Teilsatz am Satzanfang, der vor einem Beleg wegfallen darf: "Ich sehe die Abbildung nicht, aber ..."
_BILDMETA_VORN = re.compile(
    r"^(?:ich\s+sehe\s+(?:das|die|dieses|diese)\s+(?:bild|bilder|abbildung\w*|foto\w*|folie\w*)\s+(?:selbst\s+)?"
    r"nicht(?:\s+selbst)?\s*,\s*(?:aber|doch|jedoch)?\s*|"
    r"(?:laut|gem(?:ä|ae)(?:ß|ss)|nach)\s+(?:der|dem|den)\s+maschinell\w*\s+(?:\w+\s+){0,2}?\w*beschreibung\w*\s*,?\s*)",
    re.I)
# Womit der Rest sauber als Satz beginnt (kein Verb vorn: "zeigt Folie 4 ..." waere keiner).
_SATZANFANG = re.compile(r"^(?:laut|gem(?:ä|ae)(?:ß|ss)|nach|die|der|das|den|dem|ein|eine|es|sie|er|man|dort|hier|"
                         r"auf|in|im|folie|seite|bild|abbildung)\b", re.I)
_BILDMETA_SATZGRENZE = re.compile(r"(?<=[.!?])\s+(?=[A-ZÄÖÜ])")


def _ist_bildmeta(text):
    return bool(_BILDMETA_SATZ.search(text or "")
                or (_BILDMETA_MASCHINELL.search(text or "") and _BILDWORT_META.search(text or "")))


def _ohne_bildmeta_satz(satz):
    """Ein Satz ohne Meta-Hinweis: None = faellt ganz, sonst der (ggf. gekuerzte) Satz."""
    if not _ist_bildmeta(satz):
        return satz
    if not (gespraechsmodus._BELEG.search(satz) or "](" in satz):
        return None
    # Mit Beleg oder Link nie ganz streichen - nur den Meta-Teilsatz vorn, wenn der Rest sauber beginnt.
    m = _BILDMETA_VORN.match(satz)
    rest = satz[m.end():] if m else ""
    if rest and _SATZANFANG.match(rest) and not _ist_bildmeta(rest):
        return rest[0].upper() + rest[1:]
    return satz


def _ohne_bildmeta(text):
    """Saetze, mit denen das Modell selbst auf die maschinelle Bildbeschreibung hinweist, ohne die
    Antwort. Bleibt von einem Absatz nur Zierrat ("**Wichtiger Hinweis:**"), faellt er ganz.
    Belegklammern werden nie zerschnitten (Satzgrenze nur vor Grossbuchstaben)."""
    if not text or not _ist_bildmeta(text):
        return text
    absaetze = []
    for absatz in re.split(r"\n\s*\n", text):
        roh = absatz.strip()
        if not _ist_bildmeta(roh):
            absaetze.append(roh)
            continue
        saetze = [_ohne_bildmeta_satz(x) for x in _BILDMETA_SATZGRENZE.split(roh)]
        bleibt = " ".join(x for x in saetze if x).strip()
        if bleibt and not _BILDMETA_REST.match(bleibt):
            absaetze.append(bleibt)
    return "\n\n".join(absaetze)


def _bildmodell_hinweis(text, geliefert):
    """Der Hinweis einmal vor der Antwort, wenn in diesem Zug Beschreibungen des
    Bildmodells geliefert wurden. Vom Modell abgeschriebene Hinweise fallen weg -
    den Hinweis setzt nur die Anlage."""
    if text and BILDMODELL_HINWEIS in text:
        text = _BILDMODELL_HINWEIS_IM_TEXT.sub("", text).strip()
    if not geliefert:
        return text
    return BILDMODELL_HINWEIS + "\n\n" + (text or "")


# Seitenangaben in Werkzeugergebnissen: hoechstens so viele Eintraege, dann "…".
SEITENANGABEN_HOECHSTENS = 40


def _bereiche(eintraege, hoechstens):
    """[(seite, anzahl)] -> "2-5, 7 (3 Bilder auf dieser Seite), 9" - Folgen von
    Seiten mit je einem Bild als Bereich, die Anzahl nur, wo es mehr sind."""
    teile, lauf = [], []

    def _lauf_schliessen():
        if lauf:
            teile.append(str(lauf[0]) if len(lauf) == 1 else "%d-%d" % (lauf[0], lauf[-1]))
            del lauf[:]
    for s, n in sorted(eintraege):
        if n <= 1 and lauf and s == lauf[-1] + 1:
            lauf.append(s)
            continue
        _lauf_schliessen()
        if n <= 1:
            lauf.append(s)
        else:
            teile.append("%d (%d Bilder auf dieser Seite)" % (s, n))
    _lauf_schliessen()
    if len(teile) > hoechstens:
        return ", ".join(teile[:hoechstens]) + ", …"
    return ", ".join(teile)


def _seitenbereiche(seiten, hoechstens=12):
    """Seitenzahlen -> "2-5, 7" (Restvermerk der Bildbeschreibungen)."""
    return _bereiche([(s, 1) for s in set(seiten)], hoechstens)


def _bildmodell_hinweis_faellig(text, zustand, frage):
    if not zustand.get("bildmodell"):
        return False
    # R2: seite_zeigen lieferte Beschreibungen, und die Antwort sagt neben dem Seitenbild mehr
    # als einen Satz - auch eine kurze Uebernahme ("eine Probe mit Riss am Rand") traegt den Hinweis.
    if zustand.get("bildmodell_seite_zeigen") and fadenfrage.mehr_als_ein_satz(text):
        return True
    return fadenfrage.ist_bildfrage(frage, praesentation=bool(zustand.get("bildmodell_ohne_unterschrift"))) \
        or fadenfrage.beschreibung_uebernommen(
        text, zustand.get("bildmodell_texte"), frage)


def _seitenfolge(je_seite):
    """[(seite, anzahl)] -> "Seite 4" | "Seiten 2-5, 7 (3 Bilder auf dieser Seite), 9"."""
    return ("Seite " if len(je_seite) == 1 else "Seiten ") + _bereiche(je_seite, SEITENANGABEN_HOECHSTENS)

_DEF_MUSTER = re.compile(
    r"^\s*(was ist (ein|eine|der|die|das)?|was sind|was bedeutet|"
    r"was versteht man unter|wof\u00fcr steht|definiere|was hei\u00dft|"
    r"was heisst)\b", re.I)


def _ist_definitionsfrage(frage):
    """Eine kurze, einzelne 'Was ist X?'-Frage - der Fall, den das kleine
    Modell aus einer Fundstelle beantworten kann. Vergleiche/Verfahren
    ('Unterschied', 'wie', 'warum') gehoeren NICHT hierher."""
    f = (frage or "").strip()
    if not f or len(f) > 120 or f.count("?") > 1:
        return False
    if re.search(r"\b(unterschied|vergleich|wie |warum|weshalb|wieso)\b",
                 f, re.I):
        return False
    return bool(_DEF_MUSTER.match(f))


def _netz_hinweis_zeile():
    """Sichtbare Zeile, wenn die letzte Einordnung ueber das kleine Modell
    lief - damit man sieht, WANN E2B greift. Sonst leer. Wirft nie.
    (Abgeschaltet: verwirrte neben AnythingLLMs eigener Metrik; die
    Einordnung ist interne Mechanik, keine Nutzer-Info.)"""
    return ""


def verlauf_veredeln(daten):
    """Im geladenen Verlauf jede bekannte Rohantwort ersetzen.

    Geht blind durch die Struktur und ersetzt jedes Textfeld, dessen Inhalt
    wir schon einmal geprueft haben. Damit ist es gleichgueltig, wie
    AnythingLLM den Verlauf genau aufbaut.
    """
    ersetzt = [0]

    def gehe(x):
        if isinstance(x, dict):
            for feld in ("text", "content", "response", "prompt", "message"):
                wert = x.get(feld)
                # Nur Felder der Nutzerfrage saeubern, nie Antworten oder Quellen.
                if isinstance(wert, str) and (
                        feld in ("prompt", "message") or x.get("role") == "user"):
                    sauber = frage_saeubern(wert)
                    if sauber != wert:
                        x[feld] = wert = sauber
                        ersetzt[0] += 1
                if isinstance(wert, str) and wert.strip():
                    treffer = _geprueft.get(_schluessel(wert))
                    if treffer:
                        x[feld] = treffer["text"]
                        if treffer.get("ohne_quellen"):
                            x["sources"] = []
                        elif treffer.get("sources"):
                            x["sources"] = _quellen_heilen(treffer["sources"])
                        ersetzt[0] += 1
            for w in x.values():
                gehe(w)
        elif isinstance(x, list):
            for w in x:
                gehe(w)

    gehe(daten)
    return ersetzt[0]


def seite_pruefen(dokument, vermutung, zitat):
    """Die Seitenzahl gegen das Original-PDF pruefen.

    Doclings Marke ist nur eine Schaetzung. Das PDF ist die Instanz.
    """
    stamm = dokument[:-3] if dokument.endswith(".md") else dokument
    stamm = _pdf_schluessel(stamm)
    if not stamm:
        return None
    seite, _ = pdfstelle.finde_seite(stamm, zitat, vermutung)
    return seite


def _wort_norm(s):
    """Kennzeichnende Woerter (>=4 Zeichen, klein) einer Zeichenkette."""
    return set(re.findall(r"[a-zA-Z0-9À-ɏ]{4,}", (s or "").lower()))


def _zitat_disambig(treffer, kontext):
    """Bei mehreren Zitaten auf DERSELBEN Seite den passenden waehlen.

    Jeder Beleg schreibt sein Zitat unmittelbar VOR die Seitenangabe - also
    steht das richtige Zitat im Fliesstext direkt vor DIESEM Link. Wir nehmen
    das Zitat, dessen kennzeichnende Woerter in diesem Textstueck am
    staerksten vorkommen - und NUR bei klarem Treffer (sonst lieber keins,
    damit nie die falsche Stelle markiert wird).
    """
    kw = _wort_norm(kontext)
    if not kw:
        return ""
    best, best_anteil = "", 0.0
    for z in treffer:
        zw = _wort_norm(z)
        if len(zw) < 3:
            continue
        anteil = len(zw & kw) / float(len(zw))
        if anteil > best_anteil:
            best_anteil, best = anteil, z
    return best if best_anteil >= 0.6 else ""


def _zitat_zu(pruefungen, name, seite, kontext=""):
    """Das Zitat, das zu genau diesem Dokument und dieser Seite gehoert.

    Bei mehreren gleich guten Treffern wird bewusst KEIN Zitat angehaengt:
    Dann fuehrt der Verweis ohne Markierung auf die richtige Seite - das
    ist besser als eine Markierung auf der falschen.
    """
    treffer = []
    for p in pruefungen or []:
        orte = p.get("orte") or []
        if not orte and p.get("doku"):
            orte = [(p["doku"], p.get("seiten"))]
        for doku, seiten in orte:
            if not doku or not seiten:
                continue
            if doku.endswith(".md"):
                doku = doku[:-3]
            if doku != name:
                continue
            if str(seite) in [str(s) for s in seiten]:
                zitat = p.get("original", "")
                if zitat and zitat not in treffer:
                    treffer.append(zitat)
    if len(treffer) == 1:
        return treffer[0]
    # Mehrere Zitate auf EINER Seite: frueher blieb die Markierung ganz aus
    #   (siehe oben). Jetzt den passenden am Fliesstext vor DIESEM Link
    #   erkennen - jeder Beleg schreibt sein Zitat direkt davor. Nur bei
    #   klarem Treffer; sonst weiterhin lieber keine als die falsche Marke.
    if len(treffer) > 1 and kontext:
        b = _zitat_disambig(treffer, kontext)
        if b:
            return b
    return ""


def _csv_feld(wert):
    """Ein Feld fuer die Ausfuhr als Tabelle.

    Semikolon als Trenner, weil Excel in deutscher Einstellung nichts
    anderes ohne Nachfrage oeffnet. Anfuehrungszeichen werden verdoppelt,
    Zeilenumbrueche zu Leerzeichen - sonst zerreisst eine mehrzeilige
    Frage die Tabelle und die Spalten verrutschen ab da fuer alles
    Folgende.
    """
    if wert is None:
        return ""
    text = str(wert).replace("\r", " ").replace("\n", " ")
    if any(z in text for z in (";", '"')):
        return '"%s"' % text.replace('"', '""')
    return text


def _wahl_beantwortet(gespraech, frage, art):
    """Antwortet der Fragende auf unsere eigene Rueckfrage?

    Stellt die Anlage "Dazu passen mehrere Dokumente. Welches meinst du?"
    und nennt der Naechste einen der aufgezaehlten Titel, dann ist das
    keine neue Frage, sondern die Wahl. Ohne diesen Schritt landet
    "DVS 2213-1_neu" als gewoehnliche Suche und liefert "keine belastbare
    Information" - die Anlage versteht ihre eigene Rueckfrage nicht.

    Bestandsfragen bleiben unangetastet: "Welche Dokumente habt ihr?" ist
    auch dann eine Bestandsfrage, wenn gerade eine Wahl offen ist.
    """
    if not gespraech or art == "bestand":
        return art
    wahl = GESPRAECHE.offene_wahl(gespraech)
    if not wahl:
        return art
    # "alle" ist eine Antwort auf die Rueckfrage, nur keine, die sich
    # erfuellen laesst. Sie gehoert trotzdem hierher - sonst laeuft sie
    # als gewoehnliche Suche und das Modell antwortet ratlos.
    if assistent.ist_alle_wahl(frage):
        print("[Assistent] Rueckfrage mit 'alle' beantwortet",
              file=sys.stderr, flush=True)
        return "zusammenfassung"
    gewaehlt, _ = assistent.dokument_gemeint(frage, wahl)
    if not gewaehlt:
        return art
    print("[Assistent] Antwort auf die Rueckfrage: %r" % gewaehlt[:70],
          file=sys.stderr, flush=True)
    return "zusammenfassung"


NENNUNG_TILGEN = (os.environ.get("KI4KI_NENNUNG_TILGEN", "1") != "0")


def _themenfremde_nennungen_tilgen(text):
    if not NENNUNG_TILGEN or not text:
        return text
    try:
        _code = re.compile(r"[A-Z]{1,3}-\d{2}-\d{3}(?:\.[a-z0-9]+)?")
        _paren = re.compile(r" ?\(([^()]*[A-Z]{1,3}-\d{2}-\d{3}[^()]*)\)")

        def _woerter(x):
            return _fachwoerter(x)

        def _seiten(code):
            for kand in (_pdf_schluessel(code), code):
                if not kand:
                    continue
                try:
                    seiten = _seitentexte_pdf(kand) or []
                except Exception:
                    seiten = []
                if seiten:
                    return seiten
            return []

        best = {}
        for m in _paren.finditer(text):
            ziel = _woerter(text[max(0, m.start() - 260):m.start()])
            if len(ziel) < 3:
                continue
            for cm in _code.finditer(m.group(1)):
                seiten = _seiten(cm.group(0))
                if not seiten:
                    continue
                d = max((len(ziel & _woerter(t)) for t in seiten), default=0)
                best[cm.group(0)] = max(best.get(cm.group(0), -1), d)
        themenfremd = {c for c, v in best.items() if v >= 0 and v < 3}
        if not themenfremd:
            return text

        def _ersetze(m):
            innen = m.group(1)
            for code in themenfremd:
                innen = re.sub(
                    r"\s*(?:[;,]|und|sowie|&)?\s*" + re.escape(code)
                    + r"(?:\s*,?\s*S(?:eite)?\.?\s*\d+(?:\s*[-\u2013]\s*\d+)?)?",
                    "", innen)
            innen = re.sub(r"^\s*(?:[;,]|und|sowie)\s*", "", innen)
            innen = re.sub(r"\s*(?:[;,]|und|sowie)\s*$", "", innen).strip()
            return (" (" + innen + ")") if innen else ""

        return _paren.sub(_ersetze, text)
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return text


_NAME_VOR_SEITE = re.compile(r"([^\s(\[\],;]{1,240})$")


_WERKZEUGMARKE = re.compile(
    r"^[ \t]*\[\s*Tool\s*:[^\]\n]{1,60}\]\s*$", re.M)


def _werkzeugmarken_entfernen(text):
    """Zeilen wie "[Tool: seiten_lesen]" aus der Antwort nehmen.

    Entfernt wird nur eine Zeile, die AUSSCHLIESSLICH aus der Marke
      besteht. Steht sie mitten in einem Satz, bleibt sie stehen - dann ist
      sie Teil einer Aussage, und stillschweigend Text aus einer Antwort zu
      schneiden waere schlimmer als eine haessliche Zeile.
    """
    if not text or "[Tool" not in text:
        return text
    return re.sub(r"\n{3,}", "\n\n", _WERKZEUGMARKE.sub("", text)).strip()


def _beleg_weg(grund, name):
    """Warum ist aus diesem Beleg KEIN Link geworden?

    Gibt KEINEN Dokumentnamen aus, nur Laenge und Ja/Nein.
    """
    try:
        print("[Beleg-weg] %s (Name %d Zeichen, Abdruck bekannt: %s)"
              % (grund, len(name or ""),
                 "ja" if schluessel.abdruck_finden(name or "", PDFS_ABDRUCK)
                 else "nein"), file=sys.stderr, flush=True)
    except Exception:
        pass


def mit_verweisen(text, pruefungen=None, quellen=None, im_bereich=None):
    """Fundstellen in anklickbare Verweise auf die Fundstellen-Ansicht.

    AnythingLLM stellt Markdown dar. Der Verweis fuehrt nicht auf das nackte
    PDF, sondern auf eine Seite, die genau die belegte Stelle gelb markiert
    zeigt - das ist der Unterschied zwischen "irgendwo auf Seite 13" und
    "genau hier".
    """
    pruefungen = pruefungen or []

    # Rueckwaerts suchen statt den Namen raten: An jeder Fundstelle
    # ", Seite N" wird geprueft, welcher der wirklich vorhandenen
    # Dokumentnamen unmittelbar davorsteht. Das alte Zeichenmuster
    # ([A-Za-z0-9...]+) kannte weder Leerzeichen noch eckige Klammern -
    # aus "[Ehr06] Faserverbundkunststoffe_..._Eigenschaften, Seite 65"
    # blieb "Eigenschaften", das in keinem Bestand steht. Kein Link, kein
    # Hinweis, warum. Der laengste Treffer gewinnt, damit ein kurzer Name
    # keinen laengeren zerschneidet.
    ergebnis = []
    bis = 0
    verlinkt = [(t.start(), t.end())
                for t in re.finditer(r"\[[^\]\n]*\]\([^)\n]*\)", text)]

    for m in re.finditer(r",\s*(?:Seite|S\.)\s*(\d+)(?:-\d+)?", text):
        if any(a <= m.start() < b for a, b in verlinkt):
            continue
        davor = text[:m.start()]
        name, spanne = None, 0
        # Erkannt wird der ABDRUCK, nicht der ganze Name. Mit dem
        #   Pfad-Schluessel muesste das Modell sonst 137 Zeichen woertlich
        #   abschreiben - und bei jedem Vertipper waere der Beleg weg, ohne
        #   Meldung. Gemessen an vier realistischen Abweichungen (Endung
        #   weggelassen, '--' zu '-' gezogen, klein geschrieben, .md statt
        #   .pdf): alle vier scheitern am reinen Namensvergleich, der
        #   Abdruck traegt sie.
        wort = _NAME_VOR_SEITE.search(davor)
        if wort:
            treffer = schluessel.abdruck_finden(wort.group(1), PDFS_ABDRUCK)
            if treffer:
                name = PDFS_ABDRUCK[treffer]
                spanne = len(wort.group(1))
        if name is None:
            # UEBERGANGSSTUETZE fuer Dokumente aus der Zeit vor dem Umbau.
            #   Sie kann das falsche gleichnamige Dokument treffen - genau
            #   die Fehlerklasse, die dieser Umbau beseitigt. Deshalb steht
            #   sie HINTER dem Abdruck und wird gezaehlt.
            for kandidat in PDFS:
                if davor.endswith(kandidat) and (name is None
                                                 or len(kandidat) > len(name)):
                    name = kandidat
            if name:
                spanne = len(name)
                _ALTWEG_BELEG[0] += 1
        # Beide Seiten auf Schluessel bringen: `name` ist jetzt ein
        #   Schluessel, die Quellen tragen den Titel aus AnythingLLM.
        #   Unveraendert waere die Bedingung IMMER wahr und jeder Beleg
        #   fiele weg - lautlos.
        hinweis = ""
        _ktx = text[max(0, m.start() - 260):m.start()]
        # Erst FESTSTELLEN, dann urteilen. Ein 'elif' direkt an dieser
        #   Bedingung haette die Halluzinations-Pruefung fuer GELESENE
        #   Dokumente stillgelegt - der haeufigste Fall waere ungeprueft
        #   durchgelaufen, ohne dass irgendetwas rot geworden waere.
        # ZUERST die Bereichsgrenze, UNABHAENGIG von `quellen`.
        #   Erster Entwurf haengte sie an `_ungelesen`, und das wurde nur
        #   gesetzt, wenn `quellen is not None`. Ein Aufruf ohne Quellenliste
        #   umging die Grenze damit vollstaendig - der Kommentar daneben
        #   behauptete "wird GESPERRT", und fuer den Standardaufruf stimmte
        #   das nicht. Produktiv war es nicht erreichbar (alle drei
        #   Aufrufstellen geben ein Set mit), aber eine Sperre, die von einem
        #   ANDEREN Wert abhaengt als dem, den sie prueft, ist keine Sperre.
        if name and im_bereich is not None and not im_bereich(name):
            _beleg_weg("fremder Bereich", name)
            name = None
        _ungelesen = False
        if name and quellen is not None:
            _ungelesen = name not in {_pdf_schluessel(q) for q in quellen}
        if name and _ungelesen and im_bereich is None:
            _beleg_weg("kein Bereichswaechter", name)
            name = None
            _ungelesen = False
        if name and _ungelesen:
            _urteil = _aussage_gedeckt(name, _ktx)
            hinweis = {
                "ja": " \u2014 im Dokument nachgeschlagen",
                "nein": " \u2014 Aussage im Dokument nicht gefunden, bitte "
                        "selbst prüfen",
            }.get(_urteil,
                  " \u2014 Dokument nicht durchsuchbar (z. B. Scan), "
                  "bitte selbst prüfen")
        elif name and not _dok_hat_aussage(name, _ktx):
            _beleg_weg("Aussage nicht gedeckt", name)
            name = None   # Dok deckt die Aussage nicht -> Modell halluziniert
        if not name:
            _wort = wort.group(1) if wort else ""
            _beleg_weg("kein Dokument aufgeloest", _wort)
        if not name or m.start() - spanne < bis:
            continue
        geschrieben = text[m.start() - spanne:m.start()]
        ergebnis.append(text[bis:m.start() - spanne])
        # Kontext = der Fliesstext dieses Belegs (vom Ende des vorigen Links
        # bis hierher). Enthaelt das Zitat, das das Modell direkt vor die
        # Seitenangabe geschrieben hat - so lassen sich mehrere Zitate auf
        # derselben Seite dem richtigen Link zuordnen.
        zitat = _zitat_zu(pruefungen, name, m.group(1), text[bis:m.start()])
        ziel = "/stelle?dok=%s&seite=%s" % (quote(name), m.group(1))
        if zitat:
            ziel += "&zitat=" + quote(zitat[:400])
        beschriftung = geschrieben
        try:
            import bestand as _bst          # wie an den drei anderen Stellen
            _lesbar = _bst._anzeige(name)
        except Exception:
            _lesbar = None
        if _lesbar and _lesbar != name:
            beschriftung = _lesbar
        sichtbar = (beschriftung + m.group(0)).replace("[", "\\[").replace("]", "\\]")
        ergebnis.append("[%s](%s)" % (sichtbar, ziel))
        if hinweis:
            ergebnis.append(hinweis)
        bis = m.end()
    ergebnis.append(text[bis:])
    return "".join(ergebnis)


def marken_verlinken(text, pruefungen):
    """Die Fussnotenmarken [1], [2] ... im Fliesstext anklickbar machen.

    Die Belegliste unten fuehrt schon ins Original. Wer aber mitten im
    Satz "(Quelle: Tabelle 2.1, Seite 62) [4]" liest, will nicht erst
    nach unten scrollen. Die Marke kennt ihre Pruefung, die Pruefung
    kennt Dokument und Seite - mehr braucht es nicht.
    """
    if not pruefungen:
        return text
    # Nur oberhalb der Belegliste. Darunter stehen dieselben Marken als
    # Ueberschriften, die bereits verlinkt sind.
    schnitt = text.find("**Belege**")
    if schnitt < 0:
        schnitt = len(text)
    kopf, schwanz = text[:schnitt], text[schnitt:]

    def ersetze(m):
        try:
            i = int(m.group(1))
        except ValueError:
            return m.group(0)
        if not 1 <= i <= len(pruefungen):
            return m.group(0)
        p = pruefungen[i - 1]
        orte = p.get("orte")
        if not orte:
            if not p.get("doku"):
                return m.group(0)
            orte = [(p["doku"], p.get("seiten"))]
        name, seiten = orte[0]
        if name.endswith(".md"):
            name = name[:-3]
        name = _pdf_schluessel(name) or name
        if name not in PDFS or not seiten:
            return m.group(0)
        ziel = "/stelle?dok=%s&seite=%s" % (quote(name), seiten[0])
        zitat = p.get("original", "")
        if zitat:
            ziel += "&zitat=" + quote(zitat[:400])
        return "[\\[%d\\]](%s)" % (i, ziel)

    return re.sub(r"\[(\d{1,2})\]", ersetze, kopf) + schwanz



# Ein bereits gesetzter Link - dort darf nicht noch einmal hineingegriffen
# werden, sonst entsteht "[[Name](a)](b)".
# Der Linktext kann GESCHUETZTE Klammern enthalten: marken_verlinken
#   macht aus der Fussnotenmarke [1] den Linktext "\\[1\\]". Ein Muster
#   mit [^\]]* zerbricht daran - der Bereich gilt als ungeschuetzt, und
#   nennungen_verlinken ersetzte den Dokumentnamen MITTEN IN DER ADRESSE:
#       /stelle?dok=[*S-00-000*](/pdf/S-00-000)&seite=8&zitat=…
#   Im Browser: "Dieses Dokument liegt nicht vor."
_SCHON_LINK = re.compile(r"\[(?:[^\[\]\\]|\\.)*\]\([^)]*\)")


def _wortartig(name):
    """Ist der Name ein gewoehnliches Wort statt einer Arbeitskennung?

    Kennungen tragen Ziffern: DS-00-000, DVS 2290, richtlinie-dvs-2213-1.
    Ein Name ganz ohne Ziffer, aus hoechstens zwei Woertern, ist im
    Zweifel ein Wort der Fachsprache - "Reparatur", "Versagensarten",
    "Sicht- und Masskontrolle".
    """
    if any(c.isdigit() for c in name):
        return False
    return len(name.replace("-", " ").replace("_", " ").split()) <= 3


# Das Zeichen VOR einer nur genannten (ungeprueften) Quellenangabe.
#   Ein Symbol, das die Fusszeile erklaert -
#   nicht mehr bloss Kursivschrift. Ein Zeichen ohne Markdown-Sonderrolle
#   und mit geschuetztem Leerzeichen, damit es am Namen klebt.
#   Wird die Fusszeile geaendert, muss das Zeichen dort dasselbe sein.
# NUR-GENANNTE DOKUMENTE VERLINKEN - Standard: AUS.
#   Grund: Das Modell nennt Dokumente ohne woertliches Zitat ("laut
#   DS-00-000, Seite 96") - die Seitenzahl ist GERATEN.
#   Gemessen: die genannte Seite traegt die Aussage zu 29 %, andere
#   Seiten zu 43 %. Frei erfunden. Regel: keine geratenen
#   Sachen. Eine Seitenzahl erscheint NUR, wenn ein woertliches Zitat
#   sie belegt (mit_verweisen, mit Sprung und Gelbmarkierung). Alles
#   andere wird NICHT verlinkt - ein klickbarer Verweis ohne gepruefte
#   Fundstelle sieht aus wie ein Beleg und ist keiner.
#   REVERSIBEL: True legt es wieder an. Die GEPRUEFTEN Belege sind
#     davon voellig unberuehrt.
NENNUNGEN_VERLINKEN = True   # wieder an - jetzt VERIFIZIERTE Seite
NENNUNG_MARKER = "° "     # ° + geschuetztes Leerzeichen


def nennungen_verlinken(text, quellen=None):
    """Dokumentnamen, die nur genannt sind, zum Original verlinken.

    Standardmaessig AUS (NENNUNGEN_VERLINKEN = False): Nennungen ohne
      gepruefte Fundstelle werden nicht verlinkt, damit sie nicht wie ein
      Beleg aussehen. Siehe Begruendung an der Konstante oben.

    Verlinkt wird, was die Belegpruefung bestaetigt hat - das sind die
    blauen Verweise mit Seitenzahl. Daneben nennt das Modell haeufig
    weitere Dokumente in seiner Begruendung, ohne sie zu zitieren. Die
    waren bisher gar nicht erreichbar.

    Sie bekommen jetzt einen Link auf das Original - aber KURSIV und ohne
    Seite, damit der Unterschied sichtbar bleibt. Eine Nennung ist keine
    gepruefte Fundstelle: In einem Fall fuehrte eine davon
    in ein Literaturverzeichnis, nicht zum Inhalt.
    """
    if not NENNUNGEN_VERLINKEN:
        return text, 0
    if not PDFS:
        return text, 0
    # Bereiche, die schon ein Link sind, werden ausgespart.
    tabu = [(m.start(), m.end()) for m in _SCHON_LINK.finditer(text)]

    def geschuetzt(a, e):
        return any(a >= s and e <= t for s, t in tabu)

    # Laengste Namen zuerst, damit ein kurzer keinen langen zerschneidet.
    #
    # Dazu die KURZFORMEN: Die Arbeit heisst "S-00-000.x", das Modell (und
    # die Arbeit selbst) schreibt "S-00-000". Ohne diese Zuordnung bleibt
    # jede solche Nennung unverlinkt - Beispiel: DS-00-000 blau
    # verlinkt, S-00-000 nicht.
    #
    # NUR WENN EINDEUTIG. Gaebe es "S-00-000.x" und "S-00-000.y", waere
    #   die Kurzform mehrdeutig; dann bleibt sie unverlinkt. Lieber kein
    #   Link als einer, der auf die falsche Arbeit fuehrt.
    kurzformen = {}
    for voll in PDFS:
        kurz = voll.rsplit(".", 1)[0]
        if kurz != voll and len(kurz) >= 4 and kurz not in PDFS:
            kurzformen.setdefault(kurz, []).append(voll)
    eindeutig = {k: v[0] for k, v in kurzformen.items() if len(v) == 1}
    # Dazu die TITELFORMEN. Das Modell sieht nicht den Dateinamen,
    #   sondern den Titel aus der Ablage - und laesst ein fuehrendes
    #   Klammer-Kuerzel weg. Gemessen: 6 von 10 Belegen blieben
    #   deshalb unverlinkt. Verlinkt wird trotzdem auf den DATEINAMEN,
    #   so wie vorgegeben.
    for anzeige, stamm in titelnamen().items():
        # NICHT "stamm in PDFS" pruefen. Die Ablage bereinigt den Namen
        #   ("HW14-Handbuch-..."), die Datei auf der Platte heisst aber
        #   "[HW14] Handbuch ....pdf". Ein direkter Vergleich findet nichts
        #   und meldet faelschlich "kein PDF vorhanden" - so wurden
        #   faelschlich 41 Dokumente fuer originallos gehalten.
        #   _pdf_schluessel() vergleicht ueber die Grundform (alle
        #   Sonderzeichen weg) und trifft deshalb jede Schreibweise.
        echt = _pdf_schluessel(stamm) or _pdf_schluessel(anzeige)
        if echt and anzeige not in PDFS and anzeige not in eindeutig:
            eindeutig[anzeige] = echt
    namen = sorted(set(PDFS) | set(eindeutig), key=len, reverse=True)
    stellen = []
    belegt = []
    for name in namen:
        if len(name) < 4:
            continue
        gesucht = r"[\s\-_]+".join(
            re.escape(t) for t in re.split(r"[\s\-_]+", name) if t)
        # ".md" gehoert zum Dateinamen, nicht zur Aussage. Ohne es endet der
        # Link vor dem Punkt und ".md, S. 10" steht unverlinkt daneben -
        # es sieht aus wie ein zerbrochener Link.
        # ", S. 10" wird mitgenommen, damit der Klick dort landet.
        # Auch ".x" mitnehmen, nicht nur ".md". Im Prompt stand als
        #   Beispiel "(S-00-000.x, S. 10)" - das Modell schreibt das .x ab
        #   und haengt es an JEDEN Namen. Der Link endete davor, und
        #   ".x, S. 59" stand unverlinkt daneben: sieht aus wie ein
        #   zerbrochener Link. Dasselbe Problem trat zuvor schon mit
        #   ".md" auf.
        muster = (r"(?<![\w-])" + gesucht + r"(?P<md>\.(?:md|x|pdf))?"
                  r"(?P<seite>,\s*S(?:eite)?\.?\s*(?P<nr>\d{1,4}))?(?![\w-])")
        for m in re.finditer(muster, text):
            a, e = m.start(), m.end()
            if geschuetzt(a, e) or any(a < t and e > s for s, t in belegt):
                continue
            # ", Seite N" ausgeschrieben schreibt UNSERE Pruefung - dort
            # steht schon ein geprueftes Zitat, das unangetastet bleibt.
            if re.match(r",\s*Seite\s*\d", text[e:e + 12]):
                continue
            # Ein Dokumentname, der ein gewoehnliches Wort ist, wird nur
            #   verlinkt, wenn er WIE EINE QUELLE auftritt - also mit
            #   Seitenangabe. Im Bestand gibt es "Reparatur.pdf"; ohne diese
            #   Regel wurde jedes Vorkommen des Wortes "Reparatur" zum Link.
            #   Ein fehlender Link kostet einen Klick, ein
            #   falscher behauptet einen Beleg, den es nicht gibt.
            if _wortartig(name) and not m.group("nr"):
                continue
            _nm = eindeutig.get(name, name)
            # Nur verlinken, wenn das Dokument WIRKLICH unter den
            #   gefundenen Quellen war - sonst hat das Modell den Namen
            #   halluziniert (M-00-000 = Plasma, nie abgerufen).
            if quellen is not None and _nm not in quellen and name not in quellen:
                continue
            _kontext = text[max(0, a - 250):a]
            # VERIFIZIEREN statt der genannten Seite blind trauen - aber
            #   die Modell-Seite MITGEBEN: Nennt das Modell eine Seite, hat
            #   es oft die Seitenmarke seiner Fundstelle gesehen. Vorher
            #   wurde eine RICHTIGE 43 zu einer falschen 42 "korrigiert",
            #   weil eine fruehere Seite zufaellig aehnliche Woerter trug.
            #   Ersetzt wird die Modell-Seite nur noch, wenn die Aussage
            #   dort NICHT wiederzufinden ist.
            _modellseite = None
            if m.group("nr"):
                try:
                    _modellseite = int(m.group("nr"))
                except (TypeError, ValueError):
                    _modellseite = None
            _seite = _verifizierte_seite(_nm, _kontext,
                                         bevorzugt=_modellseite)
            # Die Aussage direkt vor dem Namen - fuer Zahlenregel und Fundstelle.
            _satz = re.sub(r"^(?:[-*•]|\d{1,2}[.)])\s+", "",
                           fadenfrage._satz_davor(text, a))
            if _seite is not None:
                try:
                    _sts = _seitentexte_von(_nm)[1] or []
                    if not _zahlen_auf_seite(_noetige_zahlen(_nm, _satz), _sts, _seite):
                        _seite = _seite_mit_zahlen(_nm, _kontext, _satz, _sts)
                except Exception:
                    _seite = None
            if _seite is None:
                # Dokument enthaelt die Aussage nicht auf einer klaren Seite
                # -> gar kein Link, lieber schweigen als falsch belegen.
                continue
            stellen.append((a, e, _nm, _seite, _kontext, _satz))
            belegt.append((a, e))

    if not stellen:
        return text, 0
    stellen.sort()
    raus, bis = [], 0
    for a, e, name, seite, kontext, satz in stellen:
        raus.append(text[bis:a])
        try:
            _zeige = _anzeigename(name) or name
        except Exception:
            _zeige = name
        sicher = _zeige.replace("[", "\\[").replace("]", "\\]")
        try:
            _st = (_seitentexte_von(name)[1] or [])[seite - 1]
        except Exception:
            _st = ""
        _stelle = fadenfrage.fundstelle(satz, _st)
        ziel = "/stelle?dok=%s&seite=%s%s" % (
            quote(name), seite, ("&zitat=" + quote(_stelle, safe="")) if _stelle else "")
        # SICHTBARE KENNZEICHNUNG: Der
        #   Unterschied geprueft/genannt lag bisher NUR in der Kursivschrift
        #   und "S." statt "Seite" - das war im Text kaum zu erkennen.
        #   Jetzt steht ein Symbol IM Verweis, das
        #   die Fusszeile erklaert. Kursiv bleibt zusaetzlich.
        #   MARKER als Konstante, damit das Zeichen mit einer Aenderung
        #     tauschbar ist, falls es im Browser nicht auffaellt.
        # VERIFIZIERT: Die Seite ist nachgeschlagen (hoechste
        #   Wortdeckung), nicht geraten - deshalb ein normaler Verweis mit
        #   Seitenzahl, kein °-Marker, keine Kursivschrift.
        raus.append("[%s, Seite\u00a0%s](%s)" % (sicher, seite, ziel))
        bis = e
    raus.append(text[bis:])
    return "".join(raus), len(stellen)



def _seite_glaubhaft(name, nr):
    """Ist die vom Modell behauptete Seitenzahl ueberhaupt moeglich?

    Die Zahl kommt UNGEPRUEFT aus dem Antworttext. Weiss das Modell
      keine Seite, schreibt es gern "S. 1" - und Seite 1 ist bei jeder
      Arbeit das DECKBLATT. Ein Verweis darauf sieht aus wie ein Beleg und
      fuehrt aufs Titelblatt - das tritt immer wieder auf,
      auch in anderen Chats.

    Rueckgabe: die Zahl, oder None. Dann wird die ARBEIT verlinkt, nicht
    die Seite.
    """
    if not nr:
        return None
    try:
        zahl = int(nr)
    except (TypeError, ValueError):
        return None
    if zahl < 1:
        return None
    seiten = 0
    try:
        # seitenzahl() will den NAMEN, nicht den Pfad. Bei Uebergabe
        #   des Pfades liefert sie still 0, und die Pruefung "Seite groesser
        #   als die Arbeit" griff nie.
        schluessel = _pdf_schluessel(name)
        if schluessel:
            seiten = pdfstelle.seitenzahl(schluessel) or 0
    except Exception:
        seiten = 0
    if zahl == 1 and (seiten == 0 or seiten > 3):
        return None
    if seiten and zahl > seiten:
        return None
    return nr


# Generische lange Woerter, die KEIN Fachbegriff sind. Gemessen:
# ohne diese Liste teilte die Plasma-Arbeit M-00-000 mit einer Heisskanal-
# Frage nur "innerhalb, zwischen, thermische, unterschieden" - lauter Fueller -
# und wurde faelschlich verlinkt. Mit Liste bleibt nur der Fachbegriff-Kern.
_FUELLWOERTER = {
    "innerhalb", "zwischen", "unterschieden", "unterschied", "unterschiede",
    "unterschiedliche", "unterschiedlichen", "unterschiedlicher", "verschiedene",
    "verschiedenen", "verschieden", "verschiedener", "beispielsweise",
    "insbesondere", "allerdings", "hinsichtlich", "entsprechend", "entsprechende",
    "entsprechenden", "gegenueber", "gegenüber", "weiterhin", "ausserdem",
    "außerdem", "waehrend", "während", "wodurch", "worden", "werden", "wurde",
    "wurden", "welche", "welcher", "welches", "dadurch", "deshalb", "deswegen",
    "jeweils", "mehrere", "mehreren", "saemtliche", "sämtliche", "gesamten",
    "gesamte", "allgemeine", "allgemeinen", "allgemein", "wesentliche",
    "wesentlichen", "wesentlich", "folgenden", "folgende", "folgender", "sowohl",
    "naemlich", "nämlich", "sondern", "entweder", "thermische", "thermischen",
    "thermisch", "moeglich", "möglich", "moegliche", "mögliche", "moeglichen",
    "möglichen", "ermoeglicht", "ermöglicht", "ermoeglichen", "ermöglichen",
    "verwendet", "verwendung", "dargestellt", "betrachtet", "betrachtung",
    "zusaetzliche", "zusätzliche", "zusaetzlich", "zusätzlich", "besonders",
    "bezueglich", "bezüglich", "aufgrund", "entstehen", "entsteht", "erforderlich",
    "geschlossenen", "geschlossene", "offenen", "wurden", "koennen", "können",
    "sollte", "sollten", "muessen", "müssen", "verwendeten", "verwendeter",
    "grundsaetzlich", "grundsätzlich", "typischerweise", "beziehungsweise",
    "vergleich", "vergleichen", "gegenuebergestellt", "gegenübergestellt",
}

_KENNUNG_KLAMMER = re.compile(r"[A-Z]{1,4}-\d{2}-\d{3}")


def _fuss_id(d):
    """Woran der Fuss ein Dokument erkennt: am Abdruck, sonst am gesaeuberten Titel."""
    return (schluessel.abdruck_finden(schluessel.ohne_uuid(d), PDFS_ABDRUCK)
            or assistent._titel_saubern(str(d)).lower())


def _ist_bestandsantwort(text, bestand_text):
    """Ist die Antwort im Kern die Bestandsliste des Werkzeugs? Kopfzeile oder
    einzelne zitierte Zeilen in einer Fachantwort reichen nicht."""
    if not (text or "").strip() or not (bestand_text or "").strip():
        return False
    if text.strip() == bestand_text.strip():
        return True
    trenner = re.compile(r"^\|[\s|:-]*$")
    roh = [z.strip() for z in bestand_text.splitlines()]
    daten = [z for i, z in enumerate(roh) if z.startswith("|") and not trenner.match(z)
             and not (i + 1 < len(roh) and trenner.match(roh[i + 1]))]
    if not daten:
        return False
    da = [z for z in daten if z in text]
    if len(da) < min(2, len(daten)) or 2 * len(da) < len(daten):
        return False
    # Seitenbelege ausserhalb der Liste verraten eine Fachantwort.
    rest = "\n".join(z for z in text.splitlines() if z.strip() not in roh)
    return not (assistent._KLAMMERBELEG.search(rest) or "/stelle?" in rest)


WAECHTER_ANFANG = ("\n\n(Darueber steht nur der Anfang des Dokuments, keine Fundstelle zur Frage; ob der Rest etwas "
                   "dazu enthaelt, ist offen. Uebernimm nur, was dort steht.)")


def _nennt_bestandsdokument(text, namen):
    from urllib.parse import unquote
    try:
        return gespraechsmodus._genanntes_dokument(
            unquote(text or ""), [assistent._titel_saubern(n) for n in namen or []]) is not None
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return False


def _fuss_warnungen(reihe, genannt, hoechstens=3, titel_von=None):
    """Die Dokumentwarnungen fuer den Fuss ("Gueltigkeit abgelaufen", ...).

    Auch fuer Dokumente, deren Aussage nicht belegt ist - je Abdruck einmal,
    hoechstens drei. Mit titel_von steht der Titel davor ("Titel: Warnung").
    """
    aus, gesehen = [], set()
    for d in list(reihe or []) + list(genannt or []):
        i = _fuss_id(d)
        if i in gesehen:
            continue
        gesehen.add(i)
        w = dokument_warnung(d)
        if w and titel_von is not None:
            w = "%s: %s" % (titel_von(d), w)
        if w and w not in aus:
            aus.append(w)
        if len(aus) >= hoechstens:
            break
    return aus


def _kurznamen_im_faden(je_name, titel, ids, bekannt, vergeben=()):
    if not je_name:
        return je_name
    besetzt = {v.lower() for v in vergeben or () if v}
    belegt, faden_name = {}, {}
    for k, _t, i in bekannt or []:
        belegt.setdefault(k.lower(), i)
        faden_name.setdefault(i, k)
    je_id = {}
    for n in je_name:                                   # 1. bekannte Dokumente: derselbe Name wie zuvor
        i = ids.get(n)
        if i in faden_name and i not in je_id and faden_name[i].lower() not in besetzt:
            je_id[i] = faden_name[i]

    def frei(name, i):
        x = name.lower()
        return belegt.get(x, i) == i and x not in besetzt and all(v.lower() != x for d, v in je_id.items() if d != i)
    for n in je_name:                                   # 2. neue Dokumente in der Reihenfolge der Antwort
        i = ids.get(n)
        if i in je_id:
            continue
        kand = je_name[n]
        if not frei(kand, i):
            basis, z = re.sub(r"\s\(\d{1,2}\)$", "", kand), 2
            kand = "%s (%d)" % (basis, z)
            while not frei(kand, i):
                z += 1
                kand = "%s (%d)" % (basis, z)
        je_id[i] = kand
    return {n: je_id[ids.get(n)] for n in je_name}


def _kurznamen_waehlen(text, sichtbar, titel_von, bekannt=None):
    """({sichtbarer Name: Kurzname}, {Dokument: Kurzname}) fuer die Belege.
    """
    namen = fadenfrage.zitierte_namen(text, sichtbar)

    def _deckblatt_anders(d):
        try:
            return bool(deckblatt_teil(d))
        except Exception:
            return False
    lang_bleibt = [n for n in namen if _deckblatt_anders(sichtbar[n])]
    namen = [n for n in namen if n not in lang_bleibt]
    doks = []
    for n in namen:
        if _fuss_id(sichtbar[n]) not in [_fuss_id(d) for d in doks]:
            doks.append(sichtbar[n])
    if not doks:
        return {}, {}
    try:
        import bestand as _bst
        _angaben = _bst.angaben
    except Exception:
        _angaben = lambda d: None          # noqa: E731
    stoff = []
    for d in doks:
        e = _angaben(d) or {}
        stoff.append((titel_von(d), e.get("titel") or "", e.get("kategorie") or ""))
    # Ein Name, der in einer anderen Klammer sichtbar bleibt, ist vergeben.
    vergeben = [n for n in sichtbar if (n not in namen and n in (text or "")) or n in lang_bleibt]
    kurz = fadenfrage.kurznamen(stoff, vergeben=vergeben)
    alle = [k.lower() for k in kurz] + sorted({v.lower() for v in vergeben})
    if len(set(alle)) != len(alle):
        return {}, {}
    je_dok = dict(zip([_fuss_id(d) for d in doks], kurz))
    je_name = {n: je_dok[_fuss_id(sichtbar[n])] for n in namen if _fuss_id(sichtbar[n]) in je_dok}
    if bekannt:
        je_name = _kurznamen_im_faden(je_name, {n: titel_von(sichtbar[n]) for n in je_name},
                                      {n: _fuss_id(sichtbar[n]) for n in je_name}, bekannt, vergeben)
        je_dok = {_fuss_id(sichtbar[n]): k for n, k in je_name.items()}
    return je_name, je_dok


def _kurz_mit_rueckweg(text, kurz, titel):
    """(Text, Legende) mit kurzen Belegen - nur wenn der Rueckbau ueber die
    Legende genau den langen Text ergibt; sonst (Text, "")."""
    if not kurz:
        return text, ""
    if fadenfrage._offener_zaun((text or "").split("\n")):
        # Ein offener Codeblock schluckte die Legende - dann sichtbar. Lieber lang (H1).
        return text, ""
    k = fadenfrage.kurz_beschriften(text, kurz, titel)
    legende = fadenfrage.legende_zeilen(
        sorted({(kurz[n], titel.get(n) or n) for n in kurz if kurz[n]}, key=lambda x: x[0].lower()))
    if k != text and legende and fadenfrage.lang_beschriften(k + "\n\n" + legende) == text + "\n\n" + legende:
        return k, legende
    return text, ""


def _kurz_titel(kurz, sichtbar, doks, titel_von):
    """{sichtbarer Name: Titel, wie ihn die Legende nennt} fuer die gekuerzten Namen."""
    je_id = {_fuss_id(d): titel_von(d) for d in doks}
    return {n: je_id[_fuss_id(sichtbar[n])] for n in kurz if _fuss_id(sichtbar[n]) in je_id}


def _antwort_auszug(antwort, zeichen=500):
    """Antwort in einer Zeile, gekuerzt - mit vollen Titeln, denn die Legende faellt beim Schneiden weg."""
    try:
        antwort = fadenfrage.ohne_legende(fadenfrage.lang_beschriften(antwort or ""))
    except Exception:
        traceback.print_exc(file=sys.stderr)
    return re.sub(r"\s+", " ", antwort or "")[:zeichen]


def _belegverzeichnis(namen):
    """Zwei Verzeichnisse fuer die Belegklammern EINES Arbeitsbereichs.

    nach_titel   - gesaeuberter Titel (klein) -> roher Name
    nach_abdruck - Abdruck -> roher Name

    Nur Dokumente dieses Arbeitsbereichs. Ein Abdruck, den es zwar
      gibt, dessen Dokument hier aber nicht liegt, darf keinen Beleg
      erzeugen - sonst belegt die Anlage eine Aussage mit der Akte eines
      fremden Kunden. Deshalb wird gegen DIESES Verzeichnis geprueft und
      nicht gegen den Gesamtindex.

    Der Name im Arbeitsbereich ist NICHT der Schluessel: AnythingLLM
      zieht das doppelte Trennzeichen zu einem zusammen. Der Abdruck
      uebersteht das, der lesbare Teil nicht - genau dafuer gibt es ihn.
    """
    nach_titel, nach_abdruck, lesbar = {}, {}, {}
    for roh in (namen or []):
        nach_titel[assistent._titel_saubern(roh).strip().lower()] = roh
        a = schluessel.abdruck_finden(schluessel.ohne_uuid(roh), PDFS_ABDRUCK)
        if a:
            nach_abdruck.setdefault(a, roh)
        lesbar[roh] = _anzeigename(roh)
    # Mehrdeutige Anzeigenamen kommen NICHT vor. Zwei verschiedene
    #   Pfade koennen denselben lesbaren Titel ergeben ("Angebot 2024/x"
    #   und "Angebot/2024 x") - dann zeigte ein Sprung auf das falsche
    #   Dokument, und das ist genau die Kollisionsklasse, die dieser Umbau
    #   beseitigt. In dem Fall bleibt der volle Name stehen: laenger, aber
    #   eindeutig.
    haeufig = {}
    for t in lesbar.values():
        haeufig[t] = haeufig.get(t, 0) + 1
    for roh, t in list(lesbar.items()):
        if haeufig[t] > 1:
            lesbar[roh] = assistent._titel_saubern(roh)
    return nach_titel, nach_abdruck, lesbar


def _lesbarer_klammertitel(abdruck, roh):
    """Was in der Klammer STEHT - kurz und fuer Menschen lesbar.

    Der Anzeigetitel wird aus dem SCHLUESSEL gebildet, nicht aus dem Namen
    im Arbeitsbereich: Nur der Schluessel traegt das doppelte Trennzeichen,
    an dem der Abdruck abgeschnitten wird.
    """
    voll = PDFS_ABDRUCK.get(abdruck) if abdruck else None
    try:
        import bestand as _bst
        return _bst._anzeige(voll or roh)
    except Exception:
        return assistent._titel_saubern(roh)


def _flach_titel(t):
    """Vergleichsform eines Anzeigetitels.
    """
    return re.sub(r"[^a-z0-9]", "",
                  schluessel._bereinigen(str(t or "")).lower())


def _anzeigename(dok):
    """Der Titel, der in der Antwort STEHT - EINE Quelle fuer alle Stellen.
    """
    a = schluessel.abdruck_finden(schluessel.ohne_uuid(dok), PDFS_ABDRUCK)
    return _lesbarer_klammertitel(a, dok)


_DECKBLATT_VERMERK = fusszeile.DECKBLATT_VERMERK
_DECKBLATT_NAMEN = {"schluessel": None, "namen": {}}
_URLTEIL = re.compile(r"\]\([^)\s]*\)|/(?:stelle|pdf|abbildung|kurz)\?[^\s)\]]*")


def deckblatt_teil(name):
    """Der Teil laut Katalog-Deckblatt, wenn der Dateiname DERSELBEN Norm einen
    anderen Teil traegt - sonst None. Auch None, wenn der Name keinen oder
    mehrere Teile nennt oder das Deckblatt keinen, mehrere oder den einer
    anderen Norm (dieselbe Quelle wie _nach_normteil: der Katalogtitel)."""
    sauber = assistent._titel_saubern(str(name or "")).replace("_", " ")
    im_namen = {(m.group(1), m.group(2)) for m in assistent._NORMTEIL.finditer(sauber)}
    if len(im_namen) != 1:
        return None
    nummer, teil = im_namen.pop()
    try:
        import bestand as _b
        titel = (_b.angaben(name) or {}).get("titel") or ""
    except Exception:
        return None
    laut = {t.lstrip("0") for t in re.findall(r"(?<!\d)%s\s*[\-–]\s*(\d{1,2})(?!\d)" % re.escape(nummer), titel)}
    if len(laut) != 1:
        return None
    laut = laut.pop()
    return laut if laut != teil.lstrip("0") else None


def _deckblatt_namen():
    """{angezeigter Name: (Teil laut Deckblatt, Dokument)} der bekannten
    Dokumente mit Widerspruch - beide Namensformen eines Dokuments tragen
    dasselbe Dokument. Neu gerechnet, wenn Dokumentindex oder Katalog wechseln."""
    try:
        import bestand as _b
        katalog = _b.laden()
    except Exception:
        katalog = None
    schl = (id(PDFS_ABDRUCK), len(PDFS_ABDRUCK), id(katalog))
    if _DECKBLATT_NAMEN["schluessel"] == schl:
        return _DECKBLATT_NAMEN["namen"]
    namen = {}
    for voll in set(PDFS_ABDRUCK.values()):
        if not assistent._NORMTEIL.search(str(voll).replace("_", " ")):
            continue
        teil = deckblatt_teil(voll)
        if teil:
            for n in (_anzeigename(voll), assistent._titel_saubern(voll)):
                if n:
                    namen[n] = (teil, voll)
    _DECKBLATT_NAMEN.update(schluessel=schl, namen=namen)
    return namen


# Fuss und Legende ("*Quelle: 527-4 = Titel · durchsucht: ...*") - dort steht der Vermerk immer.
_FUSSZEILE = re.compile(r"(?m)^\*(?!\s).*(?:Quelle:|durchsucht:|gelesen:).*$")


def deckblatt_vermerken(text, gesehen=None):
    namen = _deckblatt_namen() if text else {}
    if not namen or not any(n in text for n in namen):
        return text
    gesehen = set() if gesehen is None else gesehen
    gesperrt = [(m.start(), m.end()) for m in _URLTEIL.finditer(text)]
    fuss = [(m.start(), m.end()) for m in _FUSSZEILE.finditer(text)]
    # Nicht im Dateischluessel ("...-1--kuerzel", "...-1.pdf") und nicht in einem laengeren Namen.
    muster = re.compile(r"(?<![\w-])(%s)(?![\w-]|\.[A-Za-z])"
                        % "|".join(re.escape(n) for n in sorted(namen, key=len, reverse=True)))
    stuecke, pos = [], 0
    for m in muster.finditer(text):
        if any(a <= m.start() < b for a, b in gesperrt):
            continue
        teil, dok = namen[m.group(1)]
        v = _DECKBLATT_VERMERK % teil
        im_fuss = any(a <= m.start() < b for a, b in fuss)
        if not text.startswith(v, m.end()) and (im_fuss or dok not in gesehen):
            stuecke += [text[pos:m.end()], v]
            pos = m.end()
        if not im_fuss:
            gesehen.add(dok)
    stuecke.append(text[pos:])
    return "".join(stuecke)


def _quellen_deckblatt(quellen):
    """Die Quellenliste mit Vermerk ("Name.pdf – laut Deckblatt Teil 2 · Seite 10"),
    als Kopie - die gespeicherten Quellen bleiben, wie sie sind."""
    namen = _deckblatt_namen() if quellen else {}
    if not namen:
        return quellen
    aus = []
    for q in quellen:
        titel = q.get("title") if isinstance(q, dict) else None
        if isinstance(titel, str):
            name, trenn, rest = titel.partition(" · Seite ")
            teil = (namen.get(_anzeigename(re.sub(r"\.(?:md|pdf)$", "", name, flags=re.I))) or (None,))[0]
            if teil and not name.endswith(_DECKBLATT_VERMERK % teil):
                q = dict(q, title=name + _DECKBLATT_VERMERK % teil + trenn + rest)
        aus.append(q)
    return aus


def deckblatt_ausgabe(nachricht, gesehen=None):
    """Ein Antwortstueck fuer den Leser: Text und Quellen mit Vermerk, als Kopie.
    `gesehen` wie in deckblatt_vermerken; die Quellenliste traegt ihn immer."""
    if not isinstance(nachricht, dict) or nachricht.get("type") not in ("textResponseChunk", "textResponse"):
        return nachricht
    try:
        neu = dict(nachricht)
        if isinstance(neu.get("textResponse"), str):
            neu["textResponse"] = bankdaten.ausblenden(deckblatt_vermerken(neu["textResponse"], gesehen))
        if isinstance(neu.get("sources"), list):
            neu["sources"] = _quellen_deckblatt(neu["sources"])
        return neu
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return nachricht


def verlauf_deckblatt(daten):
    """Der Verlauf beim Laden: Antworten und ihre Quellen mit Vermerk, die Fragen nicht."""
    for e in (daten.get("history") if isinstance(daten, dict) else None) or []:
        if not isinstance(e, dict) or e.get("role") == "user":
            continue
        try:
            if isinstance(e.get("content"), str):
                e["content"] = bankdaten.ausblenden(deckblatt_vermerken(e["content"]))
            if isinstance(e.get("sources"), list):
                e["sources"] = _quellen_deckblatt(e["sources"])
        except Exception:
            traceback.print_exc(file=sys.stderr)
    return daten


_DOKUMENTLINK_KUERZEL = re.compile(r"\[([A-Za-z0-9]{%d})\]\((/pdf/([A-Za-z0-9]{%d})(?:#[^)\s]*)?)\)"
                                   % (schluessel.ABDRUCK_LAENGE, schluessel.ABDRUCK_LAENGE))


def _dokumentlinks_lesbar(text, nach_abdruck, lesbar=None):
    """[Kuerzel](/pdf/Kuerzel) zeigt den lesbaren Titel statt des Kuerzels.
    Nur Kuerzel dieses Arbeitsbereichs; das Linkziel bleibt."""
    def _titel(m):
        if m.group(1).lower() != m.group(3).lower():
            return m.group(0)
        a = schluessel.abdruck_finden(m.group(1), nach_abdruck)
        if not a:
            return m.group(0)
        roh = nach_abdruck[a]
        t = ((lesbar or {}).get(roh) or _lesbarer_klammertitel(a, roh) or "").replace("[", "(").replace("]", ")")
        return "[%s](%s)" % (t, m.group(2)) if t.strip() else m.group(0)
    return _DOKUMENTLINK_KUERZEL.sub(_titel, text or "")


def _beleg_dokument(geschrieben, nach_titel, nach_abdruck, lesbar=None):
    """Welches Dokument meint eine Belegklammer? (name, lesbar) oder (None, None).

    Danach der volle Titel (Dokumente aus der Zeit vor dem Umbau) und die
    Kennungsform DS-24-005. Alles andere ist gewoehnlicher Klammertext.
    """
    k = str(geschrieben or "").strip()
    if not k:
        return None, None
    a = schluessel.abdruck_finden(k, nach_abdruck)
    if a:
        roh = nach_abdruck[a]
        return (assistent._titel_saubern(roh),
                (lesbar or {}).get(roh) or _lesbarer_klammertitel(a, roh))
    if k.lower() in nach_titel:
        roh = nach_titel[k.lower()]
        return (assistent._titel_saubern(roh),
                (lesbar or {}).get(roh) or _lesbarer_klammertitel(None, roh))
    # Nur bei GENAU EINEM Treffer. Tragen zwei Dokumente desselben
    #   Arbeitsbereichs denselben Anzeigetitel, wird keines gewaehlt - ein
    #   Sprung auf das falsche waere genau die Kollisionsklasse, gegen die
    #   dieser Umbau gebaut ist.
    if lesbar:
        flach = _flach_titel(k)
        if flach:
            treffer = [r for r, t in lesbar.items() if _flach_titel(t) == flach]
            if len(treffer) == 1:
                roh = treffer[0]
                return assistent._titel_saubern(roh), lesbar[roh]
            treffer = []
            for r in lesbar:
                # Der kurze Anzeigename, auch wenn lesbar[r] wegen einer
                # Doppelung auf den vollen Namen zurueckgesetzt wurde.
                ft = _flach_titel(_anzeigename(r))
                ganz = _flach_titel(assistent._titel_saubern(r))
                if (ft and len(flach) > len(ft) and flach.endswith(ft)
                        and ganz.startswith(flach)):
                    treffer.append(r)
            if len(treffer) == 1:
                roh = treffer[0]
                return assistent._titel_saubern(roh), lesbar[roh]
    if lesbar:
        flach = _flach_titel(k)
        treffer = [r for r in lesbar if flach and flach in {_flach_titel(v) for v in _namensvarianten(r)}]
        if len(treffer) == 1:
            roh = treffer[0]
            return assistent._titel_saubern(roh), lesbar[roh]
    if re.fullmatch(r"[a-z0-9]{%d,%d}" % (schluessel.ABDRUCK_LAENGE - 1, schluessel.ABDRUCK_LAENGE + 1), k.lower()):
        nah = [a for a in nach_abdruck if _ein_zeichen_daneben(k.lower(), a)]
        if len(nah) == 1:
            roh = nach_abdruck[nah[0]]
            return (assistent._titel_saubern(roh),
                    (lesbar or {}).get(roh) or _lesbarer_klammertitel(nah[0], roh))
    if _KENNUNG_KLAMMER.fullmatch(k):
        return k, k
    return None, None


def _ein_zeichen_daneben(a, b):
    """Liegen a und b genau eine Aenderung auseinander (ein Zeichen mehr,
    weniger oder anders)? Gleiche Woerter zaehlen nicht."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    kurz, lang = (a, b) if len(a) < len(b) else (b, a)
    for i in range(len(lang)):
        if lang[:i] + lang[i + 1:] == kurz:
            return True
    return False


# Ein Teil einer Belegklammer (Bereich, f./ff., Liste) - dieselbe Form zaehlt der Angebot-Waechter.
_KLAMMERTEIL = gespraechsmodus._KLAMMERTEIL
_seitenkandidaten = gespraechsmodus.seitenkandidaten
_KLAMMER_KANDIDAT = re.compile(r"\(([^()\n]{1,400})\)")


def _belegklammern_vereinzeln(text, ist_dokument):
    """Belegklammern in die eine Form bringen, die _BELEG prueft.

    Nur, wenn JEDER Teil ein Dokument dieses Bereichs nennt - sonst
      bliebe von fremdem Klammertext ("Kapitel 3, S. 4–5") nur die halbe
      Angabe stehen.
    """
    def _ersetzen(m):
        inhalt = fusszeile.ohne_deckblatt_vermerk(m.group(1))
        teile = [_KLAMMERTEIL.match(t) for t in inhalt.split(";")]
        if not all(teile):
            return m.group(0)
        if len(teile) == 1 and not teile[0].group(3) and inhalt == m.group(1):
            return m.group(0)                      # schon die Grundform
        if not all(ist_dokument(t.group(1).strip()) for t in teile):
            return m.group(0)
        return " ".join("(%s, S. %s)" % (t.group(1).strip(), ", ".join(
            str(n) for n in _seitenkandidaten(t.group(2), t.group(3)))) for t in teile)
    return _KLAMMER_KANDIDAT.sub(_ersetzen, text or "")


def _umlaut_flach(t):
    """Behelfsschreibung und echte Umlaute auf EINE Form bringen.

    'Pruefbericht' und 'Prüfbericht' sind dasselbe Wort. Aeltere
    Ausfuehrungen, Ausfuhren aus fremden Anlagen und schwache Texterkennung
    schreiben regelmaessig ue statt u-Umlaut; das Modell antwortet fast
    immer mit dem Umlaut.
    """
    t = str(t or "").lower()
    for a, b in ((u"\u00e4", "ae"), (u"\u00f6", "oe"), (u"\u00fc", "ue"),
                 (u"\u00df", "ss")):
        t = t.replace(a, b)
    return t


_FUELL_FLACH = {_umlaut_flach(w) for w in _FUELLWOERTER}


def _fachwoerter(text, ab=6, ohne_fuell=True):
    """Die Woerter, mit denen Aussage und Seitentext verglichen werden.

    EINE Zerlegung fuer beide Seiten. Vorher stand an der einen Stelle
      [^0-9a-zA-Z...] und an der anderen [^0-9a-zA-z...] - das kleine z
      laesst Unterstrich und eckige Klammern als Wortzeichen durch. Aussage
      und Seitentext wurden also verschieden zerlegt, und ein Wort mit
      Unterstrich deckte nie.

    Das Vereinheitlichen aendert Wortlaengen (aus vier Zeichen
      "gr\u00f6\u00dfe" werden sieben "groesse"). Die Schwelle `ab` wirkt also auf
      der vereinheitlichten Form - fuer beide Seiten gleich, damit der
      Vergleich fair bleibt.
    """
    woerter = re.sub(r"[^0-9a-z]+", " ", _umlaut_flach(text)).split()
    return {w for w in woerter
            if len(w) > ab and not (ohne_fuell and w in _FUELL_FLACH)}


def _aussage_gedeckt(name, kontext):
    """'ja' | 'nein' | 'unpruefbar' - deckt das Dokument die Aussage?
    """
    _sch = _pdf_schluessel(name)
    if not _sch:
        return "unpruefbar"
    try:
        seiten = _seitentexte_pdf(_sch) or []
    except Exception:
        return "unpruefbar"
    if not seiten:
        return "unpruefbar"
    ziel6 = _fachwoerter(kontext)
    if len(ziel6) < 3:
        return "unpruefbar"
    for txt in seiten:
        if len(ziel6 & _fachwoerter(txt)) >= 3:
            return "ja"
    return "nein"


def _dok_hat_aussage(name, kontext):
    """Nur sperren, wenn das Dokument die Aussage nachweislich NICHT deckt.

    Im Zweifel durchlassen - hier darf das Urteil ausschliesslich sperren,
    nie etwas zusichern.
    """
    return _aussage_gedeckt(name, kontext) != "nein"


def _verifizierte_seite(name, kontext, bevorzugt=None):
    """Die Seite im Dokument, auf der die AUSSAGE wirklich steht - oder None.

    Gemessen an echten Antworten nennt das Modell zu 94% das
    richtige DOKUMENT, aber nur zu 11% die richtige SEITE (oft geraten,
    meist "S. 1"). Statt der genannten Seite zu trauen, suchen wir hier die
    Seite mit der hoechsten Wortdeckung zur Aussage DAVOR und verlinken
    DIESE - ein verifizierter Verweis auf die Stelle, wo es wirklich steht.
    Deckt sich keine Seite genug (Dokument enthaelt die Aussage nicht),
    kommt None: dann kein Link, lieber schweigen als auf die falsche Seite
    zeigen.

    `bevorzugt` = die Seite, die das MODELL genannt hat. Besteht sie
    dieselbe Deckungspruefung wie alle anderen, gewinnt SIE - auch wenn
    eine andere Seite rechnerisch knapp hoeher deckt. Gemessen (C1/C2 im
    WLF-Ansatz): Das Modell nannte richtig Seite 43, die reine
    Bestwahl "korrigierte" auf die falsche 42, weil eine fruehere Seite
    zufaellig aehnliche Allerweltswoerter trug. Eine Modell-Seite, die die
    Pruefung NICHT besteht (z. B. das notorische "S. 1"), wird weiterhin
    ersetzt oder verworfen.
    """
    _sch, seiten = _seitentexte_von(name)
    if not seiten:
        return None
    return _wortseite(_wortdeckung(seiten, kontext), bevorzugt)


def _wortseite(deckung, bevorzugt=None):
    """Aus (bestanden, beste, wert): die Modellseite, wenn sie besteht, sonst
    die bestdeckende ab 25 % - oder None."""
    bestanden, beste, wert = deckung
    if bevorzugt in bestanden:
        return bevorzugt
    return beste if wert >= 0.25 else None


def _wortdeckung(seiten, kontext):
    ziel = _fachwoerter(kontext, ab=4, ohne_fuell=False)
    kopf = _kopfzahlen(seiten, None, {w for w in ziel if w.isdigit()})
    if len(ziel - kopf) < 4:
        return set(), None, 0.0
    # >4-Woerter trennten das richtige Dokument nicht vom falschen
    #   (M-00-000 Plasma riss die 0.25 bei einer Heisskanal-Frage). Gemessen
    #   trennen FACHWOERTER (>6 Z.) sauber: richtig >=3, falsch <=2. Also muss
    #   die gewaehlte Seite zusaetzlich >=3 unterscheidende Woerter decken -
    #   aber nur, wenn die Aussage ueberhaupt genug Fachwoerter hat.
    ziel6 = {w for w in ziel if len(w) > 6 and w not in _FUELL_FLACH}
    streng = len(ziel6) >= 3
    beste, wert = None, 0.0
    bestanden = set()          # Seiten, die die volle Pruefung bestehen
    for i, txt in enumerate(seiten, 1):
        sw = _fachwoerter(txt, ab=4, ohne_fuell=False)
        if not sw:
            continue
        if streng and len(ziel6 & {w for w in sw
                                   if len(w) > 6 and w not in _FUELL_FLACH}) < 3:
            continue   # zu wenig unterscheidende Deckung -> diese Seite nicht
        d = len((ziel - kopf) & sw) / len(ziel)
        if d >= 0.25:
            bestanden.add(i)
        if d > wert:
            beste, wert = i, d
    return bestanden, beste, wert


# Tausender auch mit Leerzeichen oder Apostroph.
_ZAHL = re.compile(r"\d+(?:[ \u00a0\u202f'\u2019]\d{3}(?!\d))*(?:[.,]\d+)*")


def _dezimal(ganz, nachkomma):
    # Nur ",00" faellt weg; "15.10" und "15.1" bleiben verschieden (Datum, Ziffer, Uhrzeit).
    return ganz if not nachkomma.strip("0") else "%s.%s" % (ganz, nachkomma)


def _zahl_form(roh):
    """EINE Form fuer eine geschriebene Zahl, die Nachkommastellen an ihrer Stelle.

    "11.890,00" und "11 890" werden 11890, "12,5" und "12.5" werden 12.5,
    "1.200,50" wird 1200.5. "1,000" kann 1 oder 1000 heissen und bleibt, wie
    es dasteht. Mehrere gleiche Trenner ohne Dreiergruppen (Datum,
    Gliederung) werden wie bisher zur Ziffernfolge."""
    z = re.sub(r"[ \u00a0\u202f'\u2019]", "", roh)
    teile = re.split(r"([.,])", z)
    ziffern, trenner = teile[0::2], teile[1::2]
    if not trenner:
        return z
    if len(set(trenner)) == 2:
        if trenner[-1] in trenner[:-1] or any(len(g) != 3 for g in ziffern[1:-1]):
            return z
        return _dezimal("".join(ziffern[:-1]), ziffern[-1])
    if len(trenner) > 1:
        return "".join(ziffern)
    ganz, rest = ziffern
    if len(rest) != 3 or int(ganz) == 0:
        return _dezimal(ganz, rest)
    return ganz + rest if trenner[0] == "." else z


def _ziffern(zahl):
    """Anzahl der Ziffern einer Zahl in Normalform."""
    return len(re.sub(r"\D", "", zahl))


def _zahlen(text):
    """Die Zahlen eines Textes in EINER Form (siehe _zahl_form). Das Modell
    und der Bericht schreiben Tausender und Dezimalstellen verschieden."""
    return {_zahl_form(z) for z in _ZAHL.findall(str(text or ""))}


_MONATE = ("januar", "jänner", "februar", "märz", "maerz", "april", "mai", "juni", "juli", "august",
           "september", "oktober", "november", "dezember")
# Ein Datum als Ziffern ("01.02.2020", "1. 2. 2020"), mit Monatsnamen ("1. Februar 2020",
# "3. Feb. 2021") oder ISO ("2020-02-01").
_DATUM = re.compile(
    r"(?<![\d.])(?:(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})"
    r"|(\d{1,2})\.\s*(%s|jan|feb|mär|mrz|apr|jun|jul|aug|sept?|okt|nov|dez)(?![a-zäöüß])\.?\s*(\d{4})"
    r"|(\d{4})-(\d{2})-(\d{2}))(?![\d])" % "|".join(_MONATE), re.I)
_MONATSKOPF = {"jan": 1, "jän": 1, "feb": 2, "mär": 3, "mae": 3, "mrz": 3, "apr": 4, "mai": 5, "jun": 6,
               "jul": 7, "aug": 8, "sep": 9, "okt": 10, "nov": 11, "dez": 12}


def _datum_form(m):
    """EINE Form fuer ein gefundenes Datum ("1.2.2020"), None wenn es keins ist."""
    if m.group(1):
        t, mo, j = m.group(1), m.group(2), m.group(3)
    elif m.group(4):
        t, mo, j = m.group(4), _MONATSKOPF.get(m.group(5).lower()[:3]), m.group(6)
    else:
        j, mo, t = m.group(7), m.group(8), m.group(9)
    t, mo, j = int(t), int(mo or 0), int(j)
    return "%d.%d.%d" % (t, mo, j) if 1 <= t <= 31 and 1 <= mo <= 12 else None


def _zahlen_und_daten(text):
    """Die Zahlen eines Textes und zusaetzlich seine Daten in EINER Form."""
    text = str(text or "")
    return _zahlen(text) | {f for f in map(_datum_form, _DATUM.finditer(text)) if f}


_TABELLEN_TRENNER = re.compile(r"^\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?$")
_ZEILEN_MARKE = " ⚠"


def _material_text(texte):
    """Vorfinal e: Werkzeugtexte als gelesenes Material fuer Namen - ohne Seitenkoepfe ("=== Name, Seite n ===", sie
    tragen den Dateinamen samt Kundenvorsatz) und ohne Anlagenvermerke. Sonst galt "Herausgeber ist die <Kunde> AG"
    als im Material belegt, nur weil der Kunde im Dateinamen steht."""
    zeilen = []
    for t in texte or []:
        for z in str(t or "").split("\n"):
            if z.lstrip().startswith("===") or z.lstrip().startswith("[" + gespraechsmodus.ANLAGENVERMERK):
                continue
            zeilen.append(z)
    return gespraechsmodus.vermerke_entfernen("\n".join(zeilen))


def _wertsaetze_vermerken(text, gelesen, texte=None):
    saetze = gespraechsmodus.wertsaetze_ohne_beleg(text)
    if not saetze:
        return text, 0
    material = (gelesen() if callable(gelesen) else gelesen) or set()
    if not material:
        return text, 0
    n = 0
    _text = [None]

    def gelesener_text():
        if _text[0] is None:
            _text[0] = (texte() if callable(texte) else texte) or ""
        return _text[0]
    for satz in dict.fromkeys(saetze):
        zahlen = _zahlen(satz)
        namen = [x for x in gespraechsmodus.namen_im_satz(satz, ohne_beleg=True) if x.lower() not in _EINHEITEN]
        if not zahlen and not namen:
            continue
        if namen and not gelesener_text():
            continue            # R12: kein gelesener Text, an dem der Name nachzuschlagen waere
        if (not zahlen or zahlen <= material) and all(_name_auf(x, gelesener_text()) for x in namen):
            continue
        m = re.match(r"(.*?)([.!?:;]*[*_]*)$", satz, re.S)
        neu = "%s %s%s" % (m.group(1).rstrip(), fusszeile.VERMERK_OHNE_BELEG, m.group(2))
        zeilen = text.split("\n")
        for i, zeile in enumerate(zeilen):
            if satz in zeile and not _ZEILE_MIT_KLAMMER.search(zeile):
                n += zeile.count(satz)
                zeilen[i] = zeile.replace(satz, neu)
        text = "\n".join(zeilen)
    return text, n


# Eine Belegklammer "(Name, S. n)" irgendwo in der Zeile (auch verlinkt) - fuer _wertsaetze_vermerken.
_ZEILE_MIT_KLAMMER = re.compile(r"\([^()\n]{1,200}?,\s*S\.?\s*\d")


def _leser_schluessel(k, seite, satz):
    return (k, int(seite), " ".join(re.sub(r"[*_]+", " ", satz or "").split()))


def _leser_seite(k, seite):
    """Die Seite, wie die Pruefung sie liest (pdftotext -layout ueber _seitentexte_von, wie _belegurteil) - None
    ohne."""
    try:
        seiten = _seitentexte_von(k)[1] or []
    except Exception:
        return None
    return seiten[seite - 1] if 0 < seite <= len(seiten) else None


_LESER_HALTEN = 1


def _leser_reserviert():
    return int(BELEGLESER_AUFRUFE) // 2


def _leser_ziel(k, satz, urteil, seite, n):
    if urteil is None:
        return None
    if urteil == "belegt":
        text = _leser_seite(k, seite) if seite else None
        if text and belegleser.traegt_wert(satz, _zahlen) and belegleser.echte_tabellenseite(text):
            return seite
        return None
    return n if _leser_seite(k, n) else None


def _leser_geprueft(zustand, k, satz, n, urteil, seite):
    ziel = _leser_ziel(k, satz, urteil, seite, n)
    e = (zustand.get("_belegleser") or {}).get(_leser_schluessel(k, ziel, satz)) if ziel else None
    return bool(e) and e[0] != "fehler"


def _leser_verrechnen(zustand, k, satz, n, urteil, seite, grund=None):
    if not BELEGLESER or urteil is None:
        return urteil, seite, None
    grund = grund if grund is not None else {}
    ziel = _leser_ziel(k, satz, urteil, seite, n)
    e = (zustand.get("_belegleser") or {}).get(_leser_schluessel(k, ziel, satz)) if ziel else None
    if not e or e[0] == "fehler":
        grund["grund"] = "ungeprueft"
        return urteil, seite, None
    if e[0] == "belegt":
        if urteil != "belegt":
            text = _leser_seite(k, ziel) or ""
            try:
                veto = bool(_fremde_namen(satz, text, k))
                if veto:
                    grund["grund"] = "veto_name"
                else:
                    veto = bool(_wert_nur_fuer_kennung(satz, text))
                    if veto:
                        grund["grund"] = "veto_kennung"
            except Exception:
                veto = True
                grund["grund"] = "veto_fehler"
            if veto:
                return urteil, seite, None
        return "belegt", ziel, e[1]
    grund["grund"] = e[2] if len(e) > 2 else None
    if urteil == "belegt":
        return e[0], None, None
    return ("offen" if e[0] == "offen" else urteil), seite, None


_LESER_GRUENDE = ("ungeprueft", "veto_name", "veto_kennung", "veto_fehler") + belegleser.URTEIL_GRUENDE + ("sonst",)
_VERMERK_WEGE = ("klammer", "tabellenzeile", "wertsatz", "zitat")


def _leser_grund_zaehlen(gruende, geprueft, grund):
    if not geprueft:
        schl = "ungeprueft"
    else:
        schl = grund if grund in _LESER_GRUENDE and grund not in ("ungeprueft", "sonst") else "sonst"
    gruende[schl] = gruende.get(schl, 0) + 1


def _tabellenzeilen_pruefen(text, gelesen):
    """Markdown-Tabellen des Modells Zeile fuer Zeile gegen die Zahlen des
    gelesenen Materials pruefen. (Text, Anzahl markierter Zeilen).

    Eine Datenzeile, deren Zahlen nicht alle in `gelesen` stehen, bekommt
    eine Marke in der letzten Zelle. Zeilen mit Belegklammer prueft die
    Belegpruefung. Ohne Material ist nichts pruefbar - dann bleibt alles.
    `gelesen` darf eine Funktion sein: gelesen wird erst bei Bedarf.
    """
    if not text or "|" not in text:
        return text, 0
    material = [None if callable(gelesen) else (gelesen or set())]

    def _material():
        if material[0] is None:
            material[0] = gelesen() or set()
        return material[0]
    zeilen = text.split("\n")
    ab = gespraechsmodus.allgemein_ab(text)
    bis = text[:ab].count("\n") if ab >= 0 else len(zeilen)
    markiert = 0
    im_code = False
    for i, zeile in enumerate(zeilen[:bis]):
        roh = zeile.strip()
        if roh.startswith("```"):
            im_code = not im_code
        if im_code or not roh.startswith("|") or _TABELLEN_TRENNER.match(roh):
            continue
        # Datenzeile = unter der Trennzeile derselben Tabelle.
        j = i - 1
        while j >= 0 and zeilen[j].strip().startswith("|") and not _TABELLEN_TRENNER.match(zeilen[j].strip()):
            j -= 1
        if j < 0 or not _TABELLEN_TRENNER.match(zeilen[j].strip()):
            continue
        ohne = re.sub(r"%s(?=\s*\|?\s*$)" % re.escape(_ZEILEN_MARKE), "", zeile.rstrip())
        if gespraechsmodus._BELEG.search(ohne):
            continue
        daten = []

        def _datum_weg(m):
            f = _datum_form(m)
            if not f:
                return m.group(0)
            roh = _zahlen(m.group(0))
            daten.append((f, roh if len(roh) == 1 else None))
            return " "
        rest = _DATUM.sub(_datum_weg, re.sub(r"\[[^\]\n]*\]\([^)\s]*\)", " ", ohne))
        zahlen = _zahlen(rest)
        if not zahlen and not daten:
            continue
        if not _material():
            return text, 0
        # Ein Datum ist gedeckt in EINER Form oder, ohne Leerzeichen geschrieben, mit denselben Ziffern.
        if zahlen <= _material() and all(f in _material() or (roh and roh <= _material()) for f, roh in daten):
            if ohne != zeile.rstrip():
                zeilen[i] = ohne
            continue
        markiert += 1
        zeilen[i] = (ohne[:-1].rstrip() + _ZEILEN_MARKE + " |") if ohne.endswith("|") and len(ohne) > 1 \
            else ohne + _ZEILEN_MARKE
    return "\n".join(zeilen), markiert


# Abkuerzungen: _ABK_NIE steht nie am Satzende (Titel, zzgl., Teile von
# "z. B."), _ABK_OFT (usw., MwSt.) beendet den Satz, wenn ein Grossbuchstabe folgt.
_ABK_NIE = {"dr", "prof", "rer", "nat", "dipl", "ing", "med", "phil", "habil", "zzgl", "abzgl", "ggf",
            "bzw", "bzgl", "ca", "nr", "pos", "std", "stk", "inkl", "ges", "max", "min", "abb", "tab",
            "fa", "hr", "fr", "st", "mio", "mrd", "tsd", "jh", "vgl", "evtl", "co", "bspw", "zb", "abs",
            "kap", "lt", "gem", "geb", "rd", "sog", "spez", "techn", "allg",
            "z", "b", "d", "h", "u", "a", "o", "g", "i", "r", "s", "v",
            "jan", "feb", "mär", "maer", "apr", "jun", "jul", "aug", "sep", "sept", "okt", "nov", "dez"}
_ABK_OFT = {"usw", "etc", "mwst"}
_ABK_GRUPPE = re.compile(r"(?:klasse|typ|anlage|gruppe|stufe|variante|form|teil)\s+$", re.I)
# Was hinter einer Ordnungszahl ("3.") steht, wenn sie KEIN Satzende ist:
# eine Zahl ("1. 2. 2020"), ein Monat ("06. Januar", "1. Okt.") oder eine
# Zaehlgroesse ("3. Quartal", "12. KW", "2. Charge").
_NACH_ORDNUNGSZAHL = re.compile(
    r"\s*(?:\d|(?:%s)|(?:jan|feb|mär|apr|jun|jul|aug|sept?|okt|nov|dez)(?![a-zäöüß])"
    r"|(?:quartal|halbjahr|woche|kw|tag|monat|jahrhundert|jahr|auflage|stufe|stock|etage|og|rang|platz"
    r"|lieferung|sitzung|fassung|version|änderung|aenderung|nachtrag|mahnung|stunde|minute|probe"
    r"|zyklus|lauf|durchgang|charge)(?:e|es|s|en|n)?(?![a-zäöüß]))" % "|".join(_MONATE), re.I)
# Auch ".**", ".“" und ".)" sind ein Satzende, aber nur wenn danach noch etwas
# folgt: der Punkt direkt vor der Belegklammer trennt die Aussage nicht ab.
_SATZENDE = re.compile(r"[.!?][*“”\"')\]]*(?=\s+\S)")
_WORT_DAVOR = re.compile(r"(?<![A-Za-zÄÖÜäöüß])[A-Za-zÄÖÜäöüß]+$")
_ORDNUNGSZAHL_DAVOR = re.compile(r"(?<![^\s(])\d{1,2}$")
_GROSS_DANACH = re.compile(r"\s+[*_„“\"'‚‘]*[A-ZÄÖÜ]")


def _ist_satzende(teil, i, ende):
    """Ist der Punkt an teil[i] ein Satzende? ende = hinter Punkt und Schlusszeichen.

    Gesucht wird nur in den 40 Zeichen davor, damit lange Zeilen schnell bleiben.
    """
    w = _WORT_DAVOR.search(teil, max(0, i - 40), i)
    if w:
        wort = w.group(0)
        if len(wort) == 1 and wort.isupper() and _ABK_GRUPPE.search(teil, max(0, w.start() - 40), w.start()):
            return bool(_GROSS_DANACH.match(teil, ende))            # "Klasse A."
        if wort.lower() in _ABK_OFT:
            return bool(_GROSS_DANACH.match(teil, ende))
        return wort.lower() not in _ABK_NIE
    if _ORDNUNGSZAHL_DAVOR.search(teil, max(0, i - 3), i) and _NACH_ORDNUNGSZAHL.match(teil, i + 1):
        return False
    return True


def _aussage_ende(text, pos):
    """Ende der Aussage vor der Belegklammer an pos: Stehen davor weitere
    Klammern direkt hintereinander ("Aussage (A, S. 1) (B, S. 5)"), belegen
    sie DIESELBE Aussage - sonst bekaeme die zweite einen leeren Satz."""
    while True:
        vor = None
        for m in gespraechsmodus._BELEG.finditer(text, 0, pos):
            vor = m
        if vor is None or text[vor.end():pos].strip(" \t;,"):
            return pos
        pos = vor.start()


def _aussage_vor(text, pos):
    """Anfang der Aussage, die mit der Belegklammer an pos endet.

    Die Aussage beginnt spaetestens hinter der VORIGEN Belegklammer, sonst am
    Zeilenanfang - und hinter dem letzten echten Satzende dazwischen. Kein
    Satzende sind Abkuerzungen (Dr., zzgl., Pos., ...) und Ordnungszahlen
    ("06. Januar", "1. 2. 2020", "3. Quartal")."""
    start = 0
    for vor in gespraechsmodus._BELEG.finditer(text, 0, pos):
        start = vor.end()
    zeile = text.rfind("\n", start, pos)
    if zeile >= 0:
        start = zeile + 1
    teil = text[start:pos]
    letzt = 0
    for m in _SATZENDE.finditer(teil):
        if teil[m.start()] == "." and not _ist_satzende(teil, m.start(), m.end()):
            continue
        letzt = m.end()
    return start + letzt


# Listenpunkte auch als "**1.**", "a)", "**a)**".
_LISTENPUNKT = re.compile(r"(?:[-*•]|\**\s*(?:\d{1,2}[.)]|[A-Za-z]\))\s*\**)\s")


def _sammelzeile(zeile):
    """Steht ueber einer allein stehenden Klammer ein Block statt EINER Aussage?

    Ja bei einer Leerzeile (Absatz, Tabelle oder Liste davor), einer
    Tabellenzeile, einem Listenpunkt oder mehr als einem Satz - dann ist die
    Klammer ein Sammelbeleg, den keine einzelne Zeile decken darf."""
    z = (zeile or "").strip()
    return (not z or "|" in z or bool(_LISTENPUNKT.match(z + " "))
            or _aussage_vor(z, len(z)) > 0)


def _ueberschrift(davor):
    return bool(re.match(r"#{1,6}\s", davor or ""))


def _klammer_aussage(text, m):
    zeilenanfang = text.rfind("\n", 0, m.start()) + 1
    _davor = text[zeilenanfang:m.start()].strip()
    if _ueberschrift(_davor):
        return "", True
    if not text[zeilenanfang:m.start()].strip(" \t*_>"):
        vorige = (text[text.rfind("\n", 0, zeilenanfang - 1) + 1:zeilenanfang - 1].strip()
                  if zeilenanfang else "")
        if zeilenanfang and _sammelzeile(vorige):
            return "", True
        satz = vorige.strip(" *:„“\"")
    else:
        _ende = _aussage_ende(text, m.start())
        satz = text[_aussage_vor(text, _ende):_ende].strip(" *:„“\"")
    return re.sub(r"^(?:[-*•]|\d{1,2}[.)])\s+", "", satz).strip(" *:„“\""), False


def _klammer_urteil(k, satz, m):
    n = int(m.group(2))
    urteil, seite = _belegurteil(k, satz, bevorzugt=n)
    for _n in _seitenkandidaten(n, m.group(0)[m.end(2) - m.start(0):].rstrip(" )"))[1:]:
        if urteil == "belegt":
            break
        _u, _s = _belegurteil(k, satz, bevorzugt=_n)
        if _u == "belegt" or (_u == "offen" and urteil == "nein"):
            urteil, seite = _u, _s
    return urteil, seite


def _zu_kurz(k, satz, urteil):
    return len(satz) < 25 and urteil != "belegt" and not _zahl_fehlt(k, satz) and not _name_fehlt(k, satz)


_BEREICHSVORSATZ = re.compile(r"^[a-z][a-z0-9]{1,11}-(?=[A-ZÄÖÜ0-9])")
_KENNUNG_AM_ENDE = re.compile(r"-{1,2}[a-z0-9]{%d}$" % schluessel.ABDRUCK_LAENGE)


def _namensvarianten(roh):
    aus = set()
    for t in (_anzeigename(roh), assistent._titel_saubern(roh)):
        t = t or ""
        ohne_k = _KENNUNG_AM_ENDE.sub("", t)
        for v in (t, ohne_k, _BEREICHSVORSATZ.sub("", t), _BEREICHSVORSATZ.sub("", ohne_k)):
            if v:
                aus.add(v)
    return aus


def _lange_namen_kuerzen(text, nach_abdruck, lesbar):
    """_BELEG erkennt hoechstens 91 Zeichen Name: bekannte Namen auf ihr Kuerzel abbilden, damit jede Klammer
    geprueft wird. Nur eindeutige Namen, sonst entschiede die Reihenfolge ueber das Dokument."""
    ziele = {}
    for ab, roh in nach_abdruck.items():
        for nm in {lesbar.get(roh), assistent._titel_saubern(roh), _anzeigename(roh)} | _namensvarianten(roh):
            if nm:
                ziele.setdefault(nm, set()).add(ab)
    zu_kuerzel = {nm: min(abs_) for nm, abs_ in ziele.items() if len(abs_) == 1}
    for nm in sorted((x for x in zu_kuerzel if x in text), key=len, reverse=True):
        text = re.sub(r"\(\s*%s\s*,\s*(S\.?\s*\d{1,4}(?:\s*,\s*\d{1,3})*)\s*\)" % re.escape(nm),
                      lambda mm, _a=zu_kuerzel[nm]: "(%s, %s)" % (_a, mm.group(1)), text)
    return text


_FELD = re.compile(r"^\s*[-*•]?\s*\**\s*([^:\n]{3,40}?)\s*\**\s*:\s*\**\s*(.{4,80}?)\s*\**\s*$")
# Was zwischen Feld und Wert stehen darf - und was im Wert vorn wegfaellt.
_FELD_TITEL = {"frau", "herr", "hr", "fr", "dr", "prof", "rer", "nat", "dipl", "ing", "med", "phil", "habil"}
# Ankreuzzeilen ("☐ bestanden ☒ nicht bestanden") taugen nicht fuer den
# Feldweg: ohne die Kreuze lesen sie sich wie "bestanden".
_ANKREUZ = re.compile(r"[☐☑☒✓✔✗✘]|\[\s*[xX]?\s*\]")
_DREI_WOERTER = re.compile(r"(?:\s+[a-z0-9]+){0,3}")


def _ohne_textebene(seiten):
    """Hat KEINE Seite nennenswerten Text? Massstab wie in _seitentexte_pdf:
    unter 60 Zeichen je Seite ist keine Textebene. Ein Scan ohne Textebene
    ist nicht pruefbar und heisst nie "nicht belegt"."""
    return not any(len((t or "").strip()) >= 60 for t in seiten or [])


def _zahl_fehlt(name, satz):
    """Steht eine Zahl der Aussage NIRGENDS im Dokument? Ohne Seiten (oder
    ohne Textebene): False."""
    try:
        _sch, seiten = _seitentexte_von(name)
    except Exception:
        return False
    if not seiten or _ohne_textebene(seiten):
        return False
    im_dokument = set()
    for txt in seiten:
        im_dokument |= _zahlen(txt)
    return bool(_zahlen(satz) - im_dokument)


KUERZEL_OHNE_PRUEFUNG = gespraechsmodus.KUERZEL_OHNE_PRUEFUNG


def _name_auf(name, text):
    """Steht der Name im Text - gross/klein egal, als ganzes Wort oder Teil eines Bindestrichworts? Bei Kuerzeln mit
    Ziffern auch mit Leerzeichen oder Bindestrich zwischen Buchstaben und Ziffern ("PA 66" fuer "PA66")."""
    teile = re.findall(r"[A-Za-zÄÖÜäöüß]+|[0-9]+", name)
    if not teile:
        return True
    muster = r"[\s-]?".join(re.escape(t) for t in teile)
    return bool(re.search(r"(?<![0-9A-Za-zÄÖÜäöüß])%s(?![0-9A-Za-zÄÖÜäöüß])" % muster, text or "", re.I))


_WERKSTOFFCODE = re.compile(r"(?<![\w])(?!(?:ISO|DIN|EN|ASTM|IEC|UL|VDI|VDE)\s?\d)[A-Z]{1,4}\s?\d{1,3}"
                            r"(?:\s*[/\-]\s*(?!(?:ISO|DIN|EN|ASTM|IEC|UL|VDI|VDE)\s?\d)[A-Z]{1,4}\s?\d{1,3})+(?![\w])")


def _namen_der_aussage(satz, dokument=""):
    # Schlussreview 5: weitere Belegklammern im Satz ("(KTA 3201.2, S. 3)") sind Quellenangaben, keine Namen.
    satz = gespraechsmodus._BELEG.sub(" ", satz or "")
    satz = _WERKSTOFFCODE.sub(lambda m: re.sub(r"\s+", "", m.group(0)), satz)
    return [n for n in gespraechsmodus.namen_im_satz(satz)
            if n.lower() not in _EINHEITEN and not _name_auf(n, dokument)]


def _fremde_namen(satz, seitentext, dokument=""):
    """Die Namen der Aussage, die NICHT auf der Seite stehen - [] wenn alle da sind."""
    return [n for n in _namen_der_aussage(satz, dokument) if not _name_auf(n, seitentext)]


def _name_fehlt(name, satz):
    """Steht ein Kuerzel, eine Marke oder ein Hersteller der Aussage NIRGENDS im Dokument (wie _zahl_fehlt)?
    Ohne Seiten (oder ohne Textebene): False."""
    try:
        _sch, seiten = _seitentexte_von(name)
    except Exception:
        return False
    if not seiten or _ohne_textebene(seiten):
        return False
    return bool(_fremde_namen(satz, "\n".join(t or "" for t in seiten), name))


_VERNEINUNG = re.compile(r"(?<![a-z])(?:nicht|kein\w*|ohne|weder|nie)(?![a-z])")
# Woerter vor einer Zahl, die nicht ihr Bezug sind ("betraegt 450 MPa", "am 15. Mai").
_BEZUG_FUELL = {"betraegt", "betrug", "betragen", "liegt", "lag", "liegen", "lagen", "ist", "sind", "war",
                "waren", "wird", "von", "bei", "auf", "mit", "um", "ca", "circa", "rund", "etwa", "genau",
                "insgesamt", "nur", "noch", "je", "und", "bis", "zu", "zum", "zur", "am", "im", "an", "in",
                "der", "die", "das", "den", "dem", "des", "ein", "eine", "einen", "einem", "einer", "hat",
                "hatte", "haben"}
# Einheiten hinter einer Zahl, auf eine Form gebracht (EUR = Euro = €).
_EINHEIT_NACH = re.compile(r"[ \u00a0\u202f]?(%|‰|℃|°\s?[CF]?(?![A-Za-z])|€|[A-Za-zÄÖÜäöüßµμ]+(?:/[A-Za-z]+)?)")
_EINHEITEN = {"eur": "eur", "euro": "eur", "€": "eur", "usd": "usd", "chf": "chf", "%": "%", "prozent": "%",
              "‰": "‰", "promille": "‰", "°": "°", "°c": "°", "°f": "°f", "℃": "°", "grad": "°",
              "mpa": "mpa", "gpa": "gpa", "kpa": "kpa", "pa": "pa", "bar": "bar", "mbar": "mbar",
              "n": "n", "kn": "kn", "nm": "nm", "kj": "kj", "w": "w", "kw": "kw", "kwh": "kwh", "v": "v",
              "kv": "kv", "hz": "hz", "khz": "khz", "mm": "mm", "cm": "cm", "dm": "dm", "m": "m",
              "km": "km", "µm": "µm", "μm": "µm", "kg": "kg", "g": "g", "mg": "mg", "l": "l", "ml": "ml",
              "h": "h", "std": "h", "stunde": "h", "stunden": "h", "min": "min", "minute": "min",
              "minuten": "min", "s": "s", "sek": "s", "sekunde": "s", "sekunden": "s", "tag": "tag",
              "tage": "tag", "tagen": "tag", "stk": "stk", "stück": "stk", "stueck": "stk", "da": "da",
              "kda": "kda", "g/mol": "g/mol", "kg/mol": "kg/mol", "mm/min": "mm/min"}
_BINDUNG = re.compile(r"(%s)|([^\W\d_]+)" % _ZAHL.pattern)
# "laut Angebot", "gemaess der Bestaetigung": Quellenzusaetze, kein Inhalt.
# "nach X"/"vor X" ist Inhalt, kein Quellenzusatz ("Zahlung nach Abnahme").
_QUELLENZUSATZ = re.compile(r"(?<![^\W\d_])(?:laut|lt\.?|gem(?:ä|ae|a)(?:ß|ss))\s+"
                            r"(?:(?:der|dem|den|des|dieser|diesem)\s+)?[^\W\d_]+", re.I)


def _zeichenfolge(text):
    """Zahlen und Woerter eines Textes der Reihe nach: [(art, wert, einheit)].

    "z": Zahl in Normalform mit der Einheit direkt dahinter (oder None);
    "w": Wort in Vergleichsform. Das Einheitenwort hinter einer Zahl gehoert
    zur Zahl und steht nicht noch einmal als Wort da."""
    aus, einheit_bis = [], -1
    for m in _BINDUNG.finditer(text):
        if m.group(1):
            e = _EINHEIT_NACH.match(text, m.end())
            einheit = _EINHEITEN.get(re.sub(r"\s", "", e.group(1)).lower()) if e else None
            aus.append(("z", _zahl_form(m.group(1)), einheit))
            einheit_bis = e.end() if einheit else -1
        elif m.start() >= einheit_bis:
            w = re.sub(r"[^0-9a-z]+", "", _umlaut_flach(m.group(2)))
            if w:
                aus.append(("w", w, None))
    return aus


def _zahlbezuege(satz):
    """Je Zahl der Aussage (Wert, Einheit, Bezug).

    Bezug ist das Wort davor (Fuellwoerter und Verben uebersprungen) oder
    eine Zahl OHNE Einheit davor ("Probe 1: 380 MPa"). Eine Zahl MIT Einheit
    ist ein eigener Messwert, kein Bezug ("450 MPa bei 23 °C") - dann None."""
    folge = _zeichenfolge(_QUELLENZUSATZ.sub(" ", satz))
    aus = []
    for j, (art, wert, einheit) in enumerate(folge):
        if art != "z":
            continue
        bezug = None
        for art2, wert2, einheit2 in reversed(folge[:j]):
            if art2 == "w" and (wert2 in _BEZUG_FUELL or wert2 in _FUELL_FLACH):
                continue
            if art2 == "w" or einheit2 is None:
                bezug = (art2, wert2)
            break
        aus.append((wert, einheit, bezug))
    return aus


def _bezug_davor(folge, j, bezug):
    """Steht der Bezug vor der Zahl an folge[j] - ohne andere Zahl dazwischen?"""
    for art, wert, _e in reversed(folge[:j]):
        if art == "z":
            return bezug == ("z", wert)
        if bezug == ("w", wert):
            return True
    return False


def _zeile_bindet(zeile, bezuege):
    """Steht JEDE Zahl der Aussage in dieser Zeile, als ganze Zahl, mit ihrer
    Einheit direkt dahinter und ihrem Bezug davor?"""
    folge = _zeichenfolge(zeile)
    for wert, einheit, bezug in bezuege:
        if not any(art == "z" and w == wert and (einheit is None or e == einheit)
                   and (bezug is None or _bezug_davor(folge, j, bezug))
                   for j, (art, w, e) in enumerate(folge)):
            return False
    return True


def _zahl_mit_bezug_seite(satz, seiten, bevorzugt=None):
    """Seite mit einer Zeile, in der JEDE Zahl der Aussage an ihrem Bezug
    steht - mit allen Inhaltswoertern der Aussage, ohne Verneinung. Sonst None.
    Nur fuer Aussagen mit mindestens einer markanten Zahl (ab drei Ziffern).
    Jede Zahl steht ganz da, Einheit dahinter, Bezug davor: "Anzahlung
    11 890 EUR" belegt sich nicht ueber "Auftragssumme 11 890 EUR"."""
    werte = {z for z in _zahlen(satz) if _ziffern(z) >= 3}
    # ALLE Inhaltswoerter (ab drei Buchstaben, ohne Fuellwoerter und
    # Quellenzusaetze wie "laut Angebot") muessen in der Zeile stehen.
    flach_satz = re.sub(r"[^0-9a-z]+", " ", _umlaut_flach(satz))
    flach_satz = re.sub(r"(?<![a-z])(?:laut|lt|gemaess|gemass)\s+(?:(?:der|dem|den|des|dieser|diesem)\s+)?[a-z]+",
                        " ", flach_satz)
    woerter = {w for w in re.findall(r"[a-z]{3,}", flach_satz) if w not in _FUELL_FLACH}
    if not werte or not woerter:
        return None
    bezuege = _zahlbezuege(satz)
    treffer = []
    for i, txt in enumerate(seiten, 1):
        for zeile in (txt or "").splitlines():
            flach = " %s " % re.sub(r"[^0-9a-z]+", " ", _umlaut_flach(zeile))
            if _VERNEINUNG.search(flach) or not all(" %s " % w in flach for w in woerter):
                continue
            if _zeile_bindet(zeile, bezuege):
                treffer.append(i)
                break
    if not treffer:
        return None
    return bevorzugt if bevorzugt in treffer else treffer[0]


def _formularfeld_seite(satz, seiten, bevorzugt=None):
    """Seite, auf der "Feld: Wert" woertlich steht - oder None.

    Nur Wortgrenzen, nie Wortteile ("summe" trifft nicht "zwischensumme",
    "gueltig" nicht "ungueltig"). Zwischen Feld und Wert hoechstens 25
    Zeichen, und darin nur Titel (Dr. rer. nat., Frau ...) - eine
    Verneinung ("nicht bestanden") passt so nie hinein."""
    import wortsuche
    m = _FELD.match(satz or "")
    if not m:
        return None
    feld = wortsuche._falte(m.group(1))
    wert = wortsuche._falte(m.group(2)).split()
    while wert and wert[0] in _FELD_TITEL:
        wert = wert[1:]
    wert = " ".join(wert)
    if len(feld) < 3 or len(wert) < 4 or not re.search(r"[a-z]", feld):
        return None
    muster = re.compile(r"(?<![a-z0-9])%s(?![a-z0-9])((?:\s+(?:%s))*)\s+%s(?![a-z0-9])"
                        % (re.escape(feld), "|".join(sorted(_FELD_TITEL)), re.escape(wert)))
    treffer = []
    for i, txt in enumerate(seiten, 1):
        txt = txt or ""
        if _ANKREUZ.search(txt):
            txt = "\n".join(z for z in txt.splitlines() if not _ANKREUZ.search(z))
        falt = wortsuche._falte(txt)
        for mm in muster.finditer(falt):
            # Die Verneinung steht oft HINTER dem Wert ("erfolgt nicht vor Abnahme").
            if len(mm.group(1)) <= 25 and not _VERNEINUNG.search(_DREI_WOERTER.match(falt, mm.end()).group(0)):
                treffer.append(i)
                break
    if not treffer:
        return None
    return bevorzugt if bevorzugt in treffer else treffer[0]


_VERWEIS_ZAHL = re.compile(
    r"(?<![A-Za-zÄÖÜäöüß])(?:Kapitel|Kap\.|Abschnitt|Abschn\.|Tabelle|Tab\.|"
    r"Abbildung|Abb\.|Bild|Anhang|Gleichung|Gl\.)\s*((?:\d+[.\-\u2013/]?)+)", re.I)
# Kurze Kopf- und Fusszeilen ("12", "Seite 3") am Seitenrand.
_RANDZEILE = 25
_UMBRUCH_ZEICHEN = 200
# Eine Seitenzahl-Zeile, auch lang: "Musterfirma Pruefbericht Seite 2 von 3 vertraulich".
_SEITENZAHL_ZEILE = re.compile(r"(?i)\b(?:seite|page)\s*\d+(?:\s*(?:von|of|/)\s*\d+)?\b"
                               r"|^\s*\d+\s*(?:/|von)\s*\d+\s*$")
# Kennungen auf dem Deckblatt: ab vier Ziffern oder mit Bindestrich (2023-114).
_KENNUNG_ZAHL = re.compile(r"(?<![\d.,])(?:\d+(?:-\d+)+|\d{4,})(?!\d|[.,]\d)")


def _noetige_zahlen(name, satz):
    """Die Zahlen der Aussage, die die verlinkte SEITE tragen muss: ohne
    Ortsverweise (Kapitel, Tabelle, Abb. ...) und ohne Zahlen aus dem
    lesbaren Titel (der Teil des Schluessels vor "--", nur ab drei Ziffern;
    nie der Hash dahinter). Die Pruefung "steht im Dokument" nimmt davon
    nichts aus."""
    verweise = set()
    for m in _VERWEIS_ZAHL.finditer(satz or ""):
        verweise |= _zahlen(m.group(1))
    titel = {z for z in _zahlen(assistent.ohne_kuerzel(str(name or "")).split("--")[0]) if _ziffern(z) >= 3}
    return _zahlen(satz) - verweise - titel


def _randzeilen(seiten):
    """Kopf- und Fusszeilen, die sich wiederholen: erste und letzte Zeile,
    ohne Ziffern verglichen, auf mindestens der Haelfte der Seiten (ab drei)."""
    if len(seiten) < 3:
        return set()
    zaehler = {}
    for txt in seiten:
        txt = (txt or "").strip()
        if not txt:
            continue
        for z in {txt.split("\n", 1)[0], txt.rsplit("\n", 1)[-1]}:
            k = _randform(z)
            zaehler[k] = zaehler.get(k, 0) + 1
    return {k for k, n in zaehler.items() if k and n >= max(2, len(seiten) // 2)}


def _randform(zeile):
    return re.sub(r"\s+", " ", re.sub(r"\d+", "", zeile or "")).strip().lower()


def _zahlen_auf_seite(noetig, seiten, i, rand=None):
    """Traegt Seite i jede noetige Zahl? Ausgenommen sind Kennungen vom
    Deckblatt (ab vier Ziffern oder mit Bindestrich, nur bei mindestens drei
    Seiten). Laeuft der Satz ueber den Seitenumbruch (die Seite endet ohne
    Satzzeichen - Kopf- und Fusszeilen abgezogen), zaehlt der Anfang der
    Folgeseite mit, umgekehrt das Ende der Vorseite.
    rand: _randzeilen(seiten), einmal berechnet vom Aufrufer."""
    if not noetig:
        return True
    rest = noetig - _zahlen(seiten[i - 1])
    if len(seiten) >= 3:
        for k in _KENNUNG_ZAHL.findall(seiten[0] or ""):
            for teil in k.split("-"):
                rest -= _zahlen(teil)
    if not rest:
        return True
    if rand is None:
        rand = _randzeilen(seiten)

    def _rand(z):
        z = z.strip()
        return len(z) <= _RANDZEILE or _SEITENZAHL_ZEILE.search(z) or _randform(z) in rand

    def _kern(txt):
        zeilen = [z for z in (txt or "").splitlines() if z.strip()]
        while zeilen and _rand(zeilen[-1]):
            zeilen.pop()
        while zeilen and _rand(zeilen[0]):
            zeilen.pop(0)
        return "\n".join(zeilen)
    satzende = re.compile(r"[.!?:]\W*$")
    hier = _kern(seiten[i - 1])
    if i < len(seiten) and not satzende.search(hier):
        rest -= _zahlen(_kern(seiten[i])[:_UMBRUCH_ZEICHEN])
    if i > 1:
        vor = _kern(seiten[i - 2])
        if not satzende.search(vor):
            rest -= _zahlen(vor[-_UMBRUCH_ZEICHEN:])
    return not rest


def _seite_mit_zahlen(name, kontext, satz, seiten):
    """Die erste Seite, die die Woerter von `kontext` deckt (Wortpruefung
    wie _verifizierte_seite) UND die Zahlen von `satz` traegt - oder None."""
    noetig = _noetige_zahlen(name, satz)
    bestanden, _b, _w = _wortdeckung(seiten, kontext)
    rand = _randzeilen(seiten)
    for i in sorted(bestanden):
        if _zahlen_auf_seite(noetig, seiten, i, rand):
            return i
    return None


# Haeufige Woerter, an denen die Sprache einer Seite zu erkennen ist.
_WOERTER_EN = frozenset("the of and to is are be shall for with by which that this from or on at "
                        "as it its should not when where than each were has have been these those".split())
_WOERTER_DE = frozenset("der die das und ist sind mit von fuer auf den dem des ein eine einer wird "
                        "werden nicht zu im bei nach oder als auch sich aus zur zum".split())
# Einheiten wie _EINHEITEN, dazu englische Woerter und Kelvin.
_EINHEITEN_FREMD = dict(_EINHEITEN, k="k", hour="h", hours="h", minute="min", minutes="min",
                        second="s", seconds="s", day="tag", days="tag", percent="%")
_ZAHL_FREMD = re.compile(r"(?<![\d.,])" + _ZAHL.pattern)
_EINHEIT_DANACH = re.compile(r"[ \u00a0\u202f]?(%|‰|℃|°\s?[CFK]?(?![A-Za-z])|[A-Za-z\u00b5\u03bc]+)"
                             r"(?:\s?/\s?([A-Za-z]+))?")
_TOLERANZ_LUECKE = re.compile(r"\s*±\s*")
_BEREICH_LUECKE = re.compile(r"\s*(?:[-\u2013\u2014]|to|bis)\s*")
_ZWISCHEN_LUECKE = re.compile(r"\s+(?:and|und)\s+")
_ZWISCHEN_DAVOR = re.compile(r"(?i)(?:between|zwischen)\s+$")
_KLAMMER_ZU = re.compile(r"\s*\)")
_GRIECHISCH = re.compile(r"[\u0370-\u03ff]")
# Groessen, die das Modell deutsch und die Norm englisch nennt. Steht vor
# dem Wert der Seite eine ANDERE Groesse als in der Aussage, ist es nicht
# derselbe Wert. Ein einzelner Wert belegt nur mit seiner Groesse davor.
_GROESSEN = tuple((g, re.compile(de, re.I), re.compile(en, re.I)) for g, de, en in (
    ("heizrate", r"heizrate", r"heating rate"),
    ("kuehlrate", r"k(?:ue|ü)hlrate", r"cooling rate"),
    ("haltezeit", r"haltezeit", r"hold(?:ing)? time"),
    ("prueftemperatur", r"(?:pr(?:ue|ü)f|mess)temperatur", r"test(?:ing)? temperature"),
    ("zugfestigkeit", r"zugfestigkeit", r"tensile strength"),
    ("modul", r"e-modul|zugmodul|elastizit(?:ae|ä)tsmodul", r"modulus"),
    ("dichte", r"\bdichte\b", r"\bdensity"),
    ("last", r"\blast\b|\bkraft\b", r"\bload|\bforce"),
    ("gasfluss", r"gasfluss|gasstrom|sp(?:ue|ü)lgas", r"gas flow|\bpurge"),
    ("konditionierung", r"konditionier", r"\bcondition(?:ing|ed)\b"),
    ("schmelztemperatur", r"schmelztemperatur", r"melting (?:temperature|point)"),
    ("massetemperatur", r"massetemperatur", r"melt temperature"),
    ("werkzeugtemperatur", r"werkzeugtemperatur", r"mou?ld temperature"),
    ("duesentemperatur", r"d(?:ue|ü)sentemperatur", r"nozzle temperature"),
    ("einspritzdruck", r"einspritzdruck", r"injection pressure"),
    ("nachdruck", r"nachdruck", r"hold(?:ing)? pressure"),
    ("staudruck", r"staudruck", r"back pressure"),
    ("dosierweg", r"dosierweg", r"(?:metering|dosing) stroke"),
    ("kuehlzeit", r"k(?:ue|ü)hlzeit", r"cooling time"),
    ("praezision", r"pr(?:ae|ä)zision", r"precision"),
    ("glasuebergang", r"glas(?:ue|ü)bergang", r"glass transition")))
# Fachwoerter der Kunststoffpruefung, deutsch (auf _umlaut_flach) und englisch.
# Nur fuer _fremdsprachig_offen: Sie machen eine Aussage OHNE Messwert hoechstens
# "Seite nicht bestaetigt", nie belegt.
_FACHWOERTER = tuple((g, re.compile(de), re.compile(en, re.I)) for g, de, en in (
    ("laengenaenderung", r"laengenaenderung|aenderung der laenge", r"change in length|length change"),
    ("ausdehnung", r"ausdehnung", r"expansion"),
    ("koeffizient", r"koeffizient", r"coefficient"),
    ("temperatur", r"temperatur", r"temperature"),
    ("berechnen", r"berechn|errechn", r"calculat|comput"),
    ("kurve", r"kurve", r"\bcurve"),
    ("glasuebergang", r"glasuebergang", r"glass transition"),
    ("tangente", r"tangente", r"tangent"),
    ("schnittpunkt", r"schnittpunkt", r"intersect"),
    ("referenz", r"referenz", r"reference"),
    ("kompression", r"kompression|\bdruck(?!er)", r"compressi"),
    ("zug", r"\bzug(?:modus|beanspruchung|versuch)?\b", r"\btensi(?:on|le)"),
    ("folie", r"\bfolie", r"\bfilms?\b|\bfoils?\b"),
    ("faser", r"\bfaser", r"\bfib(?:re|er)s?\b"),
    ("betriebsart", r"betriebsmodus|betriebsart|modus", r"\bmode\b"),
    ("pruefbericht", r"pruefbericht|bericht", r"\breport"),
    ("identifikation", r"identifi|kennzeichnung", r"identifi"),
    ("material", r"material|werkstoff", r"\bmaterial"),
    ("konditionierung", r"konditionier", r"\bcondition(?:ing|ed)\b"),
    ("kalibrierung", r"kalibri", r"calibrat"),
    ("heizrate", r"heizrate|aufheiz", r"heating rate"),
    ("kuehlrate", r"kuehlrate|abkuehl", r"cooling rate|\bcool"),
    ("atmosphaere", r"atmosphaere", r"atmosphere"),
    ("stickstoff", r"stickstoff", r"nitrogen"),
    ("luft", r"\bluft\b", r"\bair\b"),
    ("inertgas", r"inert", r"\binert"),
    ("sonde", r"\bsonde|messfuehler", r"\bprobe\b"),
    ("ofen", r"\bofen", r"furnace|\boven"),
    ("thermoelement", r"thermoelement", r"thermocouple"),
    ("aluminium", r"aluminium", r"alumin(?:i)?um"),
    ("quarz", r"quarz|siliziumdioxid|kieselglas", r"\bsilica|quartz"),
    ("mittelwert", r"mittelwert", r"\bmean\b|\baverage"),
    ("standardabweichung", r"standardabweichung", r"standard deviation"),
    ("praezision", r"praezision", r"precision"),
    ("wiederholbarkeit", r"wiederholbarkeit|wiederholpraezision", r"repeatability"),
    ("vergleichbarkeit", r"vergleichbarkeit|vergleichpraezision", r"reproducibility"),
    ("variationskoeffizient", r"variationskoeffizient", r"coefficient of variation"),
    ("ringversuch", r"ringversuch", r"interlaboratory|round.robin"),
    ("laenge", r"\blaenge\b", r"\blength\b"),
    ("breite", r"\bbreite\b", r"\bwidth"),
    ("dicke", r"\bdicke\b", r"thickness"),
    ("rechteckig", r"rechteckig", r"rectangular"),
    ("gedaechtnis", r"gedaechtnis", r"\bmemory"),
    ("orientierung", r"orientierung", r"orientation"),
    ("abmessung", r"abmessung|geometrie", r"dimension|geometr"),
    ("geraet", r"\bgeraet", r"apparatus|instrument"),
    ("pruefkoerper", r"pruefkoerper|\bprobe\b|probekoerper", r"specimen|test piece"),
    ("messung", r"\bmess|gemessen", r"\bmeasur"),
    ("methode", r"methode|verfahren", r"\bmethod")))
_FENSTER = 250
_JEWEILS = re.compile(r"(?i)\b(?:respectively|jeweils)\b")
# Beim einzelnen Wert: Groesse hoechstens so viele Zeichen davor.
_NAH = 40
# "Methode A", "Probe 3", "batch 12": Steht so etwas in der Aussage, muss
# beim Wert der Seite dieselbe Kennung stehen.
_KENNUNG_WORT = tuple((a, re.compile(r"(?i:\b(?:%s))\s+([A-Z0-9][A-Z0-9-]{0,7})(?![\w-])" % de),
                       re.compile(r"(?i:\b(?:%s))\s+([A-Z0-9][A-Z0-9-]{0,7})(?![\w-])" % en)) for a, de, en in (
    ("methode", r"methode|verfahren", r"method|procedure"),
    ("material", r"material", r"material"),
    ("probe", r"probe|pr(?:ue|\u00fc)fk(?:oe|\u00f6)rper", r"specimen|sample"),
    ("charge", r"charge", r"batch")))


def _englische_seite(text):
    woerter = re.findall(r"[a-z]+", _umlaut_flach(text))
    en = sum(w in _WOERTER_EN for w in woerter)
    de = sum(w in _WOERTER_DE for w in woerter)
    return len(woerter) >= 30 and en >= 0.08 * len(woerter) and en >= 4 * de


def _einheit_bei(text, pos):
    """(Einheit, Ende) direkt hinter pos - (None, pos) ohne bekannte Einheit."""
    m = _EINHEIT_DANACH.match(text, pos)
    if not m:
        return None, pos
    e = _EINHEITEN_FREMD.get(re.sub(r"\s", "", m.group(1)).lower())
    if e and m.group(2):
        nach = _EINHEITEN_FREMD.get(m.group(2).lower())
        e = e + "/" + nach if nach else None
    return (e, m.end()) if e else (None, pos)


def _wertangaben(text):
    """[(art, zahlen, einheit, pos)]: die Messwerte eines Textes.

    art "toleranz" ("23 ± 2 °C", "(50 ± 5) ml/min", "4,0 kPa ± 0,1 kPa"),
    "bereich" ("10–20 mm", "from 10 °C to 20 °C", "zwischen 5 und 10 mm")
    oder "wert". Toleranz und Bereichsende sind nie ein eigener Wert."""
    toks = []
    for m in _ZAHL_FREMD.finditer(text):
        e, ende = _einheit_bei(text, m.end())
        toks.append((m.start(), m.end(), ende, _zahl_form(m.group(0)), e))
    aus, i = [], 0
    while i < len(toks):
        a, _z, ende, z, e = toks[i]
        if i + 1 < len(toks):
            a2, z2_ende, _e2, z2, e2 = toks[i + 1]
            luecke = text[ende:a2]
            art = None
            if _TOLERANZ_LUECKE.fullmatch(luecke):
                art = "toleranz"
                k = _KLAMMER_ZU.match(text, z2_ende) if e2 is None else None
                if k:
                    e2 = _einheit_bei(text, k.end())[0]
            elif _BEREICH_LUECKE.fullmatch(luecke) or (
                    _ZWISCHEN_LUECKE.fullmatch(luecke) and _ZWISCHEN_DAVOR.search(text[max(0, a - 12):a])):
                art = "bereich"
            if art and e2 and e in (None, e2):
                aus.append((art, (z, z2), e2, a))
                i += 2
                continue
        if e:
            aus.append(("wert", (z,), e, a))
        i += 1
    return aus


def _groessen(text, sprache):
    """[(anfang, ende, groesse)] der Groessen aus _GROESSEN; sprache 1 = deutsch, 2 = englisch."""
    return sorted((m.start(), m.end(), g[0]) for g in _GROESSEN for m in g[sprache].finditer(text))


def _groesse_bei(stellen, pos, danach=True):
    """Die Groesse, zu der der Wert an pos gehoert: die naechste davor, sonst die naechste danach."""
    vor = [s for s in stellen if s[1] <= pos]
    if vor:
        return max(vor, key=lambda s: s[1])[2]
    nach = [s for s in stellen if s[0] >= pos] if danach else []
    return nach[0][2] if nach else None


def _zuordnung(text, werte, stellen, danach=True):
    """Je Wert seine Groesse. "respectively"/"jeweils" mit gleich vielen
    Groessen und Werten ordnet der Reihe nach zu ("heating rate and cooling
    rate 10 K/min and 5 K/min respectively"). Ohne `danach` (einzelner Wert)
    nur eine Groesse hoechstens _NAH Zeichen davor, ohne Wert dazwischen."""
    if len(werte) > 1 and len(stellen) == len(werte) and _JEWEILS.search(text):
        return [s[2] for s in stellen]
    aus = []
    for w in werte:
        g = _groesse_bei(stellen, w[3], danach)
        if g is not None and not danach:
            ende = max(s[1] for s in stellen if s[1] <= w[3])
            if w[3] - ende > _NAH or any(ende <= w2[3] < w[3] for w2 in werte):
                g = None
        aus.append(g)
    return aus


# Erste Tabellenspalte als Kennung: "A", "B2", "PA6-GF30" - nur Grossbuchstaben und Ziffern.
_KENNUNG_ZELLE = re.compile(r"[A-Z0-9][A-Z0-9.-]{0,7}")
_KENNUNG_VORN = re.compile(r"\s*([A-Z0-9][A-Z0-9.-]{0,7})\s*:")
_KENNWERT_KUERZEL = frozenset("""
hdt vst mfr mvr cti cte hb izod charpy tg tm tc tk oit dsc tga dma tma ftir gpc
iso din en iec astm vdi dvs vda ul
""".split())


def _ist_kenngroesse(code):
    """Ist der Code ein Kenngroessen- oder Normkuerzel oder ein Wort aus dem
    Groessen- bzw. Fachwortverzeichnis - also keine Proben-Kennung?"""
    flach = _umlaut_flach(code).strip(" .-")
    if flach.split("-")[0] in _KENNWERT_KUERZEL or flach in _KENNWERT_KUERZEL:
        return True
    return any(de.search(flach) or en.search(code) for _g, de, en in _GROESSEN) \
        or any(de.search(flach) for _g, de, _en in _FACHWOERTER)


def _stellen_mit_kennung(txt):
    """[(Stelle, [(anfang, ende, Kennung)])]: jede Tabellenzeile und jeder Satz
    der Seite mit den Proben-, Varianten- oder Chargenkennungen darin. In der
    Tabellenzeile gilt die erste Spalte fuer die ganze Zeile."""
    aus = []
    for zeile in (txt or "").splitlines():
        zellen = [z.strip() for z in zeile.strip().strip("|").split("|")] if zeile.count("|") >= 2 else []
        if len(zellen) >= 2:
            if not re.fullmatch(r"[-:\s]*", "".join(zellen)):
                k = [m[2][1] for m in _kennungen(zellen[0], 1) + _kennungen(zellen[0], 2)]
                if not k and _KENNUNG_ZELLE.fullmatch(zellen[0]) and not _wertangaben(zellen[0]) \
                        and not _ist_kenngroesse(zellen[0]):
                    k = [zellen[0]]
                aus.append((zeile, [(0, 0, k[0])] if k else []))
            continue
        grenzen = [0] + [m.end() for m in fadenfrage._FUND_SATZENDE.finditer(zeile)] + [len(zeile)]
        for a, b in zip(grenzen, grenzen[1:]):
            satz = zeile[a:b]
            if not satz.strip():
                continue
            k = sorted((m[0], m[1], m[2][1]) for m in _kennungen(satz, 1) + _kennungen(satz, 2))
            vorn = _KENNUNG_VORN.match(satz)
            if vorn and not _wertangaben(vorn.group(1) + " ") and not _ist_kenngroesse(vorn.group(1)):
                k = sorted(k + [(vorn.start(1), vorn.end(1), vorn.group(1))])
            aus.append((satz, k))
    return aus


def _wert_nur_fuer_kennung(satz, txt):
    """Gilt der Wert der Aussage auf dieser Seite nur fuer eine Kennung, die
    die Aussage nicht nennt, waehrend eine andere einen anderen Wert hat?"""
    werte = _wertangaben(satz)
    if not werte:
        return False
    genannt = {m[2][1] for m in _kennungen(satz, 1) + _kennungen(satz, 2)}
    genannt |= {w for w in re.findall(r"(?<![\w.,-])[A-Z0-9][A-Z0-9.-]{0,7}(?![\w-])", satz)
                if re.search(r"[A-Z]", w)}
    stellen = _stellen_mit_kennung(txt)
    mit = []
    for st, kst in stellen:
        ws = _wertangaben(st)
        pos = [next((p2 for a2, z2, e2, p2 in ws if e2 == e and (
            z2 == z and a2 == a or a == "wert" and a2 == "toleranz" and z2[0] == z[0])), None)
            for a, z, e, _p in werte]
        if None not in pos:
            mit.append(_groesse_bei(kst, pos[0]) if kst else None)
    if not mit or None in mit or genannt & set(mit):
        return False
    soll = {}
    for _a, z, e, _p in werte:
        soll.setdefault(e, set()).add(z[0])
    return any(e2 in soll and z2[0] not in soll[e2] and _groesse_bei(kst, p2) is not None
               for st, kst in stellen if kst for _a2, z2, e2, p2 in _wertangaben(st))


def _kennungen(text, sprache):
    """[(anfang, ende, (art, kennung))]: "Methode A", "specimen 3" ... ;
    sprache 1 = deutsch, 2 = englisch. Eine Zahl mit Einheit ist keine Kennung."""
    return sorted((m.start(), m.end(), (k[0], m.group(1))) for k in _KENNUNG_WORT
                  for m in k[sprache].finditer(text) if _einheit_bei(text, m.end())[0] is None)


def _zeichen_fremd(text):
    """(Kuerzel, Formelzeichen) eines Textes: Woerter mit mindestens zwei
    Grossbuchstaben (TMA, ISO, PA6, keine Einheit wie MPa) und Woerter mit
    griechischen Buchstaben."""
    woerter = re.findall(r"[^\W_]+", text or "")
    formel = {w for w in woerter if _GRIECHISCH.search(w)}
    kuerzel = {w for w in woerter if 2 <= len(w) <= 8 and sum(c.isupper() for c in w) >= 2
               and w.lower() not in _EINHEITEN_FREMD and w not in formel}
    return kuerzel, formel


def _wort_stellen(wort, text):
    if wort not in text:
        return []
    return [m.start() for m in re.finditer(r"(?<![^\W_])%s(?![^\W_])" % re.escape(wort), text)]


# Ein Wert in diesem Zusammenhang ist nicht die Pruefbedingung: Auf der
# Nachbarseite sperrt er, wenn die Aussage den Zusammenhang nicht selbst nennt.
_ZUSAMMENHANG = ((re.compile(r"(?i)calibrat"), re.compile(r"kalibri")),
                 (re.compile(r"(?i)\breference"), re.compile(r"referenz")),
                 (re.compile(r"(?i)\bexample|\be\.\s?g\.|for instance"), re.compile(r"beispiel|z\.\s?b\.")))


def _groesse_vor(stellen, werte, pos):
    """Die Groesse direkt vor dem Wert an pos im selben Satz, ohne Wert dazwischen - oder None."""
    vor = [st for st in stellen if st[1] <= pos]
    if not vor:
        return None
    g = max(vor, key=lambda st: st[1])
    return None if any(g[1] <= w[3] < pos for w in werte) else g[2]


def _widerspricht_wert(satz, txt):
    """Traegt txt einen Messwert in einer Einheit der Aussage, der keinem Wert
    der Aussage entspricht (anderer Nennwert)? Dann widerspricht die Seite."""
    soll = {}
    for _art, z, e, _p in _wertangaben(satz):
        soll.setdefault(e, set()).add(z[0])
    return any(e in soll and z[0] not in soll[e] for _art, z, e, _p in _wertangaben(txt or ""))


def _fremdsprachig_belegt(satz, seiten, seite, noetig, nachbar=False):
    """Deckt die genannte ENGLISCHE Seite eine deutsche Aussage ueber ihre
    sprachunabhaengigen Zeichen?

    Verlangt, in EINEM Satz der Seite und hoechstens _FENSTER Zeichen weit:
    jeder Messwert der Aussage mit seiner Einheit (Toleranz und Bereich nur
    als Paar, der Nennwert einer Toleranz auch allein), jedes Kuerzel und
    Formelzeichen. Kuerzel auf mindestens der Haelfte der Seiten (Kopfzeile,
    Thema des Dokuments) sind keine Angabe der Aussage und zaehlen nicht.
    Nennt die Aussage eine Groesse aus _GROESSEN und nennt der Satz der Seite
    beim Wert eine, muss es dieselbe sein. Jede Zahl muss auf der Seite
    stehen. Genug sind zwei Messwerte (ein Paar zaehlt zwei).

    Dritte Runde: "Methode B: Praezision 4,26 %" galt auf "method A
      ... 4,26 % ... method B ... 7,15 %". Nennt die Aussage eine Kennung
      (Methode A, Probe 3, Charge 12), muss beim Wert der Seite dieselbe
      stehen."""
    if not seite or not 0 < seite <= len(seiten):
        return False
    txt = seiten[seite - 1] or ""
    werte = _wertangaben(satz)
    zahl = sum(1 if art == "wert" else 2 for art, _z, _e, _p in werte)
    einzeln = zahl == 1
    if not zahl:
        return False
    besitzer = _zuordnung(satz, werte, _groessen(satz, 1))
    if einzeln and besitzer[0] is None:
        return False
    if nachbar and any(b is None for b in besitzer):
        return False
    kennung_satz = _kennungen(satz, 1)
    kennung = [_groesse_bei(kennung_satz, w[3]) for w in werte]
    if not _englische_seite(txt):
        return False
    woerter = re.findall(r"[a-z]+", _umlaut_flach(satz))
    if sum(w in _WOERTER_EN for w in woerter) > sum(w in _WOERTER_DE for w in woerter):
        return False
    if not _zahlen_auf_seite(noetig, seiten, seite):
        return False
    kuerzel, formel = _zeichen_fremd(satz)
    thema = {}

    def _thema(k):
        if k not in thema:
            thema[k] = len(seiten) >= 3 and 2 * sum(bool(_wort_stellen(k, s or "")) for s in seiten) >= len(seiten)
        return thema[k]

    grenzen = [0] + [m.end() for m in fadenfrage._FUND_SATZENDE.finditer(txt)] + [len(txt)]
    for a, b in zip(grenzen, grenzen[1:]):
        stueck = txt[a:b]
        werte_s = _wertangaben(stueck)
        if not werte_s:
            continue
        if nachbar and any(fremd.search(stueck) and not eigen.search(_umlaut_flach(satz))
                           for fremd, eigen in _ZUSAMMENHANG):
            continue
        groesse_s = _zuordnung(stueck, werte_s, _groessen(stueck, 2), danach=not einzeln)
        if nachbar:
            stellen = _groessen(stueck, 2)
            groesse_s = [_groesse_vor(stellen, werte_s, w2[3]) for w2 in werte_s]
        kennung_s = _kennungen(stueck, 2) if kennung_satz else []
        pflicht = []
        for (art, z, e, _p), soll, soll_k in zip(werte, besitzer, kennung):
            pos = [p2 for (art2, z2, e2, p2), g in zip(werte_s, groesse_s)
                   if e2 == e and (z2 == z and art2 == art or art == "wert" and art2 == "toleranz" and z2[0] == z[0])
                   and (soll is None or g == soll or g is None and not einzeln and not nachbar)
                   and (soll_k is None or _groesse_bei(kennung_s, p2) == soll_k)]
            if not pos:
                break
            pflicht.append(pos)
        else:
            for k in sorted(kuerzel | formel):
                pos = _wort_stellen(k, stueck)
                if pos:
                    pflicht.append(pos)
                elif k in formel or not _thema(k):
                    break
            else:
                if any(all(any(s <= p <= s + _FENSTER for p in pos) for pos in pflicht)
                       for s in {p for pos in pflicht for p in pos}):
                    return True
    return False


def _messwerte_zahl(satz):
    """Wie viele Messwerte die Aussage nennt; ein Paar (Toleranz, Bereich) zaehlt zwei."""
    return sum(1 if art == "wert" else 2 for art, _z, _e, _p in _wertangaben(satz))


def _fremdsprachig_offen(satz, seiten, seite, noetig):
    """Traegt die genannte ENGLISCHE Seite eine deutsche Aussage OHNE Messwert
    wenigstens in ihren Fachwoertern?

    Das Urteil ist hoechstens "offen" ("Seite nicht bestaetigt"), nie belegt:
    Woerter erkennen das Dokument, nicht die Aussage. Verlangt: keine
    Messwerte (die prueft nur _fremdsprachig_belegt), jede Zahl auf der Seite,
    mindestens zwei Fachwoerter aus _FACHWOERTER in englischer Entsprechung
    auf der Seite - ohne Themenwoerter, die auf der Haelfte der Seiten stehen."""
    if not seite or not 0 < seite <= len(seiten) or _messwerte_zahl(satz):
        return False
    txt = seiten[seite - 1] or ""
    if not _englische_seite(txt):
        return False
    flach = _umlaut_flach(satz)
    if _VERNEINUNG.search(flach):
        return False
    woerter = re.findall(r"[a-z]+", flach)
    if sum(w in _WOERTER_EN for w in woerter) > sum(w in _WOERTER_DE for w in woerter):
        return False
    if not _zahlen_auf_seite(noetig, seiten, seite):
        return False
    gedeckt = {g for g, de, en in _FACHWOERTER
               if de.search(flach) and en.search(txt) and not _fachwort_thema(seiten, g, en)}
    return len(gedeckt) >= 2


_VERNEINUNG = re.compile(r"\b(?:nie|niemals|nicht|kein\w*|keinesfalls|weder|ausschliesslich|nur|lediglich)\b")
_FACHWORT_THEMA = {}


def _fachwort_thema(seiten, g, en):
    """Steht das Fachwort auf mindestens der Haelfte der Seiten (ab drei)? Je
    Dokument und Fachwort einmal gerechnet und gemerkt."""
    if len(seiten) < 3:
        return False
    schl = (len(seiten), hash(tuple(seiten)))
    doku = _FACHWORT_THEMA.get(schl)
    if doku is None:
        if len(_FACHWORT_THEMA) >= 64:
            _FACHWORT_THEMA.clear()
        doku = _FACHWORT_THEMA[schl] = {}
    if g not in doku:
        doku[g] = 2 * sum(bool(en.search(s or "")) for s in seiten) >= len(seiten)
    return doku[g]


def _kopfzahlen(seiten, zahlen_je_seite, werte):
    """Die Zahlen aus `werte`, die keine Angabe der Seite sind: aus Kopf- und
    Fusszeilen (_randzeilen), Kennungen vom Deckblatt und Zahlen auf
    mindestens der Haelfte der Seiten. Erst ab drei Seiten.
    Ohne `zahlen_je_seite` wird jede Zahl einzeln gesucht."""
    if len(seiten) < 3 or not werte:
        return set()
    rand = _randzeilen(seiten)
    aus = set()
    for txt in seiten:
        txt = (txt or "").strip()
        for z in {txt.split("\n", 1)[0], txt.rsplit("\n", 1)[-1]}:
            if _randform(z) in rand:
                aus |= _zahlen(z)
    for k in _KENNUNG_ZAHL.findall(seiten[0] or ""):
        for teil in k.split("-"):
            aus |= _zahlen(teil)
    for z in werte - aus:
        if zahlen_je_seite is None:
            muster = re.compile(r"(?<!\d)%s(?!\d)" % re.escape(z))
            n = sum(bool(muster.search(t or "")) for t in seiten)
        else:
            n = sum(z in s for s in zahlen_je_seite)
        if 2 * n >= len(seiten):
            aus.add(z)
    return aus & werte


def _belegurteil(name, satz, bevorzugt=None):
    """('belegt', seite) | ('offen', None) | ('nein', None) | (None, None).

      belegt - eine Seite deckt die Aussage, und jede Zahl steht im Dokument;
               ODER mindestens zwei Messwerte (einer dreistellig) stehen
               zusammen auf einer Seite
      offen  - mindestens 4 Vergleichswoerter und 3 Fachwoerter, eine Seite
               traegt 3 der Fachwoerter und deckt >= 15 %, jede Zahl steht
               im Dokument - aber keine Seite erreicht die 25 %
      nein   - alles andere
    Die Anzeige sagt bei "offen" nur "Seite nicht bestaetigt", nicht
    "sinngemaess": Umschreibung und Widerspruch sind so nicht zu trennen.
    None, wenn es keine Seitentexte gibt - unpruefbar heisst schweigen.
    Ebenso ohne Textebene.
    Aussagen unter 25 Zeichen sind nur ueber "Feld: Wert" belegt.
    """
    try:
        _sch, seiten = _seitentexte_von(name)
    except Exception:
        seiten = []
    urteil, seite = _belegurteil_seiten(name, satz, bevorzugt, seiten)
    if urteil == "belegt" and seite and 0 < seite <= len(seiten) \
            and _fremde_namen(satz, seiten[seite - 1], name):
        return "nein", None
    if urteil == "belegt" and seite and 0 < seite <= len(seiten) \
            and _wert_nur_fuer_kennung(satz, seiten[seite - 1]):
        return "offen", None
    return urteil, seite


def _belegurteil_seiten(name, satz, bevorzugt, seiten):
    """Das Urteil von _belegurteil ueber die schon gelesenen Seiten."""
    if not seiten or _ohne_textebene(seiten):
        return None, None
    zahlen_je_seite = [_zahlen(txt) for txt in seiten]
    im_dokument = set().union(*zahlen_je_seite)
    if _zahlen(satz) - im_dokument:
        return "nein", None
    noetig = _noetige_zahlen(name, satz)
    # Kurze Aussagen nur ueber das Formularfeld: "Garantie: 2019 bis 2025" ist
    # nicht belegt, nur weil beide Jahre irgendwo auf der Seite stehen.
    if len(satz) < 25:
        feld_seite = _formularfeld_seite(satz, seiten, bevorzugt)
        return ("belegt", feld_seite) if feld_seite is not None else ("nein", None)
    try:
        deckung = _wortdeckung(seiten, satz)      # EIN Durchlauf, s. u.
    except Exception:
        deckung = (set(), None, 0.0)
    seite = _wortseite(deckung, bevorzugt)
    wortseite_ohne_zahl = False
    rand = _randzeilen(seiten) if seite is not None else set()
    if seite is not None and not _zahlen_auf_seite(noetig, seiten, seite, rand):
        wortseite_ohne_zahl = True
        seite = next((i for i in sorted(deckung[0])
                      if _zahlen_auf_seite(noetig, seiten, i, rand)), None)
    if seite is not None:
        return "belegt", seite
    werte = {z for z in _zahlen(satz) if _ziffern(z) >= 2}
    echt = werte - _kopfzahlen(seiten, zahlen_je_seite, werte) if len(werte) >= 2 else werte
    if len(echt) >= 2 and max(_ziffern(z) for z in echt) >= 3:
        treffer = [i for i, z in enumerate(zahlen_je_seite, 1) if werte <= z]
        if treffer:
            return "belegt", (bevorzugt if bevorzugt in treffer else treffer[0])
    # Formularfelder ("Projektleitung: Name") und Zahlen an ihrem Bezug sind
    # zu kurz fuer die Schwellen unten, stehen aber woertlich auf der Seite.
    feld_seite = _formularfeld_seite(satz, seiten, bevorzugt)
    if feld_seite is None:
        feld_seite = _zahl_mit_bezug_seite(satz, seiten, bevorzugt)
    if feld_seite is not None:
        return "belegt", feld_seite
    if _fremdsprachig_belegt(satz, seiten, bevorzugt, noetig):
        return "belegt", bevorzugt
    if bevorzugt and 0 < bevorzugt <= len(seiten) and _messwerte_zahl(satz) >= 2 \
            and not _widerspricht_wert(satz, seiten[bevorzugt - 1]):
        for nachbar in (bevorzugt - 1, bevorzugt + 1):
            if 0 < nachbar <= len(seiten) and _fremdsprachig_belegt(satz, seiten, nachbar, noetig, nachbar=True):
                return "belegt", nachbar
    if _fremdsprachig_offen(satz, seiten, bevorzugt, noetig):
        return "offen", None
    if wortseite_ohne_zahl:
        # Die Woerter deckt eine Seite voll, nur die Zahl steht dort nicht:
        # echte Teildeckung, also "Seite nicht bestaetigt" - kein Link.
        return "offen", None
    ziel = _fachwoerter(satz, ab=4, ohne_fuell=False)
    ziel6 = _fachwoerter(satz)
    if len(ziel) < 4 or len(ziel6) < 3:
        return "nein", None
    for txt in seiten:
        if len(ziel6 & _fachwoerter(txt)) >= 3:
            sw = _fachwoerter(txt, ab=4, ohne_fuell=False)
            if len(ziel & sw) / len(ziel) >= 0.15:
                return "offen", None
    return "nein", None


def _kundenordner(name):
    """(Bereich, Kundenordner) eines Dokuments - oder None.

    Abgelesen am echten Pfad: <eingang>/<bereich>/<stufe>/<kunde>/.../datei.
    Liegt die Datei ohne Kundenordner direkt in der Stufe, gibt es keinen
    Kunden - dann None, und es wird nichts umgezogen.
    """
    try:
        sch = _pdf_schluessel(name)
        if not sch:
            return None
        pfad = PDFS.get(sch)
        if not pfad:
            stamm = sch[:-4] if sch.lower().endswith(".pdf") else sch
            pfad = pdfstelle.pdf_pfad(stamm)
        if not pfad:
            return None
        teile = os.path.relpath(pfad, pdfstelle.EINGANG).split(os.sep)
    except Exception:
        return None
    if len(teile) < 4 or teile[0] == "..":
        return None
    return (teile[0], teile[2])


def _quelle_umziehen(k, satz, gelesen):
    """(anderes_dokument, seite) - oder (None, None).
    """
    eigen = _kundenordner(k)
    if not eigen:
        return None, None
    for d in gelesen or []:
        if d == k or _kundenordner(d) != eigen:
            continue
        try:
            urteil, _s = _belegurteil(d, satz)
            seite = (_s if urteil == "belegt"
                     and _verifizierte_seite(d, satz, bevorzugt=_s) == _s else None)
        except Exception:
            continue
        if seite is not None:
            return d, seite
    return None, None


# Die Fehlanzeige von bestand_durchsuchen (_werkzeug_innen): die Suche lief und fand keine Stelle.
_KEINE_STELLE = re.compile(r"Zu '.*' keine belegte Stelle in den \d+ Dokumenten des Bereichs\.", re.S)


_UNGEPRUEFT = re.compile("\ue030([^\ue030\ue031\ue032]*)\ue031(\\d+)\ue032")


def _ungeprueft_klammer(name, seite, liste=None):
    """Platzhalter der schlichten Klammer; liste (Hauptweg) sammelt (Name, Seite) fuer den Kurznamen."""
    if liste is not None:
        liste.append((name, int(seite)))
    return "\ue030%s\ue031%d\ue032" % (name, int(seite))


def _schlicht_kuerzen(text, schlicht, kurz, titel):
    """R12: die schlichten Klammern DIESER Antwort ("(Name, S. n)", nie nachgeschlagen) bekommen den Kurznamen -
    gezielt, nicht ueber fadenfrage.kurz_beschriften: eine Klammer des Modells bleibt dort, wie sie ist (der
    Rueckbau unterscheidet sie sonst nicht). (Text, Legendenzeilen fuer die Namen, die nur hier stehen)."""
    paare = set()
    for name, seite in dict.fromkeys(schlicht or []):
        k = (kurz or {}).get(name)
        if not k or k == name:
            continue
        text = text.replace("(%s, S. %d)" % (name, seite), "(%s, S. %d)" % (k, seite))
        paare.add((k, (titel or {}).get(name) or name))
    return text, fadenfrage.legende_zeilen(sorted(paare, key=lambda x: x[0].lower()))


def _ungeprueft_aufloesen(text):
    return _UNGEPRUEFT.sub(lambda m: "(%s, S. %s)" % (m.group(1), m.group(2)), text or "")


def _ohne_seitenansicht(dok, zwischen=None):
    if zwischen is not None:
        if dok not in zwischen:
            zwischen[dok] = _ohne_seitenansicht(dok)
        return zwischen[dok]
    try:
        sch = _pdf_schluessel(dok)
        pfad = PDFS.get(sch) if sch else None
        if pfad and str(pfad).lower().endswith(".pdf") and os.path.exists(pfad):
            return False
        _sch, seiten = _belegquelle(dok)
    except Exception:
        return False
    return not seiten


def _vermerk_link(dok, seite):
    try:
        sch, seiten = _belegquelle(dok)
    except Exception:
        return None
    if not sch or not (0 < int(seite) <= len(seiten or [])):
        return None
    return "/stelle?dok=%s&seite=%d" % (quote(str(sch), safe=""), int(seite))


def vergleich_belege_pruefen(text, dokumente, aufloesen=True):
    """(Text, Zaehlung) - jede Belegklammer "(Titel, S. n)" des Vergleichs
    durch _belegurteil, wie im Pruefweg."""
    zahl = {"belegt": 0, "nein": 0, "offen": 0, "ungeprueft": 0}
    rang = {"belegt": 0, "offen": 1, "nein": 2, None: 3}
    for titel, (schluessel, _seiten) in (dokumente or {}).items():
        def _ziel(n, schluessel=schluessel, _seiten=_seiten):
            return ("/stelle?dok=%s&seite=%d" % (quote(str(schluessel), safe=""), n)
                    if schluessel and 0 < n <= len(_seiten or []) else None)
        text = re.sub(r"(\(\s*%s)%s(?=\s*,\s*S)" % (re.escape(titel), fusszeile.DECKBLATT_MUSTER.pattern),
                      r"\1", text or "")
        muster = re.compile(r"\(\s*%s\s*,\s*S\.?\s*(\d{1,4})\s*\)" % re.escape(titel))

        def _klammer(m, schluessel=schluessel, titel=titel, quelle=text):
            if quelle[:m.start()].rstrip().endswith(("“", "\"", "”")):
                return m.group(0)
            n = int(m.group(1))
            anfang = quelle.rfind("\n", 0, m.start()) + 1
            zeile = quelle[anfang:m.start()]
            zeilenname = ""
            if zeile.lstrip().startswith("|"):
                satz = zeile.rsplit("|", 1)[-1]
                zellen = zeile.strip().strip("|").split("|")
                if len(zellen) >= 2:
                    zeilenname = re.sub(r"\s+", " ", re.sub(r"\(?\d+(?:[.,]\d+)*\)?", " ",
                                                            zellen[0])).strip(" *_")
            else:
                satz = fadenfrage._satz_davor(quelle, m.start())
            # Eine fruehere Klammer in derselben Zelle gehoert nicht zur Aussage.
            satz = re.split(r"\([^()]*S\.\s*\d{1,4}[^()]*\)", satz)[-1]
            satz = re.sub(r"^(?:[-*•]|\d{1,2}[.)])\s+", "", satz.strip()).strip(" *:„“\"")
            versuche = ([zeilenname + ": " + satz] if zeilenname else []) + [satz]
            urteil, seite = None, None
            for v in versuche:
                try:
                    u, s_ = _belegurteil(schluessel, v, bevorzugt=n)
                except Exception:
                    traceback.print_exc(file=sys.stderr)
                    u, s_ = None, None
                if v is versuche[0] or rang[u] < rang[urteil]:
                    urteil, seite = u, s_
                if urteil == "belegt":
                    break
            if urteil is None:
                zahl["ungeprueft"] += 1
                return _ungeprueft_klammer(titel, n)              # R12: nie nachgeschlagen
            if _zu_kurz(schluessel, satz, urteil):
                zahl["ungeprueft"] += 1
                return _ungeprueft_klammer(titel, n)              # R12: zu kurz fuer ein Urteil
            if urteil == "belegt":
                zahl["belegt"] += 1
                return "(%s, S. %d)" % (titel, seite)
            zahl[urteil] += 1
            return fusszeile.vermerk(titel, n, "offen" if urteil == "offen" else "nein", link=_ziel(n))
        text = muster.sub(_klammer, text or "")
    # aufloesen=False: der Aufrufer verlinkt noch (verlinken_mehrfach) und loest danach selbst auf.
    return (_ungeprueft_aufloesen(text) if aufloesen else text), zahl


def _vergleich_fuss(zahl, ok=0, nein=0, text=""):
    return fusszeile.belegzeile(*fusszeile.belegzaehlung(
        zahl.get("belegt", 0) + ok + nein, zitat_nicht_gefunden=nein, nicht_belegt=zahl.get("nein", 0),
        seite_offen=zahl.get("offen", 0), ungeprueft=zahl.get("ungeprueft", 0)), ungeprueft=zahl.get("ungeprueft", 0),
        fehlanzeige=gespraechsmodus.enthaelt_fehlanzeige(text))


def _pruefnamen(namen, zusatz=""):
    """Die Dokumente, in denen veredele Zitate suchen darf.
    """
    roh = list(namen or [])
    roh += re.findall(r"(?m)^\[([^\],]+)", zusatz or "")
    try:
        BESTAND.aktualisiere()          # einmal, nicht je Name
        doppelt = {veredeln.Bestand._titel_aus(d)
                   for d in (getattr(BESTAND, "doppelte", None) or [])}
    except Exception:
        doppelt = set()
    aus = []
    for t in roh:
        t = (t or "").strip()
        if not t:
            continue
        for n in (t, bestandsschluessel(t, nachladen=False, eindeutig=True)):
            # Ein Titel, den der Bestand doppelt fuehrt (gleicher Name in
            #   zwei Bereichen), wird nicht freigegeben: hol() liefert dann
            #   die zuerst sortierte Akte, womoeglich die fremde.
            if n and n not in aus and n not in doppelt:
                aus.append(n)
    return aus


def _verlinkbar_ergaenzen(beruehrt, zum_verlinken):
    """Belegt geprueften Dokumenten ihren Sprung geben.
    """
    for lesbar, dok in (zum_verlinken or {}).items():
        if lesbar in beruehrt:
            continue
        try:
            sch, seiten = _belegquelle(dok)
        except Exception:
            continue
        if sch:
            beruehrt[lesbar] = (sch, seiten)


AUSFALL_HINWEIS = ("⚠ *Die Belegprüfung ist bei dieser Antwort ausgefallen. "
                   "Belege und Zitate sind nicht geprüft; stell die Frage noch "
                   "einmal oder prüf die Stellen selbst im Original.*")


def pruefung_ausgefallen(text):
    """Die Antwort mit sichtbarer Warnung, wenn die Pruefung abgestuerzt ist.
    """
    text = text or ""
    if AUSFALL_HINWEIS in text:
        return text
    return text + "\n\n" + AUSFALL_HINWEIS


def nennungshinweis(anzahl):
    """Was der kursive Verweis bedeutet - einmal unter der Antwort."""
    if not anzahl:
        return ""
    # Keine Sternchen im Satzinneren: Markdown zerlegt eine kursive Zeile
    # am naechsten Paar, und der Hinweis stuende halb kursiv da.
    # Gekuerzt: Der alte Text erklaerte, was ein kursiver
    #   Verweis ist - ein Gestaltungsmittel, nicht die Sache. Wichtig ist
    #   nur, was er BEDEUTET: dort wurde nichts nachgeschlagen.
    # "N Verweise ohne Seitenzahl" benannte eine Eigenschaft
    #   statt der Sache - niemand wusste, welche Verweise gemeint sind.
    # "kursiv" beschrieb die Schriftart, nicht die Sache - die
    #   kursiven Verweise waren im Text kaum zu erkennen.
    return ("*%d %s im Text %s im Original nachgeschlagen und verlinkt.*"
            % (anzahl, "Quellenangabe" if anzahl == 1 else "Quellenangaben",
               "ist" if anzahl == 1 else "sind"))


def zusammenfassungs_fuss(titel, gesamt, gelesen, auftrag=False):
    """Der ehrliche Fuss unter einer Zusammenfassung.

    Frueher stand dort "Zusammenfassung des vollstaendigen
    Dokuments" - auch dann, wenn der Mittelteil ausgelassen war. Bei
    DS-00-000 war das nur ein kleiner Teil des Dokuments, als
    Ganzes ausgegeben. Wer den Zusatz ueberliest, haelt sie fuer
    vollstaendig.
    """
    name = assistent._titel_saubern(titel)
    if auftrag and gelesen >= gesamt:
        return ("*Aus dem ganzen Dokument „%s“ (%s Zeichen) erarbeitet, nicht "
                "aus einzelnen Fundstellen. Formuliert vom Sprachmodell.*"
                % (name, fusszeile.zahl(gesamt)))
    anteil = min(99, max(1, int(round(100.0 * gelesen / max(1, gesamt)))))
    if auftrag:
        return ("*Aus „%s“ erarbeitet, aber nur aus %d %% des Texts. Der "
                "Rest ist nicht eingeflossen.*" % (name, anteil))
    if gelesen >= gesamt:
        return ("*Zusammenfassung des ganzen Dokuments „%s“ (%s Zeichen), "
                "nicht einzelner Fundstellen.*" % (name, fusszeile.zahl(gesamt)))
    return ("*Zusammenfassung aus %d %% von „%s“. Der Rest fehlt darin; "
            "frag zu Einzelheiten gezielt nach.*" % (anteil, name))


def nachtraege(art, frage, roh, quellen, modell=None,
               pruefungen=None, geprueft=None):
    """Was unter die gepruefte Antwort gehoert. Liste von Abschnitten.

    KI4KI-NACHTRAG. Drei Faelle, alle als Anhang - der Antworttext bleibt
    unberuehrt:

      Negativfrage: Der Abgleich der Optionen gegen die Fundstellen. Was
      sich nicht belegen laesst, ist die gesuchte Antwort - ausdruecklich
      als Schluss aus dem Nichtfinden gekennzeichnet.

      Auswahlfrage: Der Buchstabe. Frueher antwortete die Anlage
      bei "tex" inhaltlich richtig, benannte aber nie das B - bei einem
      Katalog mit hundert Fragen die halbe Arbeit.

      Ablehnung: Wo nachgesehen wurde. "Keine belastbare Information" ist
      ehrlich, aber eine Sackgasse; der Nutzer kann nicht unterscheiden,
      ob die Suche am Thema vorbeiging oder ob nichts da ist.

    modell ist eine Funktion (Auftrag -> Text) oder None. Ohne sie bleibt
    alles regelbasiert, nur die Zuordnung wird dann seltener eindeutig.
    """
    raus = []
    try:
        optionen = assistent.optionen_finden(frage)
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return raus

    try:
        if art == "negativfrage":
            # Zuerst das Modell fragen. Es hat die Fundstellen gelesen und
            # kann "Einbringen" und "Einarbeiten" als dasselbe erkennen -
            # eine Wortzaehlung kann das nicht und hat schon eine
            # richtige Antwort fuer nicht eindeutig erklaert.
            b = ""
            if optionen and modell and not assistent.ist_ablehnung(roh):
                try:
                    auftrag = assistent.negativ_auftrag(frage, roh, optionen)
                    b = assistent.buchstaben_lesen(modell(auftrag), optionen)
                except Exception:
                    traceback.print_exc(file=sys.stderr)
            if b:
                raus.append(assistent.auswahl_nachtrag(
                    optionen, b,
                    "Gefragt ist, was *nicht* zutrifft. Den Buchstaben hat "
                    "das Sprachmodell aus der belegten Antwort oben "
                    "abgeleitet; bitte am Original gegenprüfen."))
            elif not optionen:
                raus.append(assistent.negativ_ohne_optionen(
                    frage, abgelehnt=assistent.ist_ablehnung(roh)))
            else:
                # Rueckfall auf den Abgleich mit den Fundstellen. Er
                # schweigt, wenn er nichts Eindeutiges findet.
                h = assistent.negativ_schluss(optionen, quellen or [])
                if h:
                    raus.append(h)
        elif optionen and not assistent.ist_ablehnung(roh):
            # Nur wenn ueberhaupt geantwortet wurde. Einen Buchstaben unter
            # eine Ablehnung zu setzen waere die schlimmste Variante:
            # sicher aussehend und unbelegt.
            _b, sicher = assistent.option_zur_antwort(optionen, roh)
            b = [_b] if _b else []
            if not sicher and modell:
                try:
                    auftrag = assistent.auswahl_auftrag(frage, roh, optionen)
                    b = assistent.buchstaben_lesen(modell(auftrag), optionen)
                except Exception:
                    traceback.print_exc(file=sys.stderr)
            raus.append(assistent.auswahl_nachtrag(optionen, b))
    except Exception:
        traceback.print_exc(file=sys.stderr)

    try:
        h = assistent.trotzdem_gefunden(roh, quellen or [])
        if h:
            raus.append(h)
    except Exception:
        traceback.print_exc(file=sys.stderr)

    # KI4KI-WIDERSPRUCH: Sagt der Fliesstext das Gegenteil seines eigenen
    # Belegs? In einem Fall behauptete eine Antwort "Erhoehung der
    # Materialkosten", waehrend das Zitat darunter - korrekt geprueft -
    # "Verringerung" sagte. Die Belegpruefung schlaegt ZITATE nach und hat
    # den Fliesstext nie dagegen gehalten.
    try:
        if pruefungen and geprueft:
            # Nur der Fliesstext, nicht der Belege-Abschnitt: sonst wird
            # jedes Zitat gegen sich selbst geprueft.
            schnitt = geprueft.find("**Belege**")
            fliess = geprueft[:schnitt] if schnitt > 0 else geprueft
            h = assistent.widerspruchshinweis(fliess, pruefungen)
            if h:
                raus.append(h)
                print("[Widerspruch] Text und Beleg gehen auseinander",
                      file=sys.stderr, flush=True)
    except Exception:
        traceback.print_exc(file=sys.stderr)

    # KI4KI-LUECKE: Aussagen, die eine Quelle NENNEN, aber keine belegen.
    # In einer Antwort standen neun Aussagen; sechs kamen mit
    # Zitat und wurden nachgeschlagen, drei nicht - und sahen im Text
    # genauso aus. Eine Pruefung, die ueber ihre eigenen Luecken schweigt,
    # erzeugt Vertrauen, das sie nicht deckt.
    try:
        if geprueft:
            schnitt = geprueft.find("**Belege**")
            fliess = geprueft[:schnitt] if schnitt > 0 else geprueft
            h = assistent.unbelegt_hinweis(fliess)
            if h:
                raus.append(h)
                print("[Unbelegt] %d Aussage(n) ohne Zitat"
                      % len(assistent.unbelegte_aussagen(fliess)),
                      file=sys.stderr, flush=True)
    except Exception:
        traceback.print_exc(file=sys.stderr)
    return raus


_ANZEIGE_INDEX = {"stand": None, "titel": {}}


def _anzeige_index():
    """Lesbarer Titel -> Menge der Schluessel; neu gebaut nach jedem Einlesen."""
    stand = _PDFS_GENERATION[0]
    if _ANZEIGE_INDEX["stand"] != stand:
        titel = {}
        for k in list(PDFS):
            try:
                t = _anzeigename(k)
            except Exception:
                continue
            titel.setdefault(t, set()).add(k)
        _ANZEIGE_INDEX["titel"], _ANZEIGE_INDEX["stand"] = titel, stand
    return _ANZEIGE_INDEX["titel"]


def _anzeigetitel_eindeutig(stamm):
    """Der lesbare Titel eines Schluessels - nur, wenn er genau dieses eine
    Dokument bezeichnet. Sonst bleibt der Schluessel, damit der Klick in der
    Quellenleiste (/stelle?dok=Titel) immer auf dasselbe Dokument fuehrt."""
    try:
        t = _anzeigename(stamm)
        if t and _anzeige_index().get(t) == {stamm} \
                and _pdf_schluessel_roh(t) in (None, stamm):
            return t
    except Exception:
        pass
    return stamm


def _stelle_schluessel(name):
    """Schluessel fuer /stelle: erst Schluessel und Titel, nachgeladen wird nur ohne Treffer."""
    for s in (_pdf_schluessel_roh(name), _schluessel_zum_anzeigetitel(name)):
        if s and os.path.exists(PDFS.get(s, "")):
            return s
    return _pdf_schluessel(name) or _schluessel_zum_anzeigetitel(name)


def _schluessel_zum_anzeigetitel(titel):
    """Gegenstueck fuer /stelle: eindeutiger lesbarer Titel -> Schluessel."""
    t = (titel or "").strip()
    if not t:
        return None
    try:
        treffer = _anzeige_index().get(t) or set()
    except Exception:
        return None
    return next(iter(treffer)) if len(treffer) == 1 else None


def quellen_veredeln(quellen):
    """Quellenliste auf die Original-PDFs umschreiben.

    AnythingLLM zeigt dort den Namen der eingelesenen Markdown-Fassung
    ("PA-00-000.md"). Fuer einen Wissenschaftler ist das die falsche
    Auskunft - er will die Arbeit, nicht unser Zwischenformat. Also wird
    der Titel auf das PDF samt Seitenzahl umgeschrieben und die Adresse
    des PDFs in den Text vorangestellt.
    """
    for q in quellen:
        titel = q.get("title") or ""
        stamm = titel[:-3] if titel.endswith(".md") else titel
        stamm = _pdf_schluessel(stamm)
        if not stamm:
            continue
        seite = None
        text = q.get("text") or ""
        try:
            dok = BESTAND.hol(stamm + ".md") or BESTAND.hol(stamm)
            for zeile in text.split("\n") if text else []:
                zeile = zeile.strip()
                if len(zeile) < 60:
                    continue
                # Doclings Marke nur als Vermutung nehmen und gegen das
                # PDF pruefen - sonst nennt die Quellenspalte eine andere
                # Seite als der Beleg daneben.
                vermutung = None
                if dok:
                    tr = dok.suche(veredeln._nur_falten(zeile))
                    if tr:
                        vermutung = dok.seite_bei(tr[1])
                echt, _ = pdfstelle.finde_seite(stamm, zeile, vermutung)
                seite = echt or vermutung
                if seite:
                    break
        except Exception:
            pass
        zeige = _anzeigetitel_eindeutig(stamm)
        q["title"] = ("%s.pdf · Seite %d" % (zeige, seite) if seite
                      else "%s.pdf" % zeige)
        adresse = "/pdf/%s%s" % (stamm, "#page=%d" % seite if seite else "")
        q["url"] = adresse
        q["docSource"] = adresse
        kopf = ("Original: %s.pdf%s\n"
                "%s\n\n" % (zeige, ", Seite %d" % seite if seite else "",
                             "-" * 40))
        # Auch der alte Kopf "Original-PDF:" aus gespeicherten Antworten zaehlt.
        if not text.startswith(("Original:", "Original-PDF:")):
            q["text"] = kopf + text
    return quellen


def seite_ergaenzen(seite):
    """Den EINHAENGER in eine ausgelieferte HTML-Seite setzen.
    """
    einhaenger = EINHAENGER.replace("__KI4KI_SPERRE_MS__", "%d" % int(SPERRE_DAUER * 1000))
    if "</body>" in seite:
        return seite.replace("</body>", einhaenger + "</body>", 1)
    return seite + einhaenger


def _thread_benennen_lauf(ws, th, frage, kopf):
    try:
        name = " ".join((frage or "").split())
        if len(name) < 8:
            return
        basis = ZIEL + "/api/workspace/" + ws + "/thread/" + th
        req = urllib.request.Request(basis + "/chats", method="GET")
        for _k in ("Authorization", "Cookie"):
            if kopf.get(_k):
                req.add_header(_k, kopf.get(_k))
        with urllib.request.urlopen(req, timeout=8) as r:
            hist = (json.loads(r.read()) or {}).get("history") or []
        if hist:
            return
        leib = json.dumps({"name": name[:48]}).encode()
        req2 = urllib.request.Request(basis + "/update", data=leib,
                                      method="POST")
        req2.add_header("Content-Type", "application/json")
        for _k in ("Authorization", "Cookie"):
            if kopf.get(_k):
                req2.add_header(_k, kopf.get(_k))
        urllib.request.urlopen(req2, timeout=8).read()
        print("[Thread] benannt (%d Zeichen)" % len(name), file=sys.stderr, flush=True)
    except Exception:
        pass


_SUCH_FUELL = frozenset("""
wer was wie wo wann warum wieso weshalb welche welcher welches welchen welchem
ist sind war waren wird werden wurde wurden hat hatte hatten haben gibt gab gilt gelten steht stehen stand
kann koennen können muss soll man es sich
bei beim im in am an auf aus nach laut fuer für ueber über unter vor zu zum zur mit von vom
der die das den dem des ein eine einen einem einer und oder
hoch niedrig festgestellt feststellen empfiehlt empfohlen empfehlen ursache ursachen grund gruende gründe
nennt nennen sagt sagen laeuft läuft bestimmt bestimmen ermittelt
""".split())


def _nur_beugung(a, b):
    """'deckeln'/'deckel', 'kunststoffen'/'kunststoffe': gleicher Stamm, nur die Endung
    (bis zwei Zeichen) anders - nicht 'probenentnahme'/'proben'."""
    gemeinsam = len(os.path.commonprefix([a, b]))
    return gemeinsam >= 6 and gemeinsam >= max(len(a), len(b)) - 2


# _bestand_durchsuchen ohne Vorgabe: die Bindung kommt aus der Frage allein (vektorsuche.bezug ohne Faden).
_BINDUNG_AUS_FRAGE = object()

# Woerter, um die sich Fassungen desselben Dokuments im Namen unterscheiden ("-Kopie", "-neu", "korrigierter").
_FASSUNGSWORT = re.compile(r"^(?:kopie|copy|neu|new|korr|korrigiert\w*|version|fassung|final|aktualisiert\w*"
                           r"|ueberarbeitet\w*|v\d{1,2})$")


# Fassungswoerter, die eine spaetere Fassung kennzeichnen (bevorzugt), und die einer Kopie (zuletzt).
_FASSUNG_SPAETER = re.compile(r"^(?:neu|new|korr|korrigiert\w*|final|aktualisiert\w*|ueberarbeitet\w*)$")
_FASSUNG_KOPIE = re.compile(r"^(?:kopie|copy)$")


_DOKENDUNG = re.compile(r"(?:\.(?:md|pdf|docx?|odt|ods|odp|rtf|pptx?|xlsx?|xlsm|csv|txt|html?|msg|eml))+$", re.I)


def _platz_schluessel(d, n):
    return (schluessel.abdruck_finden(d or "", PDFS_ABDRUCK) or assistent.kuerzel_von(d) or d, n)


def _fassungsstamm(name):
    """(Stamm, traegt ein Fassungswort?, Vorrang) - der Stamm ist der Name ohne Endung, Kuerzel und Fassungswoerter,
    gleich fuer "Bericht", "Bericht-Kopie", "Bericht-neu". Vorrang: 0 spaetere Fassung (korrigiert, neu ...),
    1 Grundname, 2 Kopie."""
    t = assistent._flach_mit_fugen(assistent.ohne_kuerzel(_DOKENDUNG.sub("", name or "")))
    t = re.sub(r"--[a-z0-9]{6,}$", "", t)
    woerter = [w for w in re.split(r"[-_ .]+", t) if w]
    vorrang = 0 if any(_FASSUNG_SPAETER.match(w) for w in woerter) else \
        2 if any(_FASSUNG_KOPIE.match(w) for w in woerter) else 1
    return ("-".join(w for w in woerter if not _FASSUNGSWORT.match(w)), any(_FASSUNGSWORT.match(w) for w in woerter),
            vorrang)


def _dokumentart(wort):
    if wort.startswith(assistent._VERWALTUNG_TEIL):
        return "verwaltung"
    if wort.startswith(assistent._ERGEBNIS_TEIL) or "bericht" in wort or "protokoll" in wort:
        return "ergebnis"
    return None


def _nur_art_verschieden(stamm_a, stamm_b):
    """Unterscheiden sich zwei Staemme nur um Dokumentart-Woerter derselben Rolle ("kurzbericht" / "bericht")?
    Werkstoff, Charge, Probe oder "alt" im Unterschied: nein."""
    a, b = set(stamm_a.split("-")), set(stamm_b.split("-"))
    arten = {_dokumentart(w) for w in a ^ b}
    return bool(a ^ b) and len(arten) == 1 and None not in arten


def _ohne_fassungen(eintraege, dok=lambda e: e[0], seite=lambda e: e[1], text=lambda e: e[2]):
    gruppen = []
    for i, e in enumerate(eintraege):
        d, n = dok(e), seite(e)
        stamm, fw, vorrang = _fassungsstamm(d)
        auftrag = tuple(re.findall(r"(?<!\d)\d{6}(?!\d)", stamm))
        woerter = set(re.findall(r"\w+", fadenfrage.gefaltet(text(e) or "")))
        glied = (auftrag, n, stamm, fw, woerter, vorrang, i, e)
        for g in gruppen:
            if any(a == auftrag and s == n and (st == stamm or (
                    (f or fw) and a and ws and woerter and _nur_art_verschieden(st, stamm)
                    and len(ws & woerter) >= 0.9 * len(ws | woerter))) for a, s, st, f, ws, _v, _i, _e in g):
                g.append(glied)
                break
        else:
            gruppen.append([glied])
    return [min(g, key=lambda x: (x[5], x[6]))[7] for g in gruppen]


def _namen_mit_fachwort(woerter, namen, kandidaten, hoechstens=8):
    """Dokumente, deren Dateiname ein Fachwort der Frage traegt (gebeugt oder nicht).
    Tragen es mehr als `hoechstens` Namen, nur die mit einer Auftragsnummer der
    Kandidaten; tragen es mehr als 40 (Kundennamen), keine."""
    import wortsuche as _ws
    nummern = {z for k in kandidaten for z in re.findall(r"(?<!\d)\d{6}(?!\d)", k or "")}
    teile, aus = {}, []
    for w in woerter:
        if len(w) < 6:
            continue
        formen = [f for f in _ws._suchformen(w) if len(f) >= 6]
        treffer = []
        for n in namen:
            if n not in teile:
                teile[n] = _ws.titelteile(re.sub(r"\.(md|pdf|docx?|xlsx?)$", "", n, flags=re.I))
            if any(_nur_beugung(f, t) for f in formen for t in teile[n]):
                treffer.append(n)
                if len(treffer) > 40:
                    break
        if len(treffer) > 40:
            continue
        if len(treffer) > hoechstens:
            treffer = [n for n in treffer if nummern & set(re.findall(r"(?<!\d)\d{6}(?!\d)", n))]
            if len(treffer) > hoechstens:
                kp = assistent.katalog_punkte(woerter, treffer)
                treffer = sorted(treffer, key=lambda n: -kp.get(n, 0))
            treffer = treffer[:hoechstens]
        aus += [n for n in treffer if n not in aus]
    return aus


def _such_fuellwort(w):
    w = (w or "").lower()
    return (w in _SUCH_FUELL or w in assistent._UNSPEZIFISCH or w in assistent._FUELLWORT
            or fadenfrage._falte(w).replace(" ", "") in fadenfrage._FRAGEFUELL)


class Griff(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass          # keine Mitschrift der Fragen

    # ---------------------------------------------------------------- Hilfen
    def _koerper(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else None

    def _ist_seite(self):
        """Ist das eine Seite (bekommt unser Skript) oder Beiwerk?

        An der Adresse zu erkennen: etwas mit Dateiendung (.js, .css, .png)
        ist Beiwerk und darf zwischengespeichert werden. Alles andere ist
        eine Seite - und Seiten veraendern wir, also duerfen sie NICHT aus
        dem Zwischenspeicher kommen.
        """
        weg = self.path.split("?")[0].rstrip("/")
        letztes = weg.rsplit("/", 1)[-1]
        return ("." not in letztes) or letztes.lower().endswith(".html")

    def _weiterleiten(self, methode, koerper=None):
        # KI4KI-POSITIVLISTE: destruktive Verwaltungsbefehle abfangen.
        if verwaltungsbefehl(methode, self.path):
            gesperrt = (POSITIVLISTE == "sperren")
            print("[Positivliste] %s %s -> %s"
                  % (methode, self.path.split("?")[0],
                     "GESPERRT" if gesperrt else "nur gemeldet (Standard)"),
                  file=sys.stderr, flush=True)
            if gesperrt:
                self._json({"error": "Gesperrt: Ändernde Admin- und System-Aufrufe sind "
                                     "abgeschaltet (KI4KI_POSITIVLISTE=sperren)."}, code=403)
                return
        if koerper is None:
            koerper = self._koerper()
        req = urllib.request.Request(ZIEL + self.path, data=koerper,
                                     method=methode)
        seite = self._ist_seite()
        for k, v in self.headers.items():
            # Bei SEITEN duerfen die Nachfrage-Kopfzeilen NICHT durch.
            #   Sonst antwortet AnythingLLM mit "304 nicht geaendert" - und
            #   der Browser behaelt seine alte Fassung samt unserem ALTEN
            #   eingespritzten Skript. Genau daran sind VIER
            #   Reparaturen am Kopier-Knopf gescheitert: Sie lagen auf dem
            #   Server und erreichten den Browser nie.
            if seite and k.lower() in ("if-none-match", "if-modified-since"):
                continue
            if k.lower() not in ("host", "content-length", "connection",
                                 "accept-encoding"):
                req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=3600) as r:
                art = (r.headers.get("Content-Type") or "").lower()
                # Die Oberflaeche bekommt unser Skript angehaengt, alles
                # andere (Bilder, Skripte, Daten) fliesst unveraendert.
                if "text/html" in art:
                    daten = r.read()
                    try:
                        seite = seite_ergaenzen(daten.decode("utf-8"))
                        daten = seite.encode("utf-8")
                    except UnicodeDecodeError:
                        pass
                    self._letzter_status = r.status
                    self.send_response(r.status)
                    for k, v in r.headers.items():
                        # ETag und Last-Modified beschreiben die
                        #   ORIGINALSEITE (786 Bytes) - wir senden aber
                        #   unsere veraenderte Fassung (11.715 Bytes). Sie
                        #   durchzureichen verspricht eine Gleichheit, die
                        #   es nicht gibt, und der Browser holt beim
                        #   naechsten Mal nichts Neues.
                        if k.lower() in ("etag", "last-modified",
                                         "cache-control", "expires"):
                            continue
                        if k.lower() not in ("transfer-encoding", "connection",
                                             "content-length"):
                            self.send_header(k, v)
                    self.send_header("Cache-Control",
                                     "no-store, no-cache, must-revalidate")
                    self.send_header("Pragma", "no-cache")
                    self.send_header("Content-Length", str(len(daten)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(daten)
                    return
                self._letzter_status = r.status
                self.send_response(r.status)
                for k, v in r.headers.items():
                    if k.lower() not in ("transfer-encoding", "connection",
                                         "content-length"):
                        self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                while True:
                    stueck = r.read(16384)
                    if not stueck:
                        break
                    self.wfile.write(stueck)
                    self.wfile.flush()
        except urllib.error.HTTPError as e:
            daten = e.read()
            self._letzter_status = e.code
            self.send_response(e.code)
            for k, v in e.headers.items():
                if k.lower() not in ("transfer-encoding", "connection",
                                     "content-length"):
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(daten)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(daten)
        except Exception as e:
            print("[Weiterleiten] nicht erreichbar: %s" % e, file=sys.stderr, flush=True)
            self._fehler(502, TEXT_NICHT_ERREICHBAR)

    ANMELDUNG_TEXT = ("Deine Anmeldung ist abgelaufen. Lade die Seite neu (F5), "
                      "melde dich an und stell die Frage noch einmal.")
    ANMELDUNG_JSON = "Anmeldung fehlt oder ist abgelaufen."
    _abweisung_gesendet = False

    def _bereich_abweisen(self):
        """Antwort, wenn bereich_sichtbar nein sagt."""
        if zugang_grund(self.path, self.headers) == "anmeldung":
            if (self.path or "").split("?")[0].rstrip("/").endswith("stream-chat"):
                try:
                    self._sende_strom([{"type": "textResponseChunk", "textResponse": self.ANMELDUNG_TEXT,
                                        "sources": [], "close": True, "error": False}])
                except Exception:
                    pass            # Tab schon zu - wie _json: Schreibfehler schlucken
                return
            self._json({"error": self.ANMELDUNG_JSON}, code=401)
        else:
            self._json({"error": "Workspace does not exist."}, code=404)
        self._abweisung_gesendet = True

    def _json(self, koerper, code=200, kopf=None):
        """Eine JSON-Antwort schicken - mit Laengenangabe, sonst wartet der
        Browser auf ein Ende, das nie kommt. kopf: weitere Kopfzeilen."""
        daten = json.dumps(koerper, ensure_ascii=False).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(daten)))
            for k, v in (kopf or {}).items():
                self.send_header(k, v)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(daten)
        except Exception:
            pass

    def _oberflaeche_fehler(self, e):
        """AnythingLLM nicht erreichbar: lesbarer Satz, der volle Text ins Protokoll."""
        print("[Oberflaeche] nicht erreichbar: %s" % e, file=sys.stderr, flush=True)
        self._fehler(502, TEXT_NICHT_ERREICHBAR)

    def _fehler(self, code, text):
        daten = json.dumps({"error": text[:300]}, ensure_ascii=False).encode("utf-8", "backslashreplace")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(daten)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(daten)
        except Exception:
            pass

    # ------------------------------------------------------------ PDF-Ausgabe
    def _pdf(self, name):
        """Quell-PDF ausliefern - nur was in der Liste steht.

        Der Name wird nachgeschlagen, nie zu einem Pfad zusammengesetzt.
        Damit laufen Pfad-Tricks ins Leere.
        """
        name = _stamm(name)
        pfad = PDFS.get(_pdf_schluessel(name) or "")
        if not pfad or not os.path.exists(pfad):
            # Kein PDF: die Originaldatei (Excel, Word, ...) aus dem Archiv
            # eines Bereichs - nachgeschlagen ueber den Stamm, nie als Pfad
            # zusammengesetzt.
            pfad = _archivdatei(name)
        if not pfad or not os.path.exists(pfad):
            _beleg_tor("/pdf", "weder PDF noch Originaldatei", name)
            self._fehler(404, "Dieses Dokument liegt nicht vor.")
            return
        # KI4KI-TOR-PDF: Angemeldet zu sein genuegt nicht. Das Dokument
        # muss in einem Bereich dieser Anmeldung liegen - sonst kam ein
        # Konto ohne jede Zuweisung an das vollstaendige PDF, sobald es den
        # Namen kannte. Antwort wie bei einem unbekannten Namen.
        if not dokument_erlaubt(name, self.headers):
            _beleg_tor("/pdf", "kein Recht", name)
            self._fehler(404, "Dieses Dokument liegt nicht vor.")   # wortgleich mit "unbekannt"
            return
        try:
            with open(pfad, "rb") as fh:
                daten = fh.read()
        except OSError as e:
            print("[PDF] Datei nicht lesbar: %s" % e, file=sys.stderr, flush=True)
            self._fehler(500, "Die Datei lässt sich nicht öffnen. Bitte dem Betreiber melden.")
            return
        import mimetypes
        typ = "application/pdf" if pfad.lower().endswith(".pdf") else \
            (mimetypes.guess_type(pfad)[0] or "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(daten)))
        self.send_header("Content-Disposition",
                         '%s; filename="%s"' % ("inline" if typ == "application/pdf" else "attachment",
                                                os.path.basename(pfad).replace('"', "")))
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(daten)

    # ----------------------------------------------------------- Chat abfangen
    def _chat(self):
        print("[Chat] %s" % self.path, file=sys.stderr, flush=True)
        koerper = self._koerper()
        try:
            frage = (json.loads(koerper or b"{}") or {}).get("message") or ""
        except Exception:
            frage = ""
        self._takt("koerper")
        # KI4KI-ANHANG-WEG-A: frisch angehaengte Datei -> direkt daraus antworten
        # Bereich zuerst: Kein Hook darf Titel oder Inhalte liefern, bevor
        # feststeht, dass AnythingLLM diesen Bereich dieser Anmeldung gibt.
        if re.match(r"^/api/(?:v1/)?workspace/", self.path or "") and not bereich_sichtbar(self.path, self.headers):
            self._bereich_abweisen()
            return
        self._takt("bereich_sichtbar")
        # Die Gespraechssperre gilt fuer jeden Weg, auch die schnellen.
        if not self._sperre_nehmen(frage):
            return
        self._takt("sperre")
        try:
            self._faden_taufen(frage)
        except Exception:
            pass
        self._takt("faden_taufen")
        try:
            frage = self._offene_frage(frage) or frage
        except Exception:
            traceback.print_exc(file=sys.stderr)
        try:
            if self._rueckfrage_wahl(frage):
                return
        except Exception:
            traceback.print_exc(file=sys.stderr)
        self._takt("rueckfrage_wahl")
        try:
            if self._anhang_antwort(frage):
                return
        except Exception:
            traceback.print_exc(file=sys.stderr)
        self._takt("anhang_antwort")
        # K2: "Falsche Quelle: ..." / "Feedback: ..." als Chatzeile - landet im
        #   Protokoll und in /rueckmeldungen, nicht beim Modell.
        _rm = _RUECKMELDUNG_CHAT.match(frage or "")
        if _rm:
            try:
                gespraech_k = GESPRAECHE.kennung(self.path, self.headers)
                lf = GESPRAECHE.letzte_frage(gespraech_k)
                pruefprotokoll.schreibe(
                    art="rueckmeldung",
                    konto=pruefprotokoll.pseudonym(pruefprotokoll.konto_aus(self.headers)),
                    bereich=(re.match(r"^/api/(?:v1/)?workspace/([^/]+)", self.path or "") or [None, None])[1]
                    if re.match(r"^/api/(?:v1/)?workspace/([^/]+)", self.path or "") else None,
                    bewertung="falsche Quelle" if re.search(r"quelle|beleg", frage, re.I) else "nicht hilfreich",
                    text=_rm.group(1).strip()[:600], faden=gespraech_k.split("|")[1] if "|" in gespraech_k else None,
                    frage_original=lf[0] if lf else None)
                _text = ("Danke, deine Rückmeldung ist gespeichert%s. Der Betreiber sieht sie in der "
                         "Rückmeldungsliste. Wenn du willst, schreib mir, was richtig wäre, dann suche "
                         "ich noch einmal."
                         % (" als „falsche Quelle“" if re.search(r"quelle|beleg", frage, re.I) else ""))
                self._direkt_senden("meta", frage, _text)
                print("[Rueckmeldung] Chat (%d Zeichen)" % len(_rm.group(1)), file=sys.stderr, flush=True)
                return
            except Exception:
                traceback.print_exc(file=sys.stderr)
        try:
            if self._rolle_antwort(frage) or self._kategorie_antwort(frage):
                return
        except Exception:
            traceback.print_exc(file=sys.stderr)
        self._takt("rolle_kategorie")
        # 'Tu das Dokument raus' / Vergleich zweier Dokumente / 'Zeig Bild 2.1' - ohne Modell
        try:
            if self._leerer_bereich(frage):
                return
        except Exception:
            traceback.print_exc(file=sys.stderr)
        self._takt("leerer_bereich")
        try:
            _weg = self._faden_raus(frage)
            if _weg and len(re.sub(r"[^\wäöüÄÖÜß]+", " ", frage).split()) <= 8:
                self._direkt_senden("meta", frage, "%s ist nicht mehr ausgewählt. Die nächste Frage durchsucht wieder alle Dokumente in diesem Bereich." % assistent._titel_saubern(_weg))
                return
            self._takt("faden_raus")
            if self._fundstellen_vorab(frage):
                return
            self._takt("fundstellen_vorab")
            if self._vergleich_vorab(frage):
                return
            self._takt("vergleich_vorab")
            if self._bild_vorab(frage):
                return
            self._takt("bild_vorab")
            if self._fakten_vorab(frage):
                return
            self._takt("fakten_vorab")
            if self._dokument_rueckfrage(frage):
                return
            self._takt("dokument_rueckfrage")
        except Exception:
            traceback.print_exc(file=sys.stderr)
        try:
            if self._meta_antwort(frage):
                return
        except Exception:
            traceback.print_exc(file=sys.stderr)
        self._takt("meta_antwort")
        try:
            if self._pruefung_antwort(frage):
                return
        except Exception:
            traceback.print_exc(file=sys.stderr)
        self._takt("pruefung_antwort")
        try:
            if self._bestand_vorab(frage):
                return
        except Exception:
            traceback.print_exc(file=sys.stderr)
        self._takt("bestand_vorab")
        # STUFE 2 (ARCHITEKTUR-GESPRAECH §4): Das Modell fuehrt das Gespraech
        #   selbst - mit Werkzeugen und dem ganzen Faden. Faellt es aus, laeuft
        #   der bisherige Weg (Absicht/Regeln) weiter.
        if gespraechsmodus.AN and not assistent.export_frage(frage):
            try:
                if self._gespraech_antwort(frage):
                    return
            except Exception:
                traceback.print_exc(file=sys.stderr)
                try:
                    GESPRAECHE.merken(GESPRAECHE.kennung(self.path, self.headers), frage, "gespraech",
                                      antwort="", offen=True, pruefungsschritt=True)
                except Exception:
                    pass
                if getattr(self, "_strom_offen", False):
                    # Der Antwortkopf ist schon raus - ein zweiter Weg wuerde einen
                    # zweiten HTTP-Kopf in den laufenden Strom schreiben (Antwort
                    # halb, Knopf haengt). Sauber abschliessen und Schluss.
                    try:
                        _m = _neue_marke("gespraech")
                        self._strom_stueck({"uuid": _m, "type": "textResponseChunk",
                                            "textResponse": "Die Antwort ist wegen eines internen Fehlers abgebrochen. Stell die Frage bitte noch einmal.",
                                            "sources": [], "close": True, "error": False})
                        self._strom_stueck(self._abschluss_stueck(_m))
                        self._strom_schliessen()
                    except Exception:
                        pass
                    return
        # KI4KI-BILD: "Zeig mir Bild 2.1" direkt aus dem Dokument
        try:
            if self._bild_antwort(frage):
                return
        except Exception:
            traceback.print_exc(file=sys.stderr)

        # ---- Was fuer eine Frage ist das ueberhaupt? --------------------
        # AnythingLLM sucht im Modus "query" mit dem ROHEN Fragetext und
        # kennt den Gespraechsverlauf dabei nicht.
        # Deshalb entscheidet sich hier, ob die Frage so weitergereicht
        # wird, angereichert werden muss oder gar nicht erst zu
        # AnythingLLM gehoert.
        gesucht_text, begonnen = None, time.time()
        gespraech, art, gegenstand = None, "normal", None
        _vorher_best = None
        try:
            gespraech = GESPRAECHE.kennung(self.path, self.headers)
            # Laeuft fuer dieses Gespraech schon eine Antwort, bekommt die
            #   zweite Frage den Wartetext (_sperre_nehmen). Dieselbe Sperre
            #   wie im Gespraechsweg - war sie dort schon genommen, gilt sie.
            if not self._sperre_nehmen(frage):
                return
            gegenstand = GESPRAECHE.letzter_gegenstand(gespraech)
            _faden_dok_jetzt = GESPRAECHE.letztes_dokument(gespraech)
            if _faden_dok_jetzt:
                try:
                    if assistent.faden_passt_nicht(frage, _faden_dok_jetzt, namen_der_anfrage(self.path, self.headers)):
                        _faden_dok_jetzt = None
                except Exception:
                    traceback.print_exc(file=sys.stderr)
            self._absicht = None
            if assistent.ist_beschwerde(frage):
                art = "beschwerde"
            elif assistent.ist_zweifel(frage):
                art = "zweifel"
            elif assistent.ist_anlagefrage(frage):
                art = "anlage"
            elif assistent.export_frage(frage):
                art = "normal"     # der Export-Weg im Faden-Block
            else:
                # STUFE 1: Das Modell erkennt die Absicht - mit Gespraech,
                #   Faden-Zustand und Dokumentliste (ARCHITEKTUR-GESPRAECH §3).
                #   Faellt es aus oder ist es unsicher, greift der Regel-Router.
                art = None
                if absicht.AN:
                    try:
                        _namen_abs = namen_der_anfrage(self.path, self.headers)
                        _zeilen = [assistent.dokument_zeile(n) for n in sorted(_namen_abs)[:40]]
                        _a, _grund, _ms = absicht.erkennen(
                            frage, GESPRAECHE.verlauf_kurz(gespraech), _faden_dok_jetzt,
                            GESPRAECHE.letzte_art(gespraech), GESPRAECHE.offene_wahl(gespraech),
                            _zeilen, _namen_abs)
                        print("[Absicht] %s dok=%s sicher=%.2f %d ms (%s)"
                              % (_a["aktion"] if _a else "-", _a.get("dokument") if _a else "-",
                                 _a["sicherheit"] if _a else 0, _ms, _ohne_zitat(_grund)),
                              file=sys.stderr, flush=True)
                        self._absicht = _a
                        self._absicht_protokoll = ({"aktion": _a["aktion"], "dokument": _a.get("dokument"),
                                                    "sicherheit": _a["sicherheit"], "ms": _ms, "grund": _grund}
                                                   if _a else {"aktion": None, "ms": _ms, "grund": _grund})
                        if _a:
                            art = absicht.als_art(_a)
                    except Exception:
                        traceback.print_exc(file=sys.stderr)
                        self._absicht = None
                if art is None:
                    art = assistent.einordnen(frage, hat_verlauf=bool(gegenstand))
                    art = _wahl_beantwortet(gespraech, frage, art)
                if art == "bestand" and not getattr(self, "_absicht", None) and \
                        not assistent.ist_thema_bezug(frage) and (
                        (_faden_dok_jetzt and assistent.meint_dieses_dokument(frage))
                        or assistent.dokument_fakten_frage(frage)):
                    print("[Assistent] Veto: meint das Faden-Dokument, nicht den Bestand",
                          file=sys.stderr, flush=True)
                    art = "normal"
            _vorher_best = GESPRAECHE.letzte_bestand(gespraech)
            # Verfeinerung nur, wenn der UNMITTELBAR vorige Schritt eine
            # Bestandsfrage war - nicht irgendeine im Faden davor.
            if art not in ("bestand", "beschwerde", "zweifel", "anlage", "klaerfrage", "smalltalk") \
                    and not getattr(self, "_absicht", None) and _vorher_best and \
                    GESPRAECHE.letzte_art(gespraech) == "bestand" and \
                    assistent.ist_bestand_verfeinerung(frage):
                art = "bestand"
            if art != "normal":
                print("[Assistent] %s" % art,
                      file=sys.stderr, flush=True)
        except Exception:
            # Faellt die Einordnung aus, laeuft alles wie vorher weiter.
            traceback.print_exc(file=sys.stderr)
            art = "normal"

        # ---- Bestandsfragen beantwortet der Proxy selbst ----------------
        # KI4KI-TOR-JSON: Derselbe Riegel wie im Browser-Weg.
        # Ohne ihn gab dieser Weg einem Konto ohne
        # Bereichszuweisung Bestandsauskunft und Dokumenttitel -
        # der Torwaechter sass nur in den Methoden, die allein
        # der Browser-Weg aufruft.
        if art in ("bestand", "zusammenfassung") and not \
                bereich_sichtbar(self.path, self.headers):
            self._bereich_abweisen()
            return

        # STUFE 1: Was das Modell erkannt hat, wird hier ausgefuehrt - mit
        #   den vorhandenen Werkzeugen. Gibt False zurueck, wenn der alte Weg
        #   (nach `art`) weitermachen soll.
        if getattr(self, "_absicht", None):
            try:
                if self._absicht_ausfuehren(frage):
                    return
            except Exception:
                traceback.print_exc(file=sys.stderr)

        if art == "bestand" and gespraech and assistent.ist_thema_bezug(frage) \
                and GESPRAECHE.letztes_dokument(gespraech):
            try:
                _dok = GESPRAECHE.letztes_dokument(gespraech)
                _namen = namen_der_anfrage(self.path, self.headers)
                _aehnl = assistent.aehnliche_titel(_dok, _namen)
                if _aehnl:
                    _zeilen = "\n".join("- %s *(gemeinsam: %s)*"
                                        % (assistent.dokument_zeile(n), ", ".join(g[:3]))
                                        for n, g in _aehnl)
                    _text = ("Diese Dokumente haben ähnliche Titel wie **%s**:\n\n%s\n\n"
                             "*Verglichen wurden nur die Titel, nicht der Inhalt. "
                             "Für eine Suche im Inhalt: „im ganzen Bestand: "
                             "<Begriff>“.*"
                             % (assistent._titel_saubern(_dok), _zeilen))
                else:
                    _text = ("Kein anderes Dokument hat einen ähnlichen Titel wie "
                             "**%s**. Für eine Suche im Inhalt: „im ganzen "
                             "Bestand: <Begriff>“."
                             % assistent._titel_saubern(_dok))
                self._festhalten("bestand", frage, _text)
                GESPRAECHE.merken(gespraech, frage, "bestand", [])
                self._sende_strom([
                    {"uuid": _neue_marke("bestand"), "type": "textResponseChunk",
                     "textResponse": _text, "sources": [], "close": False,
                     "error": False},
                    {"uuid": _neue_marke("bestand"), "type": "textResponseChunk",
                     "textResponse": "", "sources": [], "close": True,
                     "error": False},
                ])
                print("[Assistent] Themen-Nachbarn zu %r: %d" % (_dok, len(_aehnl)),
                      file=sys.stderr, flush=True)
                return
            except Exception:
                traceback.print_exc(file=sys.stderr)

        if art == "bestand" and not assistent.ist_inhaltsfrage(frage) and not assistent.ist_bildwunsch(frage):
            try:
                if self._bestandsauskunft(frage, _vorher_best):
                    GESPRAECHE.merken(gespraech, frage, "bestand", [])
                    return
            except Exception:
                # Kein Abbruch - die Frage geht dann eben den normalen Weg.
                traceback.print_exc(file=sys.stderr)

        if art in ("vergleich", "normal", "folgefrage") and gespraech:
            # VERGLEICH ZWEIER DOKUMENTE als Tabelle mit Seitenbeleg je Zelle
            #   (GESPRAECH-ANFORDERUNGEN §2.17/§2.22) - Denken eingeschaltet.
            try:
                _namen = namen_der_anfrage(self.path, self.headers)
                _vgl = assistent.vergleichs_dokumente(frage, _namen)
                if _vgl and self._vergleich_antwort(frage, _vgl[0], _vgl[1], _vgl[2]):
                    return
            except Exception:
                traceback.print_exc(file=sys.stderr)

        if art == "anlage":
            # Fragen an die Anlage selbst beantwortet der Proxy - ehrlich und
            # mit dem echten Faden-Zustand. Das Modell weiss davon nichts.
            try:
                _anz = dokumente_im_bereich(self.path, self.headers)
                _text = assistent.anlage_antwort(
                    GESPRAECHE.letztes_dokument(gespraech), _anz)
                self._festhalten("anlage", frage, _text)
                GESPRAECHE.merken(gespraech, frage, "anlage", [])
                self._sende_strom([
                    {"uuid": _neue_marke("anlage"), "type": "textResponseChunk",
                     "textResponse": _text, "sources": [], "close": False,
                     "error": False},
                    {"uuid": _neue_marke("anlage"), "type": "textResponseChunk",
                     "textResponse": "", "sources": [], "close": True,
                     "error": False},
                ])
                print("[Assistent] Anlage-Frage beantwortet", file=sys.stderr,
                      flush=True)
                return
            except Exception:
                traceback.print_exc(file=sys.stderr)

        if art in ("beschwerde", "zweifel"):
            try:
                _dok = GESPRAECHE.letztes_dokument(gespraech)
                _letzte = GESPRAECHE.letzte_frage(gespraech)
                if _dok and _letzte:
                    _lf, _la = _letzte
                    _vor = ("Ich beantworte deine letzte Frage noch einmal, diesmal "
                            "nur aus **%s** und Satz für Satz am Original belegt:\n\n"
                            % assistent._titel_saubern(_dok))
                    GESPRAECHE.merken(gespraech, frage, art, [])
                    if _la == "bild" or _ist_bildwunsch(_lf):
                        # Nicht dieselben drei noch einmal: die naechsten zeigen,
                        # bei "letzte/Kern..." in der Rueckmeldung danach waehlen.
                        _ab = 0 if re.search(r"letzte|kern|ergebnis|wichtig", frage, re.I) else 3
                        _fr = frage if _ab == 0 else _lf
                        if self._bild_antwort(_fr, erzwinge=_dok, vorspann=_vor, ab=_ab):
                            return
                    elif fadenfrage.suchwoerter(_lf, normnummern=False):
                        if self._faden_antwort(_lf, _dok, vorspann=_vor):
                            return
                    else:
                        _text = assistent.rueckfrage_welche_aussage(_dok)
                        self._festhalten(art, frage, _text)
                        self._sende_strom([
                            {"uuid": _neue_marke(art), "type": "textResponseChunk",
                             "textResponse": _text, "sources": [], "close": False,
                             "error": False},
                            {"uuid": _neue_marke(art), "type": "textResponseChunk",
                             "textResponse": "", "sources": [], "close": True,
                             "error": False},
                        ])
                        return
                elif art == "zweifel":
                    _text = assistent.zweifel_antwort_ohne()
                    self._festhalten(art, frage, _text)
                    GESPRAECHE.merken(gespraech, frage, art, [])
                    self._sende_strom([
                        {"uuid": _neue_marke(art), "type": "textResponseChunk",
                         "textResponse": _text, "sources": [], "close": False,
                         "error": False},
                        {"uuid": _neue_marke(art), "type": "textResponseChunk",
                         "textResponse": "", "sources": [], "close": True,
                         "error": False},
                    ])
                    return
            except Exception:
                traceback.print_exc(file=sys.stderr)
            try:
                _text = assistent.beschwerde_antwort(
                    GESPRAECHE.letztes_dokument(gespraech))
                self._festhalten("beschwerde", frage, _text)
                GESPRAECHE.merken(gespraech, frage, "beschwerde", [])
                self._sende_strom([
                    {"uuid": _neue_marke("beschwerde"),
                     "type": "textResponseChunk", "textResponse": _text,
                     "sources": [], "close": False, "error": False},
                    {"uuid": _neue_marke("beschwerde"),
                     "type": "textResponseChunk", "textResponse": "",
                     "sources": [], "close": True, "error": False},
                ])
                print("[Assistent] Beschwerde beantwortet", file=sys.stderr,
                      flush=True)
                return
            except Exception:
                traceback.print_exc(file=sys.stderr)

        # ---- Dokumentwechsel (Pivot) und Faden-Antwort ------------------
        # Nennt eine gewoehnliche Frage ein Dokument (Verfasser, Kennung,
        #   Titelwoerter), wird DAS zum Faden-Dokument. Ohne Nennung gilt das
        #   bisherige. Und in beiden Faellen wird NUR aus diesem Dokument
        #   geantwortet - nicht aus dem Gesamtbestand (Quellenvermischung).
        #   Heraus kommt man ausdruecklich: "im ganzen Bestand: ...".
        if art in ("normal", "folgefrage", "verfahren") and gespraech:
            try:
                _gesamt, _frage_rein = fadenfrage.will_gesamtbestand(frage)
                if getattr(self, "_absicht", None) and self._absicht["aktion"] == "gesamtbestand":
                    _gesamt = True
                _mehrteil = len(assistent.normteile_der_frage(frage)) >= 2
                _dok = None if _mehrteil else GESPRAECHE.letztes_dokument(gespraech)
                _hit = None
                if not _gesamt and not _mehrteil and not assistent.bezieht_sich_auf_vorheriges(frage):
                    _namen = namen_der_anfrage(self.path, self.headers)
                    _hit, _ = assistent.dokument_gemeint(frage, _namen or [])
                    if _hit and _hit != _dok:
                        GESPRAECHE.dokument_merken(gespraech, _hit)
                        print("[Assistent] Dokumentwechsel: %r" % _hit,
                              file=sys.stderr, flush=True)
                        _dok = _hit
                # Export ("als CSV", "als BibTeX") - aus Katalog oder letzter Tabelle.
                if assistent.export_frage(frage):
                    if self._export_antwort(frage, _dok):
                        return
                # Abkuerzung aus DIESEM Dokument aufloesen ("Wofuer steht GFK?").
                _abk = assistent.abkuerzungs_frage(frage)
                if _abk and _dok and not _gesamt:
                    if self._abkuerzung_antwort(frage, _abk, _dok):
                        return
                # Zaehlbares (Seiten, Abbildungen, Tabellen, Verfasser, Jahr)
                # braucht kein Modell - PDF und Katalog wissen es.
                if assistent.dokument_fakten_frage(frage) and (
                        assistent.bezieht_sich_auf_vorheriges(frage)
                        or (_hit is not None and _dok == _hit)):
                    # Mit Faden-/genanntem Dokument: dieses. Ohne: alle im Bereich.
                    if self._fakten_antwort(frage, None if (_gesamt or not _dok) else _dok):
                        return
                if _gesamt and _frage_rein != frage:
                    # Vorspann "im ganzen Bestand:" abstreifen, Rest normal.
                    d = json.loads(koerper or b"{}") or {}
                    d["message"] = _frage_rein
                    koerper = json.dumps(d, ensure_ascii=False).encode()
                    frage = _frage_rein
                elif _dok and not _gesamt and (
                        art == "folgefrage"
                        or assistent.bezieht_sich_auf_vorheriges(frage)
                        or (_hit is not None and _dok == _hit)):
                    if self._faden_antwort(frage, _dok):
                        return
            except Exception:
                traceback.print_exc(file=sys.stderr)

        # ---- Zusammenfassungen brauchen das ganze Dokument --------------
        if art == "zusammenfassung" and gespraech and assistent.ist_zielfrage(frage):
            # "Was ist das Ziel der Arbeit?" ist eine Frage an das Dokument -
            # gezielt von den passenden Seiten (Sekunden), nicht der
            # Volltext-Lauf (Minuten) mit allgemeiner Zusammenfassung.
            try:
                _dok = None
                if not assistent.bezieht_sich_auf_vorheriges(frage):
                    _namen = namen_der_anfrage(self.path, self.headers)
                    _dok, _ = assistent.dokument_gemeint(frage, _namen)
                    if _dok:
                        GESPRAECHE.dokument_merken(gespraech, _dok)
                else:
                    _dok = GESPRAECHE.letztes_dokument(gespraech)
                if _dok and self._faden_antwort(frage, _dok):
                    return
            except Exception:
                traceback.print_exc(file=sys.stderr)

        if art == "zusammenfassung":
            try:
                if self._zusammenfassung(frage):
                    GESPRAECHE.merken(gespraech, frage, "zusammenfassung", [])
                    return
            except Exception:
                traceback.print_exc(file=sys.stderr)

        # ---- Folgefragen bekommen ihren Gegenstand zurueck --------------
        if art == "folgefrage" and gegenstand:
            try:
                gesucht = assistent.anreichern(frage, gegenstand)
                if gesucht != frage:
                    d = json.loads(koerper or b"{}") or {}
                    d["message"] = gesucht
                    gesucht_text = gesucht
                    koerper = json.dumps(d, ensure_ascii=False).encode()
                    print("[Assistent] gesucht wird: %d Zeichen" % len(gesucht),
                          file=sys.stderr, flush=True)
            except Exception:
                traceback.print_exc(file=sys.stderr)

        # ---- Verfahrensfragen: Fachbegriffe nach vorn -------------------
        # "wie vergleicht man X mit Y" sucht auch nach Text ueber das
        # Vergleichen - und Methodik-Fliesstext verdraengt die Tabelle, in
        # der die Zahlen stehen. Belegt: dieselbe Information
        # wurde bei anderer Formulierung sofort gefunden.
        if art == "negativfrage":
            # KI4KI-NEGATIV-SUCHE: Positive Form plus Optionstexte.
            # "Was ist keine Aufgabe des Extruders" findet nichts -
            # "keine Aufgabe" steht in keinem Dokument. Gesucht wird
            # nach den Aufgaben und nach jeder Option einzeln.
            try:
                _neg = assistent.negativ_suchtext(frage)
                if _neg:
                    d = json.loads(koerper or b"{}") or {}
                    d["message"] = _neg
                    gesucht_text = _neg
                    koerper = json.dumps(
                        d, ensure_ascii=False).encode()
                    print("[Assistent] Negativfrage, Suche umgedreht",
                          file=sys.stderr, flush=True)
            except Exception:
                traceback.print_exc(file=sys.stderr)

        if art == "verfahren":
            try:
                kern = assistent.such_verdichten(frage)
                if kern:
                    d = json.loads(koerper or b"{}") or {}
                    d["message"] = such_nachricht(frage, kern)
                    gesucht_text = d["message"]
                    koerper = json.dumps(d, ensure_ascii=False).encode()
                    print("[Assistent] Fachbegriffe vorangestellt (%d Zeichen)"
                          % len(kern), file=sys.stderr, flush=True)
            except Exception:
                traceback.print_exc(file=sys.stderr)

        # B: Einfache Definitionsfrage? -> kleines Modell antwortet grounded
        #    aus den Fundstellen. Fail-safe: bei Misserfolg normaler Weg.
        try:
            if self._e2b_antwort(frage):
                return
        except Exception:
            traceback.print_exc(file=sys.stderr)

        # WOERTLICHE FUNDSTELLEN BEILEGEN
        #
        # Die Aehnlichkeitssuche findet seltene Fachbegriffe nicht: Gemessen
        # enthielt bei "Was ist Mastizieren?" KEINE der 100
        # gelieferten Textstellen das Wort - es steht aber in vier Arbeiten,
        # eine davon mit eigener Ueberschrift. Alle 100 Bewertungen lagen in
        # einem Band von 0,078; die Suche unterscheidet dort nicht.
        #
        # Deshalb hier: Fachwoerter aus der Frage ziehen, im Wortverzeichnis
        # nachschlagen, welche Arbeiten sie enthalten, und die woertlichen
        # Stellen beilegen. Ueber das Verzeichnis dauert das rund eine
        # Sekunde; ohne es waeren es zweieinhalb Minuten.
        #
        # Nur bei SELTENEN Woertern. Ein Wort aus 68 Arbeiten
        #   unterscheidet nichts - dort loest die Suche nichts aus.
        # VOR dem try. Wirft die erste Anweisung darin, ist
        #   _pruef nie gebunden; der UnboundLocalError faellt dann in
        #   das except weiter unten ("im Zweifel die Rohantwort") und
        #   die UNGEPRUEFTE Modellantwort geht raus - ohne
        #   Belegpruefung, ohne Verweise, ohne Bereichsgrenze.
        _pruef = None
        _zusatz = ""
        try:
            _d = json.loads(koerper or b"{}") or {}
            # A3: nur in erlaubten Arbeiten woertlich suchen. Kein
            # ermittelbarer Zugang -> keine woertliche Suche (nichts beilegen).
            _pruef = bereichs_pruefer(self.path, self.headers)
            _zusatz = "" if _pruef is None else wortsuche.zusatz_zur_frage(
                BESTAND, _d.get("message") or frage, erlaubt=_pruef,
                melden=lambda m: print("[Wortsuche] %s" % _ohne_zitat(m),
                                       file=sys.stderr, flush=True))
            if _zusatz:
                _d["message"] = "%s\n\n%s" % (_d.get("message") or frage,
                                                 _zusatz)
                koerper = json.dumps(_d, ensure_ascii=False).encode()
        except Exception:
            traceback.print_exc(file=sys.stderr)

        req = urllib.request.Request(ZIEL + self.path, data=koerper,
                                     method="POST")
        for k, v in self.headers.items():
            if k.lower() not in ("host", "content-length", "connection",
                                 "accept-encoding"):
                req.add_header(k, v)

        text, quellen, uuid, letzte = [], [], None, None
        stand = "pruefung-%d" % id(self)
        gestartet = False
        # KI4KI-MITLESEN: Wann wurde der Zwischenstand zuletzt gesendet und
        # wie viel stand dann darin? Gedrosselt, damit aus einer langen
        # Antwort nicht hunderte Statusmeldungen werden.
        zuletzt_gezeigt, zeichen_gezeigt = 0.0, 0
        try:
            with urllib.request.urlopen(req, timeout=3600) as r:
                self._strom_beginnen()
                gestartet = True
                anzahl = dokumente_im_bereich(self.path, self.headers)
                if anzahl is None:
                    anzahl = len(namen_der_anfrage(self.path, self.headers))   # nie der Gesamtbestand
                self._stand(stand, "Durchsuche %d %s …"
                            % (anzahl, "Dokument" if anzahl == 1
                               else "Dokumente"))

                puffer = b""
                while True:
                    stueck = r.read(4096)
                    if not stueck:
                        break
                    puffer += stueck
                    while b"\n\n" in puffer:
                        zeile, puffer = puffer.split(b"\n\n", 1)
                        zeile = zeile.strip()
                        if not zeile.startswith(b"data:"):
                            continue
                        try:
                            d = json.loads(zeile[5:].strip())
                        except Exception:
                            continue
                        letzte = d
                        uuid = d.get("uuid") or uuid
                        if d.get("textResponse"):
                            text.append(d["textResponse"])
                            # KI4KI-MITLESEN: Den entstehenden Text im
                            # Zwischenstand zeigen, damit der Fragende sieht,
                            # WAS geschrieben wird - statt 60 Sekunden lang
                            # nur "Durchsuche 1249 Dokumente".
                            #
                            # Bewusst im Status und nicht als Nachricht: Die
                            # Oberflaeche haengt Nachrichtenstuecke
                            # aneinander, und die gepruefte Fassung muss am
                            # Ende die ganze Antwort sein - mit berichtigten
                            # Zitaten und klickbaren Fundstellen.
                            jetzt = time.time()
                            gesamt = sum(len(x) for x in text)
                            if (gesamt >= 60
                                    and gesamt - zeichen_gezeigt >= 40
                                    and jetzt - zuletzt_gezeigt >= 0.4):
                                try:
                                    self._stand(stand, _mitlesen(
                                        "".join(text)))
                                    zuletzt_gezeigt = jetzt
                                    zeichen_gezeigt = gesamt
                                except Exception:
                                    pass    # ein Zwischenstand ist kein Grund
                                            # abzubrechen
                        if d.get("sources") and not quellen:
                            quellen = d["sources"]
                            # Vier Ausschnitte koennen aus zwei Arbeiten sein
                            werke = len({(q.get("title") or "").rsplit(".", 1)[0]
                                         for q in quellen if q.get("title")})
                            self._stand(stand,
                                        "%d %s in %d %s gefunden, die Antwort "
                                        "wird formuliert …"
                                        % (len(quellen),
                                           "Textstelle" if len(quellen) == 1 else "Textstellen",
                                           werke,
                                           "Dokument" if werke == 1 else "Dokumenten"))
                        elif d.get("sources"):
                            quellen = d["sources"]
        except urllib.error.HTTPError as e:
            # Fehler von AnythingLLM unveraendert durchreichen - eine
            # abgelaufene Sitzung muss als 401 ankommen, nicht als
            # Chat-Nachricht "die Anlage antwortet nicht".
            daten = e.read()
            print("[Chat] AnythingLLM meldet HTTP %d" % e.code,
                  file=sys.stderr, flush=True)
            self.send_response(e.code)
            for k, v in e.headers.items():
                if k.lower() not in ("transfer-encoding", "connection",
                                     "content-length"):
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(daten)))
            self.end_headers()
            self.wfile.write(daten)
            return
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            self._sende_strom([{"uuid": _neue_marke("fehler"), "type": "textResponseChunk",
                                "textResponse": "Keine Antwort erhalten: Die Verbindung zur "
                                                "Wissensdatenbank ist abgebrochen. Stell die "
                                                "Frage bitte in ein paar Minuten noch einmal.",
                                "sources": [], "close": True, "error": False}])
            return

        roh = "".join(text)
        print("[Chat] Rohantwort %d Zeichen, %d Quellen"
              % (len(roh), len(quellen)), file=sys.stderr, flush=True)
        # KI4KI-ALLROUNDER: 0 Quellen = die Dokumente haben nichts. Statt einer
        # Absage antwortet das Modell aus Allgemeinwissen (unten klar markiert).
        _allrounder = False
        if ALLROUNDER and not quellen and (roh or "").strip():
            try:
                _allg = self._modell_fragen(frage, zeitgrenze=300)
            except Exception:
                traceback.print_exc(file=sys.stderr)
                _allg = ""
            if _allg:
                roh, art, _allrounder = _allg, "allgemein", True
                print("[Allrounder] Allgemeinwissen statt Absage",
                      file=sys.stderr, flush=True)
        if gestartet and not _allrounder:
            self._stand(stand, "Prüfe die Zitate im Original …")

        namen = []
        for q in quellen:
            t = q.get("title") or q.get("docSource") or ""
            if t and t not in namen:
                namen.append(t)
        _quellstaemme = {(t[:-3] if t.endswith(".md") else t) for t in namen}

        pruefungen = []
        geprueft = roh
        try:
            with PRUEFSPERRE:
                BESTAND.aktualisiere()
                geprueft, pruefungen = veredeln.veredele(
                    roh, _pruefnamen(namen, _zusatz), BESTAND, belege_unten=True)
            geprueft = _themenfremde_nennungen_tilgen(geprueft)
            geprueft = mit_verweisen(geprueft, pruefungen, _quellstaemme,
                                     bereichs_pruefer(self.path, self.headers))
            geprueft = marken_verlinken(geprueft, pruefungen)
            # Was nur genannt und nicht belegt ist, wird kursiv zum Original
            # verlinkt - erreichbar, aber sichtbar anders als ein Beleg.
            schnitt = geprueft.find("**Belege**")
            kopf = geprueft[:schnitt] if schnitt > 0 else geprueft
            rest = geprueft[schnitt:] if schnitt > 0 else ""
            kopf, wieviele = nennungen_verlinken(kopf, _quellstaemme)
            geprueft = kopf + rest
            if wieviele:
                geprueft += "\n\n" + nennungshinweis(wieviele)
            _ANFRAGE.frage, _ANFRAGE.namen = frage, list(namen)
            geprueft += "\n\n" + bilanzzeile(pruefungen, roh)
            geprueft = ohne_bildleugnung(geprueft, "/abbildung?dok=" in geprueft)
            # Live-Modellhinweis OHNE Zahlen (AnythingLLMs graue Metrik
            #   liefert Zeit/Token erst beim Neuladen; hier nur der Name,
            #   damit im Direkt-Output steht, WER geantwortet hat).
            geprueft += _modell_zeile(self._modell_name_hier(), time.time() - begonnen)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            # im Zweifel die Rohantwort, nie gar nichts - aber sichtbar ungeprueft
            geprueft = pruefung_ausgefallen(roh)

        # Streuen die Fundstellen ueber viele Werke, ohne dass eines
        # heraussticht, hat die Suche das Thema nicht getroffen. Dann ist
        # eine Rueckfrage ehrlicher als eine Antwort, die Eindeutigkeit
        # vortaeuscht.
        try:
            # Bei einem Vergleich sagt die Deckungswarnung weiter unten
            # genauer, was fehlt. Zwei Warnungen uebereinander lesen sich
            # wie ein Defekt.
            if art != "vergleich":
                hinweis = assistent.mehrdeutig(quellen)
                if hinweis:
                    geprueft += "\n\n" + hinweis
        except Exception:
            traceback.print_exc(file=sys.stderr)

        # Bei einem Vergleich nachsehen, ob wirklich BEIDE Seiten gedeckt
        # sind. Eine Antwort, die nur die eine Haelfte belegt, sich aber
        # wie ein vollstaendiger Vergleich liest, ist der gefaehrlichste
        # Fehler, den die Anlage machen kann.
        try:
            if art == "vergleich":
                seiten = assistent.vergleichsteile(frage)
                luecke = assistent.vergleich_gedeckt(seiten, quellen, roh)
                if luecke:
                    geprueft += "\n\n" + luecke
        except Exception:
            traceback.print_exc(file=sys.stderr)

        # KI4KI-NACHTRAG-CHAT: Buchstabe, Negativschluss, Fundstellen.
        try:
            for _n in nachtraege(
                    art, frage, roh, quellen,
                    modell=lambda a: self._modell_fragen(a, 120, heilen=False),
                    pruefungen=pruefungen, geprueft=geprueft):
                geprueft += "\n\n" + _n
        except Exception:
            traceback.print_exc(file=sys.stderr)

        # KONFIDENZ KALIBRIEREN: "Konfidenz: Hoch" ohne ein einziges
        #   woertlich geprueftes Zitat ist der Vertrauens-Killer "plausibel,
        #   aber falsch" (GESPRAECH-ANFORDERUNGEN §3). Dann hoechstens Mittel.
        try:
            if HINWEIS_OHNE.strip() in geprueft and re.search(
                    r"\*?\*?Konfidenz:?\*?\*?\s*\*?\*?Hoch", geprueft, re.I):
                geprueft = re.sub(r"(\*?\*?Konfidenz:?\*?\*?\s*)\*?\*?Hoch\*?\*?",
                                  r"\1**Mittel** (ohne wörtliches Zitat)",
                                  geprueft, count=1, flags=re.I)
        except Exception:
            pass

        # Fuer die naechste Folgefrage festhalten, worum es ging.
        try:
            if gespraech:
                GESPRAECHE.merken(gespraech, frage, art, quellen)
        except Exception:
            traceback.print_exc(file=sys.stderr)

        try:
            quellen = quellen_veredeln(quellen)
        except Exception:
            traceback.print_exc(file=sys.stderr)
        # KI4KI-ALLROUNDER: die geprueften Zusaetze (Belegblock, Bilanz)
        # passen nicht zu einer Allgemeinwissen-Antwort - klar markieren.
        if _allrounder:
            geprueft = roh + _allgemein_zeile(
                self._modell_name_hier(), time.time() - begonnen)
        print("[Chat] geprueft, sende %d Zeichen" % len(geprueft),
              file=sys.stderr, flush=True)
        # Nachtragen im Hintergrund: der Browser soll nicht darauf warten.
        gedaechtnis_merken(roh, geprueft, quellen, oberflaeche=_fuer_oberflaeche(self.path))
        self._festhalten(art, frage, geprueft, gesucht=gesucht_text,
                         quellen=quellen, pruefungen=pruefungen, seit=begonnen)
        if gestartet:
            self._stand_weg(stand)          # Meldung wieder wegraeumen
            self._strom_stueck({"uuid": uuid or _neue_marke("geprueft"), "type": "textResponseChunk",
                                "textResponse": geprueft, "sources": quellen,
                                "close": False, "error": False})
            self._strom_stueck({"uuid": uuid or _neue_marke("geprueft"), "type": "textResponseChunk",
                                "textResponse": "", "sources": quellen,
                                "close": True, "error": False})
            self._strom_schliessen()
        else:
            self._sende_strom([
                {"uuid": uuid or _neue_marke("geprueft"), "type": "textResponseChunk",
                 "textResponse": geprueft, "sources": quellen,
                 "close": False, "error": False},
                {"uuid": uuid or _neue_marke("geprueft"), "type": "textResponseChunk",
                 "textResponse": "", "sources": quellen,
                 "close": True, "error": False},
            ])

    def _kennzahlen_seite(self, pfad, felder):
        """K2: /rueckmeldungen - alle Daumen und 'falsche Quelle'-Meldungen.
        K5: /kpi - die eine Seite Auswertung (Leitfaden S. 101, 105, 127).
        Beide nur mit Einsichtsrecht (KI4KI_PROTOKOLL_EINSICHT)."""
        if (self.headers.get("Authorization") or "").strip() and not angemeldet(self.headers):
            self._fehler(401, "Nicht angemeldet. Bitte zuerst in der Oberfläche anmelden "
                              "und den Link dann noch einmal öffnen.")
            return
        if not darf_sehen(self.headers):
            self._fehler(401, "Nicht angemeldet. Bitte zuerst in der Oberfläche anmelden "
                              "und den Link dann noch einmal öffnen.")
            return
        konto = pruefprotokoll.pseudonym(konto_aus_anfrage(self.headers))
        if not _darf_einsehen(self.headers):
            print("[Einsicht] %s abgewiesen: Konto %s weder in KI4KI_PROTOKOLL_EINSICHT noch Admin" % (pfad, konto),
                  file=sys.stderr, flush=True)
            self._fehler(404, "Nicht gefunden.")
            return
        seit = (felder.get("seit") or [None])[0]
        bis = (felder.get("bis") or [None])[0]
        if pfad == "/selbstcheck":
            # Der letzte Selbst-Check-Bericht (docker exec ki4ki-pruef-proxy python3 /app/selbstcheck.py)
            ordner = os.path.join(os.path.dirname(os.environ.get("KI4KI_PROTOKOLL") or "/daten/pruefung/protokoll"), "selbstcheck")
            datei = os.path.join(ordner, "ergebnis.json" if (felder.get("format") or [""])[0] == "json" else "bericht.html")
            try:
                with open(datei, "rb") as fh:
                    roh = fh.read()
            except OSError:
                self._sende_html("<p>Noch kein Selbst-Check gelaufen. Auf dem Server: "
                                 "<code>docker exec ki4ki-pruef-proxy python3 /app/selbstcheck.py</code></p>")
                return
            if datei.endswith(".json"):
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(roh)))
            self.end_headers()
            self.wfile.write(roh)
            return
        if pfad == "/rueckmeldungen":
            eintraege = [e for e in pruefprotokoll.alle_eintraege(seit, bis) if e.get("art") == "rueckmeldung"]
            if (felder.get("format") or [""])[0] == "json":
                self._json({"rueckmeldungen": eintraege})
                return
            zeilen = []
            for e in reversed(eintraege):
                _fund = ", ".join(("%s S.%s" % (f.get("dok"), f.get("seiten"))) if f.get("seiten") else str(f.get("dok"))
                                  for f in (e.get("fundstellen") or [])[:4])
                _faden = str(e.get("faden") or "")
                _link = ("<a href='/workspace/%s/t/%s'>Faden öffnen</a>" % (html.escape(str(e.get("bereich") or "")), html.escape(_faden))) \
                    if _faden and _faden != "-" else ""
                zeilen.append("<tr><td>%s</td><td>%s<br><span style='color:#666'>%s</span></td><td><b>%s</b></td><td>%s</td>"
                              "<td style='color:#444'>%s</td><td>%s</td><td>%s<br>%s</td></tr>" % (
                    html.escape(str(e.get("ts", ""))[:16].replace("T", " ")), html.escape(str(e.get("bereich") or "")),
                    html.escape(str(e.get("regel") or "")),
                    html.escape(str(e.get("bewertung") or "")), html.escape(str(e.get("frage_original") or "")[:200]),
                    html.escape(str(e.get("antwort") or "")[:400]),
                    html.escape(str(e.get("text") or "")[:300]),
                    html.escape(_fund), _link))
            seite = ("<h1>Rückmeldungen</h1><p>%d Rückmeldungen · <a href='/kpi'>Kennzahlen</a> · <a href='/protokoll'>Protokoll</a></p>"
                     "<table border=1 cellpadding=6 style='border-collapse:collapse;font-family:sans-serif;font-size:14px'>"
                     "<tr><th>Zeit</th><th>Bereich · Weg</th><th>Bewertung</th><th>Frage</th><th>Antwort (Auszug)</th><th>Hinweis der Person</th><th>Fundstellen · Faden</th></tr>%s</table>"
                     % (len(eintraege), "".join(zeilen) or "<tr><td colspan=7>Noch keine Rückmeldungen. Sie entstehen über "
                                                    "„Daumen runter“ unter einer Antwort oder mit „Feedback: …“ im Chat.</td></tr>"))
            self._sende_html(seite)
            return
        z = pruefprotokoll.kennzahlen(seit, bis)
        aufnahme = _aufnahme_uebersicht()
        if (felder.get("format") or [""])[0] == "json":
            self._json({"kennzahlen": z, "aufnahme": aufnahme})
            return
        a_zeilen = []
        for a in aufnahme:
            hinweise = []
            if a["eingang"]:
                farbe = "#a00" if a["eingang_wartet_min"] > 180 else "#666"
                hinweise.append("<span style='color:%s'>%d im Eingang, älteste wartet %d min</span>"
                                % (farbe, a["eingang"], a["eingang_wartet_min"]))
            for x in a["aussortiert"]:
                hinweise.append("<span style='color:#a00'><b>%s</b></span> — %s <span style='color:#666'>(%s)</span>"
                                % (html.escape(x["datei"]), html.escape(x["grund"]), html.escape(x["zeit"])))
            protokoll = ("<details><summary>letzte Meldungen</summary><pre style='font-size:12px;white-space:pre-wrap'>%s</pre></details>"
                         % html.escape("\n".join(a["letzte_meldungen"]))) if a["letzte_meldungen"] else ""
            a_zeilen.append("<tr><td>%s</td><td><b>%d</b></td><td>%d</td><td>%d</td><td>%s%s</td></tr>" % (
                html.escape(a["bereich"]), a["archiv"], a["eingang"], len(a["aussortiert"]),
                "<br>".join(hinweise) or "<span style='color:#666'>alles eingeräumt</span>", protokoll))
        aufnahme_html = ("<h2 style='font-family:sans-serif'>Aufnahme (Dokumente)</h2>"
                         "<p style='font-family:sans-serif;font-size:14px;max-width:900px'>Hier steht, welche Dateien nicht "
                         "aufgenommen wurden oder noch warten. Aussortierte Dateien liegen in "
                         "<code>dokumente/&lt;bereich&gt;/aussortiert/</code>; nach dem Beheben zurück in den Eingang "
                         "(<code>input/</code>) legen.</p>"
                         "<table border=1 cellpadding=6 style='border-collapse:collapse;font-family:sans-serif;font-size:14px'>"
                         "<tr><th>Bereich</th><th>im Archiv</th><th>im Eingang</th><th>aussortiert</th><th>Hinweise</th></tr>%s</table>"
                         % ("".join(a_zeilen) or "<tr><td colspan=5>Keine Bereiche mit Dokumenten.</td></tr>"))

        def zeile(k, v, hinweis="", roh=False):
            return "<tr><td>%s</td><td><b>%s</b></td><td style='color:#666'>%s</td></tr>" % (
                html.escape(k), html.escape(str(v)), hinweis if roh else html.escape(hinweis))
        _zeitraum = ("<p><b>Zeitraum:</b> <a href='/kpi?seit=%s'>Heute</a> · <a href='/kpi?seit=%s'>7 Tage</a> · "
                     "<a href='/kpi'>Gesamt</a>%s — Testläufe und Einrichtung verzerren lange Zeiträume.</p>"
                     % (time.strftime("%Y-%m-%d"), time.strftime("%Y-%m-%d", time.localtime(time.time() - 6 * 86400)),
                        (" · <b>gewählt: seit %s</b>" % html.escape(seit)) if seit else ""))
        if not z.get("vorgaenge"):
            self._sende_html("<h1>KI4KI — Kennzahlen</h1>" + _zeitraum
                             + "<p>Im gewählten Zeitraum wurden keine Fragen gestellt. "
                               "Wähle oben einen längeren Zeitraum.</p>" + aufnahme_html)
            return
        ms = z.get("zeit_bis_erste_quelle_median_ms")
        r = z.get("rueckmeldungen") or {}
        zeilen = "".join([
            zeile("Fragen", z["vorgaenge"], "%s bis %s" % (seit or "Anfang", bis or "heute")),
            zeile("Threads", z.get("faeden", "-")),
            zeile("Fragende (pseudonym)", z.get("fragende", "-")),
            zeile("Belegte Fachantworten", "%s %%" % z["belegt_anteil"],
                  "Fachantworten mit im Original gefundenem Beleg"),
            zeile("Nicht gefunden", "%s %% (%d)" % (z.get("eskalationsquote", "-"), z.get("eskaliert", 0)),
                  "die Wissensdatenbank hat „nicht gefunden“ gesagt statt zu raten"),
            zeile("Antwortzeit der ersten belegten Antwort je Thread (Median)", ("%.0f s" % (ms / 1000.0)) if ms else "-"),
            zeile("Antwortzeit Median / langsamste", "%s s / %s s" % (
                round((z.get("dauer_median_ms") or 0) / 1000.0), round((z.get("dauer_langsamste_ms") or 0) / 1000.0))),
            zeile("Störfall-Anfragen", z.get("stoerfaelle", 0), "Anlage, Fehlercode oder Symptom erkannt"),
            zeile("Rückmeldungen", "%d hilfreich · %d nicht hilfreich" % (r.get("hilfreich", 0), r.get("nicht_hilfreich", 0)),
                  "<a href='/rueckmeldungen'>Liste</a>", roh=True),
            zeile("Nutzung je Tag (Fragende)", ", ".join("%s: %d" % (t, n) for t, n in list((z.get("nutzung_je_tag") or {}).items())[-14:]) or "-"),
            zeile("Antwortwege", ", ".join("%s: %d" % kv for kv in (z.get("regeln") or {}).items()),
                  "gespraech = Gesprächsmodus, pruefung = Prüfungskatalog, bestand = Index-Tabelle"),
            zeile("Meistgenutzte Quellen", ", ".join("%s (%d)" % kv for kv in (z.get("meistgenutzte_quellen") or [])[:8])),
        ])
        seite = ("<h1>KI4KI — Kennzahlen</h1>"
                 "<p>Ohne Personenbezug: Fragende erscheinen nur als Pseudonym. "
                 "<a href='/rueckmeldungen'>Rückmeldungen</a> · <a href='/protokoll'>Protokoll (JSON)</a> · "
                 "<a href='/kpi?format=json'>Kennzahlen (JSON)</a></p>" + _zeitraum +
                 "<table border=1 cellpadding=6 style='border-collapse:collapse;font-family:sans-serif;font-size:14px'>%s</table>" % zeilen)
        self._sende_html(seite + aufnahme_html)

    def _protokoll(self, pfad, felder):
        """Die Protokoll-Ansicht: Kennzahlen, Ausfuhr, eigene Auskunft.

        Drei Wege mit drei verschiedenen Rechten:
          /protokoll          Kennzahlen ohne Personenbezug - Einsichtsrecht
          /protokoll/ausfuhr  Vollstaendiger Auszug - Einsichtsrecht
          /protokoll/eigenes  Nur die eigenen Vorgaenge - jeder Angemeldete

        Das Einsichtsrecht haengt bewusst NICHT an der Administratorrolle:
        Wer die Anlage betreibt, muss nicht sehen koennen, wer was gefragt
        hat.
        """
        # A1-Fix (live bestaetigt): Ein Authorization-Kopf stiftet
        #   nur dann Identitaet, wenn AnythingLLM ihn bestaetigt. darf_sehen
        #   ist ein ODER - ein gueltiger ki4ki_zugang-Cookie sagt
        #   "angemeldet", aber NICHT wer, und konto_aus liest genau diesen
        #   ungeprueften Kopf (base64, keine Signatur). Ohne diese Zeile
        #   uebernimmt ein selbstgebauter Kopf eine fremde Identitaet und
        #   liest fremde Vorgaenge. Cookie-only (kein Kopf) laeuft
        #   unveraendert und faellt auf die an den Cookie gebundene Kennung.
        if (self.headers.get("Authorization") or "").strip() and \
                not angemeldet(self.headers):
            self._fehler(401, "Nicht angemeldet. Bitte zuerst in der Oberfläche "
                              "anmelden und den Link dann noch einmal öffnen.")
            return
        if not darf_sehen(self.headers):
            self._fehler(401, "Nicht angemeldet. Bitte zuerst in der Oberfläche "
                              "anmelden und den Link dann noch einmal öffnen.")
            return
        konto = pruefprotokoll.pseudonym(konto_aus_anfrage(self.headers))

        # Die eigene Auskunft braucht kein Einsichtsrecht - sie liefert
        # ausschliesslich die Vorgaenge des Fragenden selbst.
        if pfad == "/protokoll/eigenes":
            self._json({"kennung": konto,
                        "vorgaenge": pruefprotokoll.eigene_eintraege(konto)})
            return

        if not _darf_einsehen(self.headers):
            # Wortgleich mit "nicht vorhanden": Wer kein Einsichtsrecht
            # hat, soll nicht einmal erfahren, dass es die Ansicht gibt.
            self._fehler(404, "Nicht gefunden.")
            return

        seit = (felder.get("seit") or [None])[0]
        bis = (felder.get("bis") or [None])[0]

        if pfad == "/protokoll/ausfuhr":
            eintraege = pruefprotokoll.alle_eintraege(seit, bis)
            if (felder.get("format") or [""])[0] == "csv":
                zeilen = ["nr;zeitpunkt;kennung;bereich;weg;regel;verdikt;"
                          "frage;gesuchte_fassung;fundstellen;dauer_ms"]
                for e in eintraege:
                    if e.get("art") != "frage":
                        continue
                    zeilen.append(";".join(_csv_feld(w) for w in (
                        e.get("seq"), e.get("ts"), e.get("konto"),
                        e.get("bereich"), e.get("weg"), e.get("regel"),
                        e.get("verdikt"), e.get("frage_original"),
                        e.get("frage_gesucht"),
                        " | ".join("%s S.%s" % (f.get("dok"), f.get("seiten"))
                                   for f in (e.get("fundstellen") or [])),
                        e.get("dauer_ms"))))
                daten = "\n".join(zeilen).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition",
                                 'attachment; filename="protokoll.csv"')
                self.send_header("Content-Length", str(len(daten)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(daten)
                return
            self._json({"eintraege": eintraege})
            return

        # Uebersicht: Kennzahlen plus der Nachweis, dass die Kette haelt.
        zahlen = pruefprotokoll.kennzahlen(seit, bis)
        ketten = []
        try:
            for d in sorted(os.listdir(pruefprotokoll.ORDNER)):
                if not d.endswith(".jsonl"):
                    continue
                heil, n, zeile = pruefprotokoll.kette_pruefen(
                    os.path.join(pruefprotokoll.ORDNER, d))
                ketten.append({"tag": d[:10], "eintraege": n,
                               "lueckenlos": heil,
                               "bruch_in_zeile": zeile})
        except Exception:
            traceback.print_exc(file=sys.stderr)
        self._json({"kennzahlen": zahlen, "ketten": ketten,
                    "einstellungen": pruefprotokoll.EINSTELLUNG})

    def _festhalten(self, art, frage, antwort, gesucht=None, quellen=None,
                    pruefungen=None, seit=None, ausgefallen=None):
        """Einen Vorgang ins eigene Protokoll schreiben.
        """
        try:
            GESPRAECHE.antwort_merken(
                GESPRAECHE.kennung(self.path, self.headers), antwort)
        except Exception:
            pass
        try:
            m = re.match(r"^/api/(?:v1/)?workspace/([^/]+)"
                         r"(?:/thread/([^/]+))?", self.path or "")
            fund = []
            try:
                if art in ("bestand", "zusammenfassung", "rueckfrage",
                           "wahl-alle", "e2b", "anhang", "meta", "allgemein",
                           "bild", "faden", "fakten", "beschwerde", "zweifel",
                           "anlage", "vergleich", "abkuerzung", "export",
                           "gespraech", "pruefung", "rolle", "fundstellen"):
                    import time as _t
                    _ws = (m.group(1) if m else "") or ""
                    # I-3: kein Rueckfall auf ein gemeinsames "bereich|default" - ohne
                    #   bestimmbares Konto wird nichts abgelegt.
                    _schl = _nachtrag_schluessel(self.path, self.headers)
                    _erste = bool(_schl) and not (_nachtrag_alle().get(_schl))
                    if _schl:
                        _nachtrag_merken(_schl, frage or "", antwort or "",
                                         quellen or [], int(self._angekommen or _t.time()), self._anfrage)
                    if _erste and m and m.group(2):
                        self._thread_benennen(_ws, m.group(2), frage or "")
            except Exception:
                pass
            for p in (pruefungen or []):
                if not p.get("doku"):
                    continue
                fund.append({"dok": p["doku"], "seiten": p.get("seiten"),
                             "urteil": p.get("urteil")})
            if not fund:
                for q in (quellen or [])[:9]:
                    if q.get("title"):
                        fund.append({"dok": q["title"]})
            # Die Urteile heissen woertlich, geglaettet, teilweise,
            # ungedeckt, zu_kurz (veredeln.bilanz). Ein erfundenes
            # "belegt" abzufragen liefert immer False - dann steht im
            # Protokoll jede belegte Antwort als unbelegt, und das ist
            # schlimmer als gar keine Angabe. Genau so ist es passiert.
            zaehlung = {}
            for p in (pruefungen or []):
                u = p.get("urteil")
                if u:
                    zaehlung[u] = zaehlung.get(u, 0) + 1
            if ausgefallen is None:
                ausgefallen = AUSFALL_HINWEIS in (antwort or "")
            if ausgefallen:
                urteil = "pruefung_ausgefallen"
            elif zaehlung.get("woertlich") or zaehlung.get("geglaettet"):
                urteil = "belegt"
            elif zaehlung.get("teilweise"):
                urteil = "teilweise"
            elif zaehlung:
                urteil = "unbelegt"
            elif quellen:
                urteil = "ohne_zitate"
            else:
                urteil = "eigen"
            _werkzeuge, _weitere = pruefprotokoll.werkzeugliste(getattr(self, "_werkzeugaufrufe", None))
            self._werkzeugaufrufe = []
            pruefprotokoll.schreibe(
                art="frage",
                konto=pruefprotokoll.pseudonym(konto_aus_anfrage(self.headers)),
                bereich=m.group(1) if m else None,
                faden=(m.group(2) if m else None) or "-",
                weg="browser" if "/v1/" not in (self.path or "") else "dienst",
                regel=art,
                absicht=getattr(self, "_absicht_protokoll", None),
                kontext=(lambda k: {a: b for a, b in k.items() if b} or None)(stoerfall.erkennen(frage or "")),
                frage_original=frage,
                # Beide Fassungen, immer: Ohne die umgeschriebene Suche
                # laesst sich spaeter nicht nachvollziehen, warum eine
                # Frage gefunden hat oder eben nicht.
                frage_gesucht=gesucht if gesucht and gesucht != frage else None,
                antwort=antwort,
                verdikt=urteil,
                # Die Zaehlung je Urteil ist die Grundlage fuer die
                # Wirksamkeitsmessung (K5) - ohne sie liesse sich spaeter
                # nur sagen, DASS geprueft wurde, nicht mit welchem Ergebnis.
                bilanz=zaehlung or None,
                fundstellen=fund or None,
                werkzeuge=_werkzeuge or None,
                werkzeuge_weitere=_weitere or None,
                dauer_ms=int((time.time() - seit) * 1000) if seit else None)
        except Exception:
            traceback.print_exc(file=sys.stderr)

    def _json_antwort(self, text, art, frage=None):
        """Eine fertige Antwort ausliefern, ohne AnythingLLM zu fragen."""
        # Die Katalogzeile nur, wo wirklich kein Modell beteiligt war.
        text = (text or "") + (_katalog_zeile() if art in ("bestand", "rueckfrage") else "") \
            + _netz_hinweis_zeile()
        # Genau diese Faelle fehlen in AnythingLLMs Verlauf vollstaendig -
        # Bestandsauskunft, Zusammenfassung, Rueckfrage. Das hier ist der
        # JSON-Weg; der Browser-Weg haengt in _bestandsauskunft und
        # _zusammenfassung, weil er ueber den Datenstrom antwortet.
        self._festhalten(art, frage, text)
        daten = json.dumps({
            "id": art,
            "type": "textResponse",
            "textResponse": deckblatt_vermerken(text),
            "sources": [],
            "close": True,
            "error": None,
        }, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(daten)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(daten)

    def _chat_json(self):
        """Der Weg fuer Maschinen: eine JSON-Antwort, geprueft zurueck."""
        koerper = self._koerper()
        try:
            _leib = json.loads(koerper or b"{}") or {}
            frage_roh = _leib.get("message") or ""
            self._vektor_wunsch = vektorsuche.wunsch(self.path, self.headers, _leib, API_SCHLUESSEL)
            _sitzung = str(_leib.get("sessionId") or "").strip()
            if _sitzung and self.headers.get("X-KI4KI-Faden") is None:
                self.headers["X-KI4KI-Faden"] = re.sub(r"[^A-Za-z0-9_.:-]", "_", _sitzung)[:80]
        except Exception:
            frage_roh = ""

        # Erst die Wege, die auch der Browser nimmt (Katalog, Bestand, Stufe 2).
        try:
            if frage_roh and self._json_ueber_gespraech(frage_roh):
                return
        except Exception:
            traceback.print_exc(file=sys.stderr)

        # Dieselbe Einordnung wie im Browser-Weg - damit n8n und das
        # Partner-Paket nicht auf halbem Stand bleiben.
        gesucht_text, begonnen = None, time.time()
        gespraech, art, gegenstand = None, "normal", None
        try:
            gespraech = GESPRAECHE.kennung(self.path, self.headers)
            gegenstand = GESPRAECHE.letzter_gegenstand(gespraech)
            art = assistent.einordnen(frage_roh, hat_verlauf=bool(gegenstand))
            art = _wahl_beantwortet(gespraech, frage_roh, art)
            if art != "normal":
                print("[Assistent/json] %s" % art,
                      file=sys.stderr, flush=True)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            art = "normal"

        # KI4KI-TOR-JSON2: Der Riegel fuer den JSON-Weg (n8n und eigene
        # Skripte). Der erste Einbau landete im Browser-Weg, weil der
        # Textanker in beiden Methoden vorkommt - dieser hier wurde ueber
        # den Syntaxbaum in _chat_json gesetzt.
        if art in ("bestand", "zusammenfassung") and not \
                bereich_sichtbar(self.path, self.headers):
            self._bereich_abweisen()
            return

        if art == "bestand" and not assistent.ist_inhaltsfrage(frage_roh) and not assistent.ist_bildwunsch(frage_roh):
            try:
                titel = titel_im_bereich(self.path, self.headers)
                bereich = titel is not None      # [] = bekannter, leerer Bereich
                if titel is None:
                    BESTAND.aktualisiere()
                    # A2: nicht der ganze Bestand, nur was erlaubt ist
                    titel = nur_erlaubte(BESTAND.titel(), self.headers)
                text = assistent.bestandsauskunft(frage_roh, titel,
                                                  bereich=bereich or None)
                if text:
                    GESPRAECHE.merken(gespraech, frage_roh, "bestand", [])
                    self._json_antwort(text, "bestand", frage_roh)
                    return
            except Exception:
                traceback.print_exc(file=sys.stderr)

        if art == "zusammenfassung":
            try:
                BESTAND.aktualisiere()
                # A2: der Rueckfall siebt nach Recht, sonst fasst die
                # Anlage ein fremdes Dokument zusammen.
                auswahl = namen_der_anfrage(self.path, self.headers)
                # Steht eine Rueckfrage offen, wird nur noch unter den
                # aufgezaehlten Titeln gewaehlt - sonst streut dieselbe
                # Frage erneut ueber den ganzen Bestand und die Anlage
                # fragt zum zweiten Mal dasselbe.
                vorwahl = GESPRAECHE.offene_wahl(gespraech)
                if vorwahl and assistent.ist_alle_wahl(frage_roh):
                    _abriss = self._alle_kurzabriss(vorwahl)
                    self._json_antwort(
                        _abriss or assistent.alle_nicht_moeglich(vorwahl),
                        "wahl-alle", frage_roh)
                    return
                gewaehlt, kandidaten = assistent.dokument_gemeint(
                    frage_roh, vorwahl or auswahl)
                if not gewaehlt and len(kandidaten) > 1:
                    liste = "\n".join("- %s" % assistent.dokument_zeile(k)
                                       for k in kandidaten[:10])
                    GESPRAECHE.wahl_merken(gespraech, kandidaten[:10])
                    GESPRAECHE.merken(gespraech, frage_roh,
                                      "zusammenfassung", [])
                    self._json_antwort(
                        "Welches Dokument meinst du? Nenn Kennung oder Verfasser "
                        "oder wähle aus der Liste%s:\n\n"
                        % (" (die ersten 10 von %d)" % len(kandidaten)
                           if len(kandidaten) > 10 else "") + liste,
                        "rueckfrage", frage_roh)
                    return
                if gewaehlt:
                    GESPRAECHE.wahl_vergessen(gespraech)
                if not gewaehlt and not kandidaten:
                    _faden_dok = GESPRAECHE.letztes_dokument(gespraech)
                    if _faden_dok and _faden_dok in auswahl and \
                            assistent.bezieht_sich_auf_vorheriges(frage_roh):
                        gewaehlt = _faden_dok
                if gewaehlt:
                    schluessel = bestandsschluessel(gewaehlt)
                    dok = BESTAND.hol(schluessel) if schluessel else None
                    if dok and _zusammenfassungstext(dok).strip():
                        text, _gelesen, _ganz = self._zusammenfassung_ganz(
                            dok, gewaehlt)
                        if text:
                            text += "\n\n---\n" + zusammenfassungs_fuss(
                                gewaehlt, _ganz, _gelesen)
                            GESPRAECHE.merken(gespraech, frage_roh,
                                              "zusammenfassung", [])
                            GESPRAECHE.dokument_merken(gespraech, gewaehlt)
                            self._json_antwort(text, "zusammenfassung", frage_roh)
                            return
            except Exception:
                traceback.print_exc(file=sys.stderr)

        if art == "folgefrage" and gegenstand:
            try:
                gesucht = assistent.anreichern(frage_roh, gegenstand)
                if gesucht != frage_roh:
                    d = json.loads(koerper or b"{}") or {}
                    d["message"] = gesucht
                    gesucht_text = gesucht
                    koerper = json.dumps(d, ensure_ascii=False).encode()
                    print("[Assistent/json] gesucht wird: %d Zeichen" % len(gesucht),
                          file=sys.stderr, flush=True)
            except Exception:
                traceback.print_exc(file=sys.stderr)

        if art == "negativfrage":
            # KI4KI-NEGATIV-SUCHE: Positive Form plus Optionstexte.
            # "Was ist keine Aufgabe des Extruders" findet nichts -
            # "keine Aufgabe" steht in keinem Dokument. Gesucht wird
            # nach den Aufgaben und nach jeder Option einzeln.
            try:
                _neg = assistent.negativ_suchtext(frage_roh)
                if _neg:
                    d = json.loads(koerper or b"{}") or {}
                    d["message"] = _neg
                    gesucht_text = _neg
                    koerper = json.dumps(
                        d, ensure_ascii=False).encode()
                    print("[Assistent/json] Negativfrage, Suche umgedreht",
                          file=sys.stderr, flush=True)
            except Exception:
                traceback.print_exc(file=sys.stderr)

        if art == "verfahren":
            try:
                kern = assistent.such_verdichten(frage_roh)
                if kern:
                    d = json.loads(koerper or b"{}") or {}
                    d["message"] = such_nachricht(frage_roh, kern)
                    gesucht_text = d["message"]
                    koerper = json.dumps(d, ensure_ascii=False).encode()
                    print("[Assistent/json] Fachbegriffe vorangestellt (%d Zeichen)"
                          % len(kern), file=sys.stderr, flush=True)
            except Exception:
                traceback.print_exc(file=sys.stderr)

        # WOERTLICHE FUNDSTELLEN BEILEGEN
        #
        # Die Aehnlichkeitssuche findet seltene Fachbegriffe nicht: Gemessen
        # enthielt bei "Was ist Mastizieren?" KEINE der 100
        # gelieferten Textstellen das Wort - es steht aber in vier Arbeiten,
        # eine davon mit eigener Ueberschrift. Alle 100 Bewertungen lagen in
        # einem Band von 0,078; die Suche unterscheidet dort nicht.
        #
        # Deshalb hier: Fachwoerter aus der Frage ziehen, im Wortverzeichnis
        # nachschlagen, welche Arbeiten sie enthalten, und die woertlichen
        # Stellen beilegen. Ueber das Verzeichnis dauert das rund eine
        # Sekunde; ohne es waeren es zweieinhalb Minuten.
        #
        # Nur bei SELTENEN Woertern. Ein Wort aus 68 Arbeiten
        #   unterscheidet nichts - dort loest die Suche nichts aus.
        _zusatz = ""
        try:
            _d = json.loads(koerper or b"{}") or {}
            # A3: auch im JSON-Weg nur in erlaubten Arbeiten woertlich suchen.
            _pruef = bereichs_pruefer(self.path, self.headers)
            _zusatz = "" if _pruef is None else wortsuche.zusatz_zur_frage(
                BESTAND, _d.get("message") or frage_roh, erlaubt=_pruef,
                melden=lambda m: print("[Wortsuche/json] %s" % _ohne_zitat(m),
                                       file=sys.stderr, flush=True))
            if _zusatz:
                _d["message"] = "%s\n\n%s" % (_d.get("message") or frage_roh,
                                                 _zusatz)
                koerper = json.dumps(_d, ensure_ascii=False).encode()
        except Exception:
            traceback.print_exc(file=sys.stderr)

        req = urllib.request.Request(ZIEL + self.path, data=koerper,
                                     method="POST")
        for k, v in self.headers.items():
            if k.lower() not in ("host", "content-length", "connection",
                                 "accept-encoding"):
                req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=3600) as r:
                antwort = json.load(r)
        except urllib.error.HTTPError as e:
            daten = e.read()
            self.send_response(e.code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(daten)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(daten)
            return
        except Exception as e:
            print("[Assistent/json] nicht erreichbar: %s" % e, file=sys.stderr, flush=True)
            self._fehler(502, TEXT_NICHT_ERREICHBAR)
            return

        roh = antwort.get("textResponse") or ""
        try:
            frage = (json.loads(koerper or b"{}") or {}).get("message") or ""
        except Exception:
            frage = ""
        namen = []
        for q in antwort.get("sources") or []:
            t = q.get("title") or q.get("docSource") or ""
            if t and t not in namen:
                namen.append(t)
        _quellstaemme = {(t[:-3] if t.endswith(".md") else t) for t in namen}
        pruefungen = []
        try:
            with PRUEFSPERRE:
                BESTAND.aktualisiere()
                geprueft, pruefungen = veredeln.veredele(
                    roh, _pruefnamen(namen, _zusatz), BESTAND, belege_unten=True)
            geprueft = _themenfremde_nennungen_tilgen(geprueft)
            _g = marken_verlinken(mit_verweisen(geprueft, pruefungen,
                                                _quellstaemme, _pruef),
                                  pruefungen)
            # Wie im Browser-Weg: genannte Dokumente verifiziert verlinken.
            _schnitt = _g.find("**Belege**")
            _kopf = _g[:_schnitt] if _schnitt > 0 else _g
            _rest = _g[_schnitt:] if _schnitt > 0 else ""
            _kopf, _wieviele = nennungen_verlinken(_kopf, _quellstaemme)
            _g = _kopf + _rest
            if _wieviele:
                _g += "\n\n" + nennungshinweis(_wieviele)
            _ANFRAGE.frage, _ANFRAGE.namen = frage, list(namen)
            antwort["textResponse"] = _g + "\n\n" + bilanzzeile(pruefungen, roh)
            antwort["textResponse"] = ohne_bildleugnung(
                antwort["textResponse"], "/abbildung?dok=" in antwort["textResponse"])
            antwort["belegpruefung"] = veredeln.bilanz(pruefungen)
            antwort["fundstellen"] = [veredeln.fundstelle(p)
                                      for p in pruefungen if p.get("doku")]
            antwort["sources"] = quellen_veredeln(antwort.get("sources") or [])
            gedaechtnis_merken(roh, antwort["textResponse"],
                               antwort["sources"], oberflaeche=False)       # JSON-Weg: Maschinen (R3)
            # Der Weg fuer n8n und eigene Dienste gehoert genauso ins
            # Protokoll wie der Browser - das ist der automatisierte
            # Verkehr, nach dem bei einer Pruefung als Erstes gefragt wird.
            self._festhalten(art, frage_roh, antwort["textResponse"],
                             gesucht=gesucht_text,
                             quellen=antwort.get("sources"),
                             pruefungen=pruefungen, seit=begonnen)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            antwort["textResponse"] = pruefung_ausgefallen(roh)
            antwort["belegpruefung"] = {"ausgefallen": True}
            try:
                self._festhalten(art, frage_roh, antwort["textResponse"],
                                 gesucht=gesucht_text,
                                 quellen=antwort.get("sources"), seit=begonnen)
            except Exception:
                traceback.print_exc(file=sys.stderr)

        # Dieselben Hinweise wie im Browser-Weg: Rueckfrage, wenn die
        # Fundstellen streuen; Warnung, wenn ein Vergleich nur einseitig
        # gedeckt ist.
        try:
            zusatz = []
            if art != "vergleich":
                hinweis = assistent.mehrdeutig(antwort.get("sources") or [])
                if hinweis:
                    zusatz.append(hinweis)
            if art == "vergleich":
                luecke = assistent.vergleich_gedeckt(
                    assistent.vergleichsteile(frage_roh),
                    antwort.get("sources") or [], roh)
                if luecke:
                    zusatz.append(luecke)
            # KI4KI-NACHTRAG-JSON: derselbe Nachtrag wie im Browser. Beide
            # Wege muessen dasselbe antworten, sonst weichen n8n-Ergebnis
            # und Bildschirm voneinander ab - ein Fehler, der lange
            # unbemerkt bleibt.
            zusatz.extend(nachtraege(
                art, frage_roh, roh, antwort.get("sources") or [],
                modell=lambda a: self._modell_fragen(a, 120, heilen=False),
                pruefungen=pruefungen,
                geprueft=antwort.get("textResponse") or ""))
            if zusatz:
                antwort["textResponse"] = (
                    (antwort.get("textResponse") or "")
                    + "\n\n" + "\n\n".join(zusatz))
            if gespraech:
                GESPRAECHE.merken(gespraech, frage_roh, art,
                                  antwort.get("sources") or [])
        except Exception:
            traceback.print_exc(file=sys.stderr)
        daten = json.dumps(deckblatt_ausgabe(antwort), ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(daten)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(daten)

    def _alle_kurzabriss(self, kandidaten):
        """Auf "alle": je Dokument ein kurzer eigener Abriss statt einer
        Sackgasse. KEINE Mega-Zusammenfassung aller Werke in einem Zug (das
        waere "alles und nichts"), sondern ein knapper Abriss pro Werk.
        Liefert den zusammengesetzten Text oder "" - dann faellt der Aufrufer
        auf den bisherigen Hinweistext zurueck (fail-safe)."""
        teile = []
        for k in (kandidaten or [])[:5]:
            try:
                schluessel = bestandsschluessel(k)
                dok = BESTAND.hol(schluessel) if schluessel else None
                text = _zusammenfassungstext(dok)
                if not text.strip():
                    continue
                titel = assistent._titel_saubern(k)
                auftrag = ("Fasse den Anfang dieses Fachdokuments in 2 bis 4 "
                           "Saetzen zusammen: worum geht es, was sind die "
                           "Kernpunkte. Nur der Abriss, keine Einleitung, "
                           "nichts erfinden." + chr(10) + chr(10)
                           + "TITEL: " + titel + chr(10) + chr(10)
                           + "TEXT:" + chr(10) + text[:10000])
                abriss = (self._modell_fragen(auftrag, zeitgrenze=120) or "").strip()
                if abriss:
                    teile.append("**" + titel + "**" + chr(10) + abriss)
            except Exception:
                traceback.print_exc(file=sys.stderr)
        if not teile:
            return ""
        kopf = ("Kurzfassung je Dokument. Für eine ausführliche "
                "Zusammenfassung nenn eines davon." + chr(10) + chr(10))
        return kopf + (chr(10) + chr(10)).join(teile)

    def _zusammenfassung_ganz(self, dok, titel, melden=None, auftrag=None, fr=None):
        """Liefert (text, gelesen, gesamt). "gelesen" geht in den Fuss unter
        der Antwort und muss deshalb die wirklich gelesene Menge sein, nicht
        die erhoffte.

        mehrstufig.zusammenfassen() zerlegt den Text in Stuecke von je
        110.000 Zeichen, fasst jedes einzeln zusammen und verbindet die
        Teile. Gemessen: Die Zeit je Stueck ist nahezu gleich, ob
        18.000 oder 72.000 Zeichen darin stehen - der Aufwand steckt im
        Aufruf, nicht in der Textmenge. Deshalb wenige grosse Stuecke.

        melden() darf None sein. Im Browser haengt daran die Statuszeile:
        Wer bei einer Dissertation zehn Minuten wartet, muss sehen, dass
        etwas passiert - sonst haelt er die Anlage fuer haengengeblieben.

        Mit Frist `fr` (Spec 1.3) bekommt jeder Modellaufruf die Restzeit; ohne
          Restzeit oder bei Zeitueberschreitung kommt mehrstufig.ZeitAus. Ist
          dann nichts gelesen, wirft diese Funktion ZeitAus weiter - kein
          48.000-Zeichen-Rueckfall ohne Restzeit.
        """
        ganz = _zusammenfassungstext(dok)
        frage = self._modell_fragen
        if fr is not None:
            def frage(auftrag_text):
                z = fr.fuer_modell(900, schlusszug_frei=True)
                if z is None:
                    raise mehrstufig.ZeitAus("keine Restzeit")
                try:
                    return self._modell_fragen(auftrag_text, zeitgrenze=z)
                except TimeoutError:
                    raise mehrstufig.ZeitAus("Zeitgrenze im Modellaufruf")
        try:
            e = mehrstufig.zusammenfassen(ganz, titel, frage, melden, auftrag=auftrag)
            if e and (e.get("text") or "").strip():
                return e["text"], int(e.get("zeichen") or 0), len(ganz)
            if e and e.get("zeit_aus"):
                raise mehrstufig.ZeitAus("nichts gelesen")
            print("mehrstufig lieferte nichts fuer %r" % (titel,),
                  file=sys.stderr)
        except mehrstufig.ZeitAus:
            raise
        except Exception:
            traceback.print_exc(file=sys.stderr)

        # Rueckfallweg: lieber eine gekuerzte Zusammenfassung als gar keine.
        # Der Fuss nennt dann die 48.000 - stillschweigend auf sieben
        # Prozent zurueckzufallen waere genau der alte Fehler.
        if auftrag:
            gekuerzt = ganz[:48000]
            return (frage(mehrstufig.auftrag_direkt(gekuerzt, titel, auftrag)),
                    len(gekuerzt), len(ganz))
        _auftrag, _ = assistent.zusammenfassungs_auftrag(ganz, titel)
        return frage(_auftrag), min(len(ganz), 48000), len(ganz)

    def _modell_name_hier(self):
        """Der Name des Modells, das fuer DIESEN Bereich antwortet - fuer
        ehrliche Fusszeilen (sonst stand "gemma4:12b" unter Qwen-Antworten)."""
        try:
            _mm = re.match(r"^/api/(?:v1/)?workspace/([^/]+)", self.path or "")
            return (modell_fuer_bereich(_mm.group(1)) if _mm else None) or MODELL_NAME
        except Exception:
            return MODELL_NAME

    def _modell_fragen(self, auftrag, zeitgrenze=900, modell=None,
                       denken=False, heilen=True):
        """Das Sprachmodell direkt fragen - ohne Suche, ohne AnythingLLM.

        Nur fuer Faelle, in denen der Text schon feststeht und gar nicht
        gesucht werden soll. Alles andere gehoert weiter durch die
        gewoehnliche Kette, damit Belegpruefung und Quellen erhalten
        bleiben.
        """
        if zeitgrenze is None:
            zeitgrenze = 900
        if modell is None:
            try:
                _mm = re.match(r"^/api/(?:v1/)?workspace/([^/]+)", self.path or "")
                modell = modell_fuer_bereich(_mm.group(1)) if _mm else None
            except Exception:
                modell = None
        daten = json.dumps({
            "model": modell or MODELL_NAME,
            "messages": [{"role": "user", "content": auftrag}],
            "stream": False,
            "think": False,
            "options": {"temperature": 0.2, "num_ctx": 65536},
            "keep_alive": "24h",
        }).encode()
        # Siehe ollamaruf.py: ohne echtes Schliessen rechnet
        #   Ollama nach einer Zeitueberschreitung weiter.
        antwort = ollamaruf.fragen(MODELL_ZIEL, daten, zeitgrenze)
        _text = ((antwort.get("message") or {}).get("content") or "").strip()
        # REGEL fuer neue Aufrufer: heilen=False, wenn das Ergebnis
        #   geprueft, zerlegt, gespeichert oder weiterverarbeitet wird -
        #   heilen bleibt an, wenn es dem Menschen gezeigt wird.
        # "zu lang" nur an der Laengengrenze; die meldet Ollama (done_reason).
        return assistent.abgerissenes_ende_heilen(
            _text, an_grenze=gespraechsmodus.abgeschnitten(antwort)) if heilen else _text

    def _zusammenfassung(self, frage, erzwinge=None):
        """Ein ganzes Dokument zusammenfassen.

        Rueckgabe True, wenn erledigt (auch bei einer Rueckfrage). Bei
        False laeuft die Frage den gewoehnlichen Weg - dann bekommt der
        Nutzer wenigstens eine Antwort aus Fundstellen.
        """
        # KI4KI-TOR: Ohne Zugang zu diesem Bereich wird nichts
        # beantwortet - auch nicht "hilfsweise" aus dem Gesamtbestand.
        # Wortgleich mit AnythingLLM, damit der Unterschied nicht verraet,
        # dass der Bereich existiert.
        if not bereich_sichtbar(self.path, self.headers):
            self._bereich_abweisen()
            return True

        BESTAND.aktualisiere()
        im_bereich = titel_im_bereich(self.path, self.headers)
        # Erst im Arbeitsbereich suchen, dann im Gesamtbestand. Sonst
        # wuerde ein Dokument zusammengefasst, das der Fragende in seinem
        # Bereich gar nicht sehen darf.
        # KI4KI-KEIN-AUSWEICHEN: Der Gesamtbestand ist nur
        # erlaubt, wenn der Zugang zum Bereich bestaetigt ist.
        auswahl = im_bereich if im_bereich is not None else (
            nur_erlaubte(BESTAND.titel(), self.headers)
            if bereich_sichtbar(self.path, self.headers) else [])
        # Wie im Browser-Weg: Steht eine Rueckfrage offen, wird nur noch
        # unter den aufgezaehlten Titeln gewaehlt. Der Riegel gehoert in
        # BEIDE Wege - zuvor sass der Torwaechter nur in den Methoden,
        # die allein der Browser aufruft, und der JSON-Weg blieb offen.
        gespraech = GESPRAECHE.kennung(self.path, self.headers)
        vorwahl = GESPRAECHE.offene_wahl(gespraech)
        if vorwahl and assistent.ist_alle_wahl(frage):
            _antwort_alle = (self._alle_kurzabriss(vorwahl)
                             or assistent.alle_nicht_moeglich(vorwahl))
            self._festhalten("wahl-alle", frage, _antwort_alle)
            self._sende_strom([
                {"uuid": _neue_marke("zusammenfassung"),
                 "type": "textResponseChunk",
                 "textResponse": _antwort_alle,
                 "sources": [], "close": False, "error": False},
                {"uuid": _neue_marke("zusammenfassung"),
                 "type": "textResponseChunk", "textResponse": "",
                 "sources": [], "close": True, "error": False},
            ])
            return True
        gewaehlt, kandidaten = assistent.dokument_gemeint(
            frage, vorwahl or auswahl)
        if erzwinge and erzwinge in auswahl:
            gewaehlt, kandidaten = erzwinge, [erzwinge]
        if gewaehlt:
            GESPRAECHE.wahl_vergessen(gespraech)
        # FADEN-DOKUMENT: Nennt die Frage kein Dokument ("Schreib mir eine
        #   gesamte Zusammenfassung"), ist das gemeint, worum es in diesem
        #   Faden zuletzt ging.
        if not gewaehlt and not kandidaten:
            _faden_dok = GESPRAECHE.letztes_dokument(gespraech)
            if _faden_dok and _faden_dok in auswahl and \
                    assistent.bezieht_sich_auf_vorheriges(frage):
                gewaehlt = _faden_dok
                print("[Assistent] Faden-Dokument: %r" % _faden_dok,
                      file=sys.stderr, flush=True)

        _klaer = False
        if not gewaehlt and not kandidaten and len(auswahl) > 1 and \
                assistent.bezieht_sich_auf_vorheriges(frage):
            kandidaten = list(auswahl)[:10]
            _klaer = True

        if not gewaehlt and len(kandidaten) > 1:
            liste = "\n".join("- %s" % assistent.dokument_zeile(k)
                               for k in kandidaten[:10])
            _kopf = ("Welches Dokument meinst du? Nenn Kennung oder "
                     "Verfasser oder eines aus der Liste:" if _klaer
                     else "Dazu passen mehrere Dokumente. Welches meinst du?")
            if _klaer and len(auswahl) > 10:
                liste += "\n\n*Die ersten 10 von %d Dokumenten im Arbeitsbereich.*" % len(auswahl)
            GESPRAECHE.wahl_merken(gespraech, kandidaten[:10])
            GESPRAECHE.merken(gespraech, frage, "zusammenfassung", [])
            self._festhalten("rueckfrage", frage, _kopf + " " + liste)
            self._sende_strom([
                {"uuid": _neue_marke("zusammenfassung"), "type": "textResponseChunk",
                 "textResponse": (_kopf + "\n\n" + liste),
                 "sources": [], "close": False, "error": False},
                {"uuid": _neue_marke("zusammenfassung"), "type": "textResponseChunk",
                 "textResponse": "", "sources": [],
                 "close": True, "error": False},
            ])
            return True

        if not gewaehlt:
            return False

        schluessel = bestandsschluessel(gewaehlt)
        dok = BESTAND.hol(schluessel) if schluessel else None
        if not dok or not _zusammenfassungstext(dok).strip():
            print("[Assistent] kein Volltext zu %r (Schluessel %r) - "
                  "gewoehnlicher Weg" % (gewaehlt, schluessel),
                  file=sys.stderr, flush=True)
            return False

        self._strom_beginnen()
        stand = "zusammenfassung-%d" % id(self)
        # Docling setzt [[SEITE]] nur ZWISCHEN den Seiten: ein einseitiges
        # Dokument hat null Marken, ein zweiseitiges eine. Die Zahl waere
        # also immer um eins zu niedrig - und bei kurzen Dokumenten sagt
        # sie ohnehin nichts ueber die Wartezeit. Deshalb erst ab drei.
        seiten = len(dok.marken) + 1 if dok.marken else 0
        # Ein DOKUMENT-AUFTRAG (Praesentation, Gliederung, Handout ...) nutzt
        # denselben Volltext-Weg - die Frage selbst ist die Aufgabe.
        _auftrag = frage if assistent.ist_dokument_auftrag(frage) else None
        self._stand(stand, "Lese *%s* vollständig%s und %s – "
                    "das dauert länger als eine gewöhnliche Frage …"
                    % (assistent._titel_saubern(gewaehlt),
                       " (%d Seiten)" % seiten if seiten >= 3 else "",
                       "erledige den Auftrag" if _auftrag
                       else "fasse zusammen"))
        try:
            text, _gelesen, _ganz = self._zusammenfassung_ganz(
                dok, gewaehlt, lambda m: self._stand(stand, m),
                auftrag=_auftrag)
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            self._stand_weg(stand)
            self._strom_stueck(
                {"uuid": _neue_marke("zusammenfassung"), "type": "textResponseChunk",
                 "textResponse": "Die Zusammenfassung ist nicht zustande gekommen. "
                                 "Stell die Frage bitte noch einmal; klappt es wieder nicht, "
                                 "frag nach einem bestimmten Kapitel.",
                 "sources": [], "close": True, "error": False})
            self._strom_schliessen()
            return True

        if not text:
            self._stand_weg(stand)
            self._strom_schliessen()
            return False

        text += "\n".join(["", "---",
                           zusammenfassungs_fuss(gewaehlt, _ganz, _gelesen,
                                                 auftrag=bool(_auftrag))])
        if len(GESPRAECHE.verlauf_kurz(gespraech, 10)) < 2:
            text += "\n" + assistent.naechste_schritte("zusammenfassung", gewaehlt)

        self._festhalten("zusammenfassung", frage, text)
        GESPRAECHE.dokument_merken(gespraech, gewaehlt)
        self._stand_weg(stand)
        self._strom_stueck(
            {"uuid": _neue_marke("zusammenfassung"), "type": "textResponseChunk",
             "textResponse": text, "sources": [],
             "close": False, "error": False})
        self._strom_stueck(
            {"uuid": _neue_marke("zusammenfassung"), "type": "textResponseChunk",
             "textResponse": "", "sources": [],
             "close": True, "error": False})
        self._strom_schliessen()
        print("[Assistent] Zusammenfassung %s: %d Zeichen Vorlage, %d Antwort"
              % (gewaehlt, len(_zusammenfassungstext(dok)), len(text)),
              file=sys.stderr, flush=True)
        return True

    def _bilder_auswaehlen(self, dok, frage, aspekt="", ab=0, hoechstens=3):
        liste = self._abbildungen_liste(dok)
        if not liste:
            return []
        f = (frage or "").lower() + " " + (aspekt or "").lower()
        _wunsch = None
        for w, art in (("diagramm", ("Diagramm", "Flussdiagramm")), ("kurve", ("Diagramm",)), ("plot", ("Diagramm",)), ("grafik", ("Diagramm", "Flussdiagramm", "Schema")),
                       ("foto", ("Foto",)), ("aufnahme", ("Foto",)), ("zeichnung", ("Zeichnung", "Schema")), ("schema", ("Schema", "Flussdiagramm", "Zeichnung")),
                       ("tabelle", ("Tabelle",)), ("formel", ("Formel", "Strukturformel"))):
            if w in f:
                _wunsch = art
                break
        if _wunsch:
            arten = self._abbildungen_arten(dok)
            passend = [x for x in liste if arten.get(x[0]) in _wunsch]
            if passend:
                liste = passend
        if re.search(r"\bletzte[snr]?\b", f):
            return liste[-hoechstens:] if "letzten" in f else liste[-1:]
        if re.search(r"\berste[snr]?\b", f) and not aspekt:
            return liste[:1]
        terme = fadenfrage.suchwoerter(aspekt or "")
        if terme:
            passend = [x for x in liste if any(fadenfrage.anzahl(fadenfrage.gefaltet(x[2]), t) for t in terme)]
            if passend:
                return passend[ab:ab + hoechstens]
        if re.search(r"kern|ergebnis|wichtigst|zentral|haupt|fazit|schluss", f):
            hinten = liste[int(len(liste) * 0.6):] or liste
            return hinten[ab:ab + hoechstens]
        return liste[ab:ab + hoechstens]

    def _bild_antwort(self, frage, erzwinge=None, vorspann="", ab=0, aspekt=""):
        """KI4KI-BILD: Bildwunsch direkt aus dem Dokument beantworten.

        True = beantwortet. False = normaler Weg (der haengt Abbildungen der
        belegten Seiten ohnehin an).
        """
        if not BILD_ANTWORT or not (erzwinge or _ist_bildwunsch(frage)):
            return False
        if not erzwinge and assistent.ist_beschwerde(frage):
            return False
        if not bereich_sichtbar(self.path, self.headers):
            self._bereich_abweisen()
            return True
        # Nur Dokumente, die dieser Nutzer sehen darf (A2/A3).
        namen = titel_im_bereich(self.path, self.headers)
        if namen is None:
            BESTAND.aktualisiere()
            namen = nur_erlaubte(BESTAND.titel(), self.headers)
        if not namen:
            return False
        try:
            gewaehlt, _ = assistent.dokument_gemeint(frage, namen)
        except Exception:
            gewaehlt = None
        gespraech = GESPRAECHE.kennung(self.path, self.headers)
        nur_faden = None
        if erzwinge and erzwinge in namen:
            gewaehlt = nur_faden = erzwinge
        if not gewaehlt:
            _faden_dok = GESPRAECHE.letztes_dokument(gespraech)
            if _faden_dok and _faden_dok in namen and \
                    assistent.bezieht_sich_auf_vorheriges(frage):
                gewaehlt = nur_faden = _faden_dok
                print("[Bild] Faden-Dokument: %r" % _faden_dok,
                      file=sys.stderr, flush=True)
        if nur_faden:
            reihe = [nur_faden]
        elif gewaehlt:
            reihe = [gewaehlt] + [n for n in namen if n != gewaehlt]
        else:
            reihe = list(namen)
        _pdfs_erneuern_wenn_faellig()
        treffer = _abbildungs_seiten(frage, [], reihe)
        try:
            import abbildung
        except Exception:
            return False
        gute = []
        for doku, seite in treffer:
            pfad = PDFS.get(_pdf_schluessel(doku) or "")
            try:
                if pfad and abbildung.hat_abbildung(pfad, seite):
                    gute.append((doku, seite))
            except Exception:
                continue
            if len(gute) >= 3:
                break
        # Auswahl nach Aspekt/Position, wenn ein Dokument feststeht und keine
        #   Bildnummer genannt ist (sonst gilt die Nummer).
        if gewaehlt and not _BILDNUMMER.search(frage or ""):
            _aspekt = aspekt or ((getattr(self, "_absicht", None) or {}).get("aspekt") or "")
            _wahl = self._bilder_auswaehlen(gewaehlt, frage, _aspekt, ab=ab)
            if _wahl:
                gute = [(gewaehlt, s_) for _, s_, _ in _wahl]
        if not gute and nur_faden and self._bildmodell_seiten(nur_faden):
            return False
        if not gute and nur_faden:
            # Ehrlich bleiben statt in fremde Dokumente auszuweichen.
            _leer = vorspann + (
                     "In **%s** habe ich keine passende Abbildung gefunden. "
                     "Falls du ein anderes Dokument meinst: nenn "
                     "Kennung oder Verfasser."
                     % assistent._titel_saubern(nur_faden))
            self._festhalten("bild", frage, _leer)
            GESPRAECHE.merken(gespraech, frage, "bild", [])
            self._sende_strom([
                {"uuid": _neue_marke("bild"), "type": "textResponseChunk",
                 "textResponse": _leer, "sources": [], "close": False,
                 "error": False},
                {"uuid": _neue_marke("bild"), "type": "textResponseChunk",
                 "textResponse": "", "sources": [], "close": True,
                 "error": False},
            ])
            return True
        if not gute:
            return False
        # "das erste Diagramm" -> genau eines (das erste mit Unterschrift).
        if re.search(r"\b(?:das|die|den)\s+erste[nsr]?\b", frage or "", re.I):
            gute = gute[:1]
        nummer = _BILDNUMMER.search(frage)
        begonnen = time.time()
        modell_benutzt = False
        bloecke = []
        for doku, seite in gute:
            try:
                seiten = _seitentexte_pdf(_pdf_schluessel(doku)) or []
            except Exception:
                seiten = []
            seitentext = seiten[seite - 1] if 0 < seite <= len(seiten) else ""
            unterschrift = _bildunterschrift(
                seitentext, nummer.group(1) if nummer else None)
            dq = quote(str(doku), safe="")
            stelle = "/stelle?dok=%s&seite=%d" % (dq, seite)
            # Nur die Nummer aus der Unterschrift, nie abgeschnittener Text.
            _nr = re.match(r"\s*((?:Bild|Abbildung|Abb\.?|Figure|Fig\.?|Grafik|Diagramm)\s*\d{1,3}(?:[.\-]\d{1,3})*)",
                           unterschrift or "")
            name = (unterschrift.split(":", 1)[0].strip()
                    if unterschrift and ":" in unterschrift[:20]
                    else (_nr.group(1).strip() if _nr else "Abbildung"))
            kopf = "**%s** – %s, [Seite %d](%s)" % (
                name, assistent._titel_saubern(doku), seite, stelle)
            teile = [kopf]
            if unterschrift:
                teile.append("*%s*" % unterschrift.strip())
            # Nur bei einem GEZIELTEN Bild beschreiben; bei "irgendein
            # Diagramm" reichen Unterschrift und Bild. Zuerst die beim
            # Einlesen erzeugte Beschreibung des Bildmodells - nur wenn sie
            # sicher zu DIESER Abbildung auf DIESER Seite gehoert; sonst wie
            # bisher das Sprachmodell aus Unterschrift und Seitentext (~10 s).
            bildmodell = self._bildmodell_beschreibung(doku, nummer.group(1), seite) if nummer else None
            if bildmodell:
                teile.append(BILDMODELL_HINWEIS)
                teile.append(bildmodell)
            elif nummer and seitentext.strip():
                beschreibung = self._bild_beschreiben(unterschrift, seitentext)
                if beschreibung:
                    teile.append(BILD_BESCHREIBEN_HINWEIS)
                    teile.append(beschreibung)
                    modell_benutzt = True
            teile.append("[![Abbildung aus %s, Seite %d](%s)](%s)"
                         % (assistent._titel_saubern(doku), seite,
                            self._bild_url(_pdf_schluessel(doku) or doku, seite), stelle))
            bloecke.append("\n\n".join(teile))
        if nummer:
            text = "\n\n".join(bloecke)
        else:
            if len(bloecke) == 1:
                _bkopf = "Eine weitere Abbildung:" if ab else "Eine Abbildung:"
            else:
                _bkopf = ("%d weitere Abbildungen:" if ab else "%d Abbildungen:") % len(bloecke)
            text = _bkopf + "\n\n" + "\n\n---\n\n".join(bloecke)
        if len(GESPRAECHE.verlauf_kurz(gespraech, 10)) < 2:
            text += "\n\n*Klick auf Bild oder Seite öffnet das Original.*"
            if gewaehlt:
                text += "\n" + assistent.naechste_schritte(
                    "bild", gewaehlt,
                    abbildung=_andere_abbildungsnummer(gewaehlt, bloecke))
        text = vorspann + text
        if modell_benutzt:
            text += _modell_zeile(self._modell_name_hier(), time.time() - begonnen)
        self._festhalten("bild", frage, text)
        self._sende_strom([
            {"uuid": _neue_marke("bild"), "type": "textResponseChunk",
             "textResponse": text, "sources": [], "close": False, "error": False},
            {"uuid": _neue_marke("bild"), "type": "textResponseChunk",
             "textResponse": "", "sources": [], "close": True, "error": False},
        ])
        print("[Bild] %d Abbildung(en)" % len(gute),
              file=sys.stderr, flush=True)
        GESPRAECHE.merken(gespraech, frage, "bild", [])
        _dokus = {d for d, _ in gute}
        if gewaehlt or len(_dokus) == 1:
            GESPRAECHE.dokument_merken(gespraech, gewaehlt or _dokus.pop())
        return True

    # ------------------------------------------------ Stufe 2: Gespraech

    def _abbildungen_liste(self, dok):
        """[(nummer, seite, unterschrift)] - nur Seiten, auf denen wirklich
        ein Bild liegt. Einmal je Dokument berechnet, dann gemerkt."""
        cache = getattr(self.__class__, "_abb_cache", None)
        if cache is None:
            cache = self.__class__._abb_cache = {}
        schluessel = _pdf_schluessel(dok)
        if not schluessel:
            return []
        if schluessel in cache:
            return cache[schluessel]
        try:
            seiten = _seitentexte_pdf(schluessel) or []
        except pdfstelle.Zeitablauf:
            raise          # keine leere Liste dauerhaft in den Cache (Spec 1.3)
        except Exception:
            seiten = []
        aus = fadenfrage.abbildungen_aus_seiten(seiten)
        cache[schluessel] = aus
        return aus

    def _abbildungen_arten(self, dok):
        """{nummer: Art} aus der Bildklassifikation der Aufnahme (Docling-Text im Bestand)."""
        cache = getattr(self.__class__, "_abb_art_cache", None)
        if cache is None:
            cache = self.__class__._abb_art_cache = {}
        s = bestandsschluessel(dok)
        if not s:
            return {}
        if s in cache:
            return cache[s]
        try:
            d = BESTAND.hol(s)
            arten = fadenfrage.bildarten_aus_text((getattr(d, "text", "") or "") if d else "")
        except Exception:
            arten = {}
        cache[s] = arten
        return arten

    def _bild_url(self, schluessel, seite):
        """Freigestellte Abbildung, wenn ein Rasterbild da ist - sonst die
        gerenderte Seite (Vektorgrafiken, Diagramme aus Linien)."""
        dq = quote(str(schluessel), safe="")
        try:
            import abbildung
            if abbildung.hat_abbildung(PDFS.get(schluessel, ""), seite):
                return "/abbildung?dok=%s&seite=%d" % (dq, seite)
        except Exception:
            pass
        return "/seitenbild?dok=%s&seite=%d" % (dq, seite)

    def _bild_block(self, dok, nummer, seite, unterschrift):
        schluessel = _pdf_schluessel(dok) or dok
        dq = quote(str(schluessel), safe="")
        stelle = "/stelle?dok=%s&seite=%d" % (dq, seite)
        art = (self._abbildungen_arten(dok) or {}).get(nummer, "")
        return ("**Bild %s** — %s, [Seite %d](%s)%s\n\n*%s*\n\n"
                "[![Abbildung aus %s, Seite %d](%s)](%s)"
                % (nummer, assistent._titel_saubern(dok), seite, stelle, (" · %s" % art) if art else "",
                   ("Bild %s: %s" % (nummer, unterschrift)) if unterschrift else "Bild %s" % nummer,
                   assistent._titel_saubern(dok), seite, self._bild_url(schluessel, seite), stelle))

    def _seiten_block(self, dok, seite):
        schluessel = _pdf_schluessel(dok) or dok
        dq = quote(str(schluessel), safe="")
        stelle = "/stelle?dok=%s&seite=%d" % (dq, seite)
        return ("**%s, [Seite %d](%s)**\n\n[![Seite %d aus %s](/seitenbild?dok=%s&seite=%d)](%s)"
                % (assistent._titel_saubern(dok), seite, stelle, seite, assistent._titel_saubern(dok), dq, seite, stelle))

    def _werkzeug(self, name, args, zustand):
        """Ein Werkzeugaufruf des Modells. Liefert Text fuers Modell."""
        fr = zustand.get("frist")
        if fr is None:
            return self._werkzeug_innen(name, args, zustand)
        try:
            with pdfstelle.lesegrenze(fr.fuer_werkzeug):
                return self._werkzeug_innen(name, args, zustand)
        except pdfstelle.Zeitablauf:
            zustand["zeitgrenze"] = True
            kennung = args.get("dokument") if isinstance(args, dict) else None
            roh = _dok_aufloesen(kennung, zustand["namen"]) if kennung else None
            if roh:
                zustand.setdefault("kalt", set()).add(roh)
                if roh in zustand["dokumente"]:
                    zustand["dokumente"].remove(roh)
            return "Nicht gelesen – Zeitgrenze erreicht%s." % (
                (" (%s)" % assistent._titel_saubern(roh)) if roh else "")

    def _werkzeug_innen(self, name, args, zustand):
        namen = zustand["namen"]

        def dok_von(kennung):
            n = _dok_aufloesen(kennung, namen)
            if n and n not in zustand["dokumente"]:
                zustand["dokumente"].append(n)
            return n

        if name == "dokument_finden":
            g, kand = assistent.dokument_gemeint(str(args.get("suche") or ""), namen)
            if not g and len(kand) > 1:
                _nr = set(re.findall(r"(?<!\d)\d{5,6}(?!\d)", "%s %s" % (args.get("suche") or "", zustand.get("frage") or "")))
                _eng = [k for k in kand if any(re.search(r"(?<!\d)%s(?!\d)" % n, k) for n in _nr)]
                if len(_eng) == 1:
                    g = _eng[0]
            if g:
                zustand["dokumente"].append(g) if g not in zustand["dokumente"] else None
                return "Gefunden: %s" % _dokumentzeile_fuers_modell(g)
            if kand:
                return "Mehrere passen: " + "; ".join(_dokumentzeile_fuers_modell(k) for k in kand[:5])
            return "Nichts gefunden. Unterlagen: " + "; ".join(assistent._titel_saubern(n) + _kunden_vermerk(n)
                                                               for n in sorted(namen)[:20])   # Vorfinal d
        if name == "bestand":
            teile = zustand.setdefault("_bestand_teile", {}) if getattr(self, "_messung", None) is not None else None
            self._bestand_teile = teile
            try:
                thema = str(args.get("thema") or "").strip()
                frage = ("Welche Dokumente haben wir zum Thema %s?" % thema) if thema else "Welche Dokumente haben wir?"
                _zus = self._bestand_zusatz(namen)
                _t0 = time.monotonic()
                t = assistent.bestandsauskunft(frage, namen, bereich=True, zusatz=_zus)
                _teil_dazu(teile, "auskunft", _t0)
                if not t:
                    t = assistent._liste(sorted(assistent._titel_saubern(n) for n in namen), _zus)
                _t0 = time.monotonic()
                _st = dokument_stati(namen)
                _teil_dazu(teile, "stati", _t0)
                _stati = [(assistent._titel_saubern(n), _st.get(n, "")) for n in sorted(namen)]
                _stati = [(k, st) for k, st in _stati if st]
                if _stati:
                    t += "\n\nStatus:\n" + "\n".join("- %s: %s" % kv for kv in _stati[:40])
                zustand["bestand_text"] = t
                return t
            finally:
                self._bestand_teile = None
                if teile is not None:
                    self._mess(bestand_teile=dict(teile))
        if name == "pruefungsfrage":
            return self._pruefungsfrage_werkzeug(args, zustand)
        if name in ("bestand_durchsuchen", "stoerfall_suchen"):
            if name == "stoerfall_suchen":
                kontext = {"anlage": str(args.get("anlage") or ""), "fehlercode": str(args.get("fehlercode") or ""),
                           "symptom": str(args.get("symptom") or "")}
                begriffe = " ".join(stoerfall.suchbegriffe(kontext))
            else:
                begriffe = str(args.get("begriffe") or "")
            holen = self._vektor_holer(namen, zustand)
            try:
                bindung = self._suchbezug(namen, zustand)[0]
            except Exception:
                traceback.print_exc(file=sys.stderr)
                bindung = None
            weitere = name == "bestand_durchsuchen" and _ja(args.get("weitere"))
            ohne = {d for d, _s in zustand.get("fundstellen") or []} if weitere else None
            zaehlung = {}
            if holen is None:
                treffer, ungelesen = self._bestand_durchsuchen(begriffe, namen, frage=zustand.get("frage"),
                                                               bindung=bindung, ohne=ohne, zaehlung=zaehlung)
            else:
                treffer, ungelesen = self._bestand_durchsuchen(begriffe, namen, frage=zustand.get("frage"),
                                                               vektor=holen, bindung=bindung, ohne=ohne,
                                                               zaehlung=zaehlung)
                vorrat = holen.vorrat or vektorsuche.Vorrat()
                zustand["_vektor_genutzt"] = zustand.get("_vektor_genutzt", 0) + vorrat.genutzt
                # Fuers Werkzeugprotokoll: welche gelieferten Paare aus der Vektorsuche kamen.
                zustand.setdefault("_vektor_geliefert", []).extend(vorrat.paare)
                self._mess(vektor_genutzt=zustand["_vektor_genutzt"])
            if ungelesen is None:
                return ("Die Volltextsuche ist gerade nicht möglich (Wortverzeichnis fehlt) – zu '%s' konnte "
                        "ich die Unterlagen nicht durchsuchen. Sag das ehrlich; %s"
                        % (begriffe, assistent.kontakt_zeile() or "Ansprechpartner: nicht hinterlegt"))
            # Ein Abbruch wegen der Frist ist keine Fehlanzeige (Spec 1.3):
            #   die Kandidaten kamen aus dem Wortverzeichnis, sie TRAGEN die
            #   Begriffe - nur gelesen wurden sie nicht mehr.
            abbruch = ("Suche wegen Zeitgrenze abgebrochen - %d Dokumente nicht durchsucht. "
                       % ungelesen) if ungelesen else ""
            if ungelesen:
                zustand["zeitgrenze"] = True
                zustand["_abgebrochen"] = ungelesen
            if not treffer and abbruch:
                return abbruch + "Bis dahin keine Stelle zu '%s' gefunden." % begriffe + (
                    ("\n\n" + assistent.kontakt_zeile())
                    if name == "stoerfall_suchen" and assistent.kontakt_zeile() else "")
            _fach = zustand.get("allgemeinwissen") == gespraechsmodus.FACHFRAGE
            _norm = (" " + gespraechsmodus.FACHFRAGE_NORM) if _fach and assistent.nennt_norm(zustand.get("frage")) else ""
            if not treffer and weitere:
                # Keine Fehlanzeige zum Thema: die passenden Dokumente stehen schon oben.
                # PE-Wortlaut: eine Feststellung (kein Auftrag), "gefundenen" statt "passenden": die Rangfolge
                #   reicht nur so weit wie Wortverzeichnis und Lesegrenze - mehr behauptet der Satz nicht.
                return abbruch + ("Keine weiteren Treffer zu '%s': die Suche hat alle gefundenen Dokumente in "
                                  "dieser Antwort schon geliefert." % begriffe)
            if not treffer:
                if _fach:
                    return ("Zu '%s' keine belegte Stelle in den %d Dokumenten des Bereichs. Sag das in einem Satz, ohne "
                            "Absage, und antworte danach in einem eigenen Absatz, der woertlich mit 'Aus Allgemeinwissen "
                            "(nicht aus den Dokumenten):' beginnt: nur sicheres Lehrbuchwissen, ohne Belegklammer.%s"
                            % (begriffe, len(namen), _norm))
                if zustand.get("allgemeinwissen"):
                    return ("Zu '%s' keine belegte Stelle in den %d Dokumenten des Bereichs. Sag das in einem Satz - und "
                            "antworte dann aus Allgemeinwissen in einem eigenen Absatz, der mit 'Aus Allgemeinwissen "
                            "(nicht aus den Dokumenten):' beginnt (dieser Bereich steht auf Modus Chat)."
                            % (begriffe, len(namen)))
                return ("Zu '%s' keine belegte Stelle in den %d Dokumenten des Bereichs. Sag das ehrlich; "
                        "%s" % (begriffe, len(namen), assistent.kontakt_zeile() or "Ansprechpartner: nicht hinterlegt"))
            aus = []
            _kat = set(self._kataloge_im_bereich({d for d, _s, _t in treffer}))
            # Katalogseiten (Antwortoptionen!) ans Ende und gekennzeichnet
            treffer = sorted(treffer, key=lambda t: t[0] in _kat)
            zustand.setdefault("_geliefert", []).extend((dok, seite) for dok, seite, _t in treffer)
            for dok, seite, text in treffer:
                st = dokument_status(dok)
                warn = dokument_warnung(dok)
                if dok in _kat:
                    warn = (warn + "; " if warn else "") + "PRUEFUNGSKATALOG - Antwortoptionen, keine belegten Aussagen"
                _stueck = text or ""
                if len(_stueck) > BESTAND_AUSZUG_ZEICHEN:
                    _stueck = (_stueck[:tabellenzeilen.weicher_schnitt(_stueck, BESTAND_AUSZUG_ZEICHEN)].rstrip()
                               + "\n" + gespraechsmodus.anlagen_notiz(gespraechsmodus.AUSZUG_VERMERK % {
                                   "seite": seite, "zeichen": BESTAND_AUSZUG_ZEICHEN}))
                aus.append("=== %s, Seite %d%s%s ===\n%s%s" % (
                    assistent._titel_saubern(dok), seite,
                    (" [%s]" % (warn or st)) if (warn or st) else "", _hersteller_vermerk(dok), _kunden_zeile(dok),
                    _stueck))
                if dok not in zustand["dokumente"]:
                    zustand["dokumente"].append(dok)
                if (dok, seite) not in zustand.setdefault("fundstellen", []):
                    zustand["fundstellen"].append((dok, seite))
            if _fach:
                hinweis = "\n\n(%s%s)" % (gespraechsmodus.FACHFRAGE_HINWEIS, _norm)
            else:
                hinweis = ("\n\n(%s)" % gespraechsmodus.ALLGEMEIN_HINWEIS) if zustand.get("allgemeinwissen") else ""
            if name == "stoerfall_suchen" and assistent.kontakt_zeile():
                # Regel 13 verlangt den Ansprechpartner - der Systemtext nennt ihn nicht mehr.
                hinweis += "\n\n" + assistent.kontakt_zeile()
            _f = zustand.get("frage") or ""
            if name == "bestand_durchsuchen" and zaehlung.get("rest") and (
                    assistent.fragt_ueber_kunden(_f) or assistent.fragt_ueber_auftraege(_f)
                    or assistent.fragt_quer(_f, namen)):
                hinweis = "\n\n" + gespraechsmodus.TREFFER_MEHR % zaehlung + hinweis
            return abbruch + "\n\n".join(aus) + hinweis
        if name == "exportieren":
            if args.get("format") == "bibtex":
                return assistent.bibtex_eintraege(sorted(namen)) or "kein Katalog"
            csv = assistent.tabelle_zu_csv(GESPRAECHE.letzte_antwort(zustand["gespraech"]))
            return csv or "Keine Tabelle in der letzten Antwort."
        dok = dok_von(args.get("dokument"))
        if not dok:
            return ("Dokument '%s' unbekannt. Nutze dokument_finden oder eine Kennung aus der Liste."
                    % args.get("dokument"))
        schluessel = _pdf_schluessel(dok)
        if schluessel and not dokument_erlaubt(schluessel, self.headers):
            _beleg_tor("Werkzeug", "kein Recht", dok)
            return "Dieses Dokument liegt nicht vor."
        if not schluessel and name in ("abbildungen_auflisten", "abbildung_zeigen", "seite_zeigen"):
            return ("%s liegt nicht als PDF vor (Excel/Word/Text) - es gibt keine Seitenbilder oder "
                    "Abbildungen dazu. Lies stattdessen mit seiten_lesen." % assistent._titel_saubern(dok))
        if name == "seiten_lesen":
            _sch, seiten = _seitentexte_von(dok)
            such = str(args.get("frage") or "")
            import bestand as _bst
            _spr = str((_bst.angaben(dok) or {}).get("sprache") or "").lower()
            englisch = fachglossar.englisch(_spr, "\n".join(t or "" for t in (seiten or [])[:3]))
            nummern, terme = fadenfrage.seiten_waehlen(
                assistent.kundenvorsatz_loesen(such, namen), seiten,
                ergebnis=assistent.fragt_nach_ergebnis("%s %s" % (zustand.get("frage") or "", such)),
                englisch=englisch)
            if nummern and fadenfrage.nur_kuerzel_getroffen(terme, [seiten[n - 1] for n in nummern]) \
                    and max(assistent.norm_staerke(such, dok), assistent.norm_staerke(zustand.get("frage") or "", dok)):
                nummern = []
            if not terme:
                nummern = fadenfrage.tabellenseiten(such, seiten)
            anfang = ""
            staerke = max(assistent.norm_staerke(such, dok), assistent.norm_staerke(zustand.get("frage") or "", dok)) \
                if not nummern and seiten else 0
            if staerke:
                nummern = list(range(1, min(len(seiten), 3) + 1))
                anfang = ("\n\n(Keine Seite enthaelt die Suchbegriffe. %s, oben stehen aber nur die Seiten 1-3: "
                          "Deckblatt und Inhaltsverzeichnis, keine Antwort und kein Beleg fuer Fachaussagen. "
                          "Naechster Schritt: seiten_lesen mit diesem Dokument und Fachbegriffen%s aus dem "
                          "Inhaltsverzeichnis.)"
                          % ("Dieses Dokument ist die gefragte Norm" if staerke >= 2
                             else "Laut Katalog ist dieses Dokument als Norm gefuehrt",
                             " auf Englisch" if _spr.startswith(("english", "englisch", "en")) else ""))
            kurz = False
            if not nummern and not staerke and not zustand.get("_vorab") and not zustand.get("_nachlese"):
                nummern = kurzdok_seiten(seiten)
                kurz = bool(nummern)
            if not nummern and not staerke and args.get("anfang") and seiten:
                nummern = list(range(1, min(len(seiten), 3) + 1))
                anfang = WAECHTER_ANFANG
            try:
                _seite = int(args.get("seite") or 0)
            except (TypeError, ValueError, OverflowError):
                _seite = 0
            _ab = None
            if 0 < _seite <= len(seiten or []):
                nummern, anfang, kurz = [_seite], "", False
                _ab = args.get("ab")
            if not nummern:
                return ("Zu '%s' keine passende Seite in %s gefunden (gesucht: %s). Andere Begriffe "
                        "probieren oder zusammenfassen nutzen."
                        % (such, assistent._titel_saubern(dok), fadenfrage.anzeige(terme) or "-"))
            ganz = kurz or (englisch and not anfang and bool(kurzdok_seiten(seiten)))
            _lese_rest = ANTWORT_LESE_ZEICHEN + (NACHLESE_RESERVE if zustand.get("_nachlese") else 0) \
                - int(zustand.get("_lese_summe") or 0)
            _vorab_rest = (ANTWORT_LESE_ZEICHEN + NACHLESE_RESERVE - int(zustand.get("_lese_summe") or 0)) \
                if zustand.get("_vorab") else 0
            if not ganz and _lese_rest < LESE_MIN_STUECK and _vorab_rest < LESE_MIN_STUECK:
                return gespraechsmodus.anlagen_notiz(gespraechsmodus.LESE_ERSCHOEPFT_VERMERK)
            _bildfrage = bool(not anfang and self._bildfrage_zu(dok, zustand.get("frage")))
            _hv = _hersteller_vermerk(dok)
            _kz = _kunden_zeile(dok)
            _titel = assistent._titel_saubern(dok)
            _dok_arg = str(args.get("dokument") or "").replace("]", ")")   # "]" beendete den Vermerk
            stuecke = []
            for n in nummern:
                if not 0 < n <= len(seiten):
                    continue
                text = tabellenzeilen.kompakt(seiten[n - 1] or "")
                start = _ab_zeilenanfang(text, _ab) if _ab is not None else 0
                kopf = "=== %s, Seite %d%s ===\n%s" % (_titel, n, _hv, _kz)
                if start:
                    kopf += gespraechsmodus.anlagen_notiz(gespraechsmodus.FORTSETZUNG_ANFANG
                                                          % {"seite": n, "ab": start, "dokument": _dok_arg}) + "\n"
                stuecke.append((n, kopf, text[start:], start))
            try:
                _platz = min(int(args.get("_platz")), gespraechsmodus.WERKZEUG_ZEICHEN) \
                    if args.get("_platz") is not None else gespraechsmodus.WERKZEUG_ZEICHEN
            except (TypeError, ValueError, OverflowError):
                _platz = gespraechsmodus.WERKZEUG_ZEICHEN
            budget = None if ganz else min(LESE_BUDGET, _lese_rest, max(
                _platz - 1000 - len(anfang) - (LESE_BILD_RESERVE if _bildfrage else 0),
                min(SEITE_ZEICHEN, _platz // 2)))
            if budget is not None and _vorab_rest > 0 and stuecke:
                budget = max(budget, min(len(stuecke[0][1]) + len(stuecke[0][2]), _vorab_rest, LESE_BUDGET))
            geliefert, ausgelassen = seiten_im_budget(stuecke, budget)
            zustand["_lese_summe"] = int(zustand.get("_lese_summe") or 0) + sum(len(k) + len(t)
                                                                                 for _n, k, t, _w in geliefert)
            nummern = [g[0] for g in geliefert]     # nur, was das Modell wirklich sieht, wird Fundstelle
            if anfang and (dok, 1) not in zustand.setdefault("listenseiten", []):
                # Nur fuer die Fundstellenliste (Deckblatt als Eintrag), nie als Beleg.
                zustand["listenseiten"].append((dok, 1))
            if not anfang:
                zustand["seiten"].setdefault(dok, []).extend(n for n in nummern if n not in zustand["seiten"].get(dok, []))
                for n in nummern:
                    if (dok, n) not in zustand.setdefault("fundstellen", []):
                        zustand["fundstellen"].append((dok, n))
            zustand.setdefault("_geliefert", []).extend((dok, n) for n in nummern)
            bilder = self._bildmodell_block(dok, nummern, zustand) if _bildfrage else ""
            teile = []
            for n, kopf, text, weiter in geliefert:
                if weiter is not None:
                    text = text.rstrip("\n") + "\n" + gespraechsmodus.anlagen_notiz(
                        gespraechsmodus.FORTSETZUNG_VERMERK % {"seite": n, "ab": weiter, "dokument": _dok_arg})
                teile.append(kopf + text)
            if ausgelassen:
                teile.append(gespraechsmodus.anlagen_notiz(gespraechsmodus.NICHT_GEZEIGT_VERMERK % {
                    "seiten": ", ".join(str(n) for n in ausgelassen), "dokument": _dok_arg}))
            return "\n\n".join(teile) + anfang + (KURZDOK_HINWEIS if kurz else "") + bilder
        if name == "abbildungen_auflisten":
            liste = self._abbildungen_liste(dok)
            zustand["abbildungen"][dok] = liste
            ab = int(args.get("ab") or 0)
            teil = liste[ab:ab + 80]
            je = self._bildmodell_seiten(dok)
            ohne = self._bilder_ohne_unterschrift(dok, liste, je)
            if ohne:
                n_ohne = sum(n for _s, n in ohne)
                ohne_text = ("\n\n%d Bild%s ohne Bildunterschrift auf %d Seite%s (keine Bildnummer, beim Einlesen "
                             "vom Bildmodell beschrieben; zeigen mit seite_zeigen): %s"
                             % (n_ohne, "" if n_ohne == 1 else "er", len(ohne), "" if len(ohne) == 1 else "n",
                                _seitenfolge(ohne)))
            else:
                ohne_text = ""
            _gefragt = fadenfrage.gefragte_seiten(zustand.get("frage"))
            _seiten = [s_ for s_ in je if s_ in _gefragt and (dok, s_) not in (zustand.get("bildmodell") or [])] \
                if _gefragt else list(je)
            bilder = self._bildmodell_block(dok, _seiten, zustand, je) \
                if fadenfrage.ist_bildfrage(zustand.get("frage"), praesentation=bool(ohne)) else ""
            if not liste and ohne:
                return ("Keine Abbildung mit nummerierter Unterschrift in %s." % assistent._titel_saubern(dok)
                        + ohne_text + bilder)
            if not liste:
                return "Keine Abbildung mit nummerierter Unterschrift in %s." % assistent._titel_saubern(dok)
            aus = "%d Abbildungen in %s. Die Zahl %d ist die einzige gueltige Anzahl. Tabelle (Markdown, unveraendert uebernehmen):\n\n" % (
                len(liste), assistent._titel_saubern(dok), len(liste))
            arten = self._abbildungen_arten(dok)
            aus += "| Bild | Seite | Art | Unterschrift |\n|---|---|---|---|\n"
            aus += "\n".join("| %s | %d | %s | %s |" % (n, s, arten.get(n, ""), u[:110].replace("|", "/")) for n, s, u in teil)
            if len(liste) > ab + 80:
                aus += "\n\n(weitere %d mit ab=%d)" % (len(liste) - ab - 80, ab + 80)
            return aus + ohne_text + bilder
        if name == "seite_zeigen":
            try:
                seite = int(args.get("seite") or 0)
            except Exception:
                seite = 0
            # Seitenzahl ueber pdfinfo, nicht ueber den Volltext - ein kaltes
            # PDF kostete sonst pdftotext (Spec 1.3).
            try:
                anzahl = _seitenzahl_schnell(pdfstelle.pdf_pfad(schluessel))
            except Exception:
                anzahl = 0
            if seite < 1 or (anzahl and seite > anzahl):
                return "Seite %s gibt es in %s nicht (1-%d)." % (args.get("seite"), assistent._titel_saubern(dok), anzahl)
            zustand["seiten_gezeigt"].append((dok, seite))
            bilder = self._bildmodell_block(dok, [seite], zustand)
            if bilder:
                zustand["bildmodell_seite_zeigen"] = True
            return "[[SEITE:%s:%d]] — Seite %d von %s. Setze den Platzhalter in deine Antwort." % (
                assistent._titel_saubern(dok), seite, seite, assistent._titel_saubern(dok)) + bilder
        if name == "abbildung_zeigen":
            liste = self._abbildungen_liste(dok)
            zustand["abbildungen"][dok] = liste
            nummer = str(args.get("nummer") or "").replace("-", ".").strip()
            for n, s, u in liste:
                if n == nummer:
                    zustand["gezeigt"].append((dok, n, s, u))
                    return "[[BILD:%s:%d:%s]] — Bild %s, S. %d: %s. Setze den Platzhalter in deine Antwort." % (
                        assistent._titel_saubern(dok), s, n, n, s, u)
            ohne = self._bilder_ohne_unterschrift(dok, liste)
            if ohne:
                n_ohne = sum(n for _s, n in ohne)
                vorhanden = (" Nummerierte Abbildungen: %s." % ", ".join(n for n, _, _ in liste[:30])) if liste else ""
                return ("Bild %s gibt es in %s nicht.%s Dazu %d Bild%s ohne Unterschrift und Nummer auf %s. "
                        "Ihr Inhalt und ob eines gemeint ist, steht hier nicht: Beschreibungen liefert "
                        "abbildungen_auflisten, die Seite seite_zeigen."
                        % (nummer, assistent._titel_saubern(dok), vorhanden, n_ohne, "" if n_ohne == 1 else "er",
                           _seitenfolge(ohne)))
            return "Bild %s gibt es in %s nicht. Nummerierte Abbildungen: %s." % (
                nummer, assistent._titel_saubern(dok), ", ".join(n for n, _, _ in liste[:30]) or "keine")
        if name == "zusammenfassen":
            _zf = [x for x in zustand.get("zusammengefasst") or [] if x != dok]
            if zustand.get("zf_hoechstens") and len(_zf) >= zustand["zf_hoechstens"]:
                return ZF_DECKEL % assistent._titel_saubern(_zf[0])
            d = BESTAND.hol(bestandsschluessel(dok)) if bestandsschluessel(dok) else None
            if not d or not _zusammenfassungstext(d).strip():
                return "Kein Volltext zu %s." % dok
            auftrag = str(args.get("auftrag") or "").strip() or None
            try:
                text, _g, _z = self._zusammenfassung_ganz(
                    d, dok, lambda m: self._stand(zustand["stand"], m), auftrag=auftrag,
                    fr=zustand.get("frist"))
            except mehrstufig.ZeitAus:
                zustand["zeitgrenze"] = True
                if not _im_zug_gelesen(zustand, dok):
                    if dok in zustand["dokumente"]:
                        zustand["dokumente"].remove(dok)
                    if not _seiten_bereit(dok):
                        zustand.setdefault("kalt", set()).add(dok)
                return "Nicht gelesen – Zeitgrenze erreicht (%s)." % assistent._titel_saubern(dok)
            except Exception as e:
                return "Zusammenfassung nicht moeglich: %s" % str(e)[:100]
            zustand["zusammengefasst"].append(dok)
            zustand.setdefault("gelesen", {})[dok] = (_g, _z)
            if text and not auftrag and mehrstufig.gemerkt(dok, _zusammenfassungstext(d)):
                zustand.setdefault("zf_gespeichert", set()).add(dok)
            if text and _hersteller_vermerk(dok):
                text = "[%s]\n%s" % (gespraechsmodus.HERSTELLER_VERMERK, text)
            return text or "Zusammenfassung nicht moeglich."
        if name == "zaehlen":
            w = self._fakten_zaehlen(dok, str(args.get("was") or "seiten"))
            return "%s: %s" % (args.get("was"), w if w not in (None, "") else "unbekannt")
        if name == "abkuerzung":
            _sch, seiten = _seitentexte_von(dok)
            t = assistent.abkuerzung_aufloesen(str(args.get("kurz") or ""), seiten)
            if not t:
                return "Abkuerzung %s wird in %s nicht ausgeschrieben eingefuehrt." % (args.get("kurz"), dok)
            return "; ".join("%s = %s (S. %d)" % (args.get("kurz"), lang, s) for s, lang, _ in t[:3])
        return "Unbekanntes Werkzeug " + name

    def _vektor_holer(self, namen, zustand):
        if not zustand or not zustand.get("vektor"):
            return None

        def holen(anzahl, belegt):
            try:
                holen.vorrat = self._vektor_vorrat(namen, zustand, anzahl, belegt)
            except Exception:
                traceback.print_exc(file=sys.stderr)
                self._mess(vektor_fehler="sonst")
                holen.vorrat = vektorsuche.Vorrat()
            return holen.vorrat
        holen.vorrat = None
        return holen

    @staticmethod
    def _suchbezug(namen, zustand):
        if zustand.get("_vektor_bezug") is None:
            frage = zustand.get("vektor_frage") or zustand.get("frage") or ""
            faden = zustand.get("vektor_faden")
            if faden and faden == zustand.get("faden_verworfen"):
                faden = None
            passt, such = vektorsuche.bezug(frage, namen, faden=faden, vorige=zustand.get("vektor_vorige"))
            zustand["_vektor_bezug"] = (vektorsuche.zulassen(passt, frage, namen), vektorsuche.normfilter(frage, namen),
                                        such)
        return zustand["_vektor_bezug"]

    def _vektor_vorrat(self, namen, zustand, anzahl, belegt=()):
        """Hoechstens `anzahl` Seiten aus der Vektorsuche, ohne `belegt` und schon gelieferte Seiten - None,
        wenn der Mischweg aus ist. Je Zug einmal gesucht (Bindung, Suchfrage und Rohtreffer bleiben im
        Zustand) und jedes Dokument einmal gelesen. Fehler der Suche: leerer Vorrat, die Messzeile vermerkt
        es. Zaehlt nicht zum Werkzeug-Deckel, steht aber unter der Frist."""
        if not zustand or not zustand.get("vektor"):
            return None
        passt, norm, such = self._suchbezug(namen, zustand)
        if zustand.get("_vektor_roh") is None:
            fr = zustand.get("frist")
            t0 = time.monotonic()
            zustand["_vektor_roh"] = vektorsuche.suchen(
                _api if API_SCHLUESSEL else None, zustand.get("slug"), such,
                fr.fuer_werkzeug() if fr is not None else vektorsuche.ZEIT)
            treffer, fehler = zustand["_vektor_roh"]
            self._mess(vektor_ms=int((time.monotonic() - t0) * 1000), vektor_treffer=len(treffer),
                       vektor_fehler=fehler)
        treffer, _f = zustand["_vektor_roh"]
        if not treffer:
            return vektorsuche.Vorrat()
        gelesen = zustand.setdefault("_vektor_seiten", {})

        def seiten_von(name):
            if name not in gelesen:
                try:
                    sch, seiten = _seitentexte_von(name)
                except pdfstelle.Zeitablauf:
                    return None
                # Marken (gedruckte Seiten der Aufnahme) gelten nur, wenn die Seiten nicht aus pdftotext kommen.
                gelesen[name] = None if (sch and not dokument_erlaubt(sch, self.headers)) else (seiten, not sch)
            return gelesen[name]
        return vektorsuche.Vorrat(vektorsuche.kandidaten(
            treffer, namen, seiten_von,
            passt=lambda n: (passt is None or passt(n)) and (norm is None or norm(n)),
            schon=set(zustand.get("fundstellen") or []) | set(belegt or ()), anzahl=anzahl))

    def _bestand_durchsuchen(self, begriffe, namen, hoechstens=6, frage=None, vektor=None,
                             bindung=_BINDUNG_AUS_FRAGE, ohne=None, zaehlung=None):
        fragetext = "%s %s" % (frage or "", begriffe)
        if bindung is _BINDUNG_AUS_FRAGE:
            bindung = vektorsuche.zulassen(vektorsuche.bezug(frage, namen)[0], frage, namen) if frage else None
        such_namen = namen if bindung is None else [n for n in namen if bindung(n)]

        schl = _platz_schluessel

        def ende(aus, ungelesen):
            vorrat = None
            if vektor is not None:
                vorrat = vektor(vektorsuche.PLAETZE if aus else hoechstens, {(d, n) for d, n, _t in aus})
            aus, vplaetze = vektorsuche.einreihen(aus, vorrat, schluessel=lambda e: schl(e[0], e[1]))
            aus = _ohne_fassungen(aus)
            if vplaetze and ungelesen is None:
                ungelesen = 0            # Rueckfall: die Vektorsuche hat gesucht
            alle = list(dict.fromkeys(d for d, _n, _t in aus))
            if ohne:
                aus = [e for e in aus if e[0] not in ohne]
            ueber = assistent.fragt_ueber_kunden(fragetext)
            if (ueber or assistent.fragt_ueber_auftraege(fragetext)) \
                    and not assistent.nennt_kunde_oder_auftrag(fragetext, namen):
                aus = assistent.gestreut(aus, dok=lambda x: x[0], nach_kunde=ueber)[:hoechstens]
                aus = assistent.nach_kunde_gruppiert(aus, dok=lambda x: x[0])
            aus = aus[:hoechstens]
            if zaehlung is not None:
                gezeigt = len({d for d in alle if d in (ohne or ())} | {d for d, _n, _t in aus})
                zaehlung.update(gesamt=len(alle), gezeigt=gezeigt, rest=max(0, len(alle) - gezeigt))
            if vorrat is not None:
                vorrat.paare = [(d, n) for d, n, _t in aus if schl(d, n) in vplaetze]
                vorrat.genutzt = len(vorrat.paare)
            return aus, ungelesen
        begriffe = assistent.kundenvorsatz_loesen(begriffe, namen)
        terme = fadenfrage.suchwoerter(begriffe) or [fadenfrage._falte(w) for w in begriffe.split() if len(w) >= 3]
        if not terme:
            return ende([], 0)
        try:
            import wortsuche as _ws
        except Exception:
            _ws = None
        woerter = [x for x in re.findall(r"[A-Za-zÄÖÜäöüß0-9][\w\-]{2,}", begriffe) if not _such_fuellwort(x)]
        teile = [t for x in woerter if "-" in x for t in x.split("-")
                 if len(t) >= 3 and not _such_fuellwort(t) and t not in woerter]
        erlaubt_n = {_flach_stamm(re.sub(r"\.(md|pdf|docx?|xlsx?)$", "", x, flags=re.I).lower()) for x in such_namen}

        def erlaubt(t):
            return _flach_stamm(re.sub(r"\.(md|pdf|docx?|xlsx?)$", "", t or "", flags=re.I).lower()) in erlaubt_n
        kandidaten, auskunft, gefragt_lang = [], False, False
        runde2 = (woerter[4:] + teile)[:4]
        for runde in (woerter[:4], runde2):
            for w in (runde if _ws else []):
                try:
                    gef, _n = _ws.ueber_verzeichnis(BESTAND, w, hoechstens_arbeiten=12, je_arbeit=1, erlaubt=erlaubt)
                except Exception:
                    gef, _n = [], None
                if len(w) >= 6:          # kuerzere Woerter fuehrt das Verzeichnis nicht
                    gefragt_lang = True
                    auskunft = auskunft or _n is not None
                for g in gef or []:
                    t = g.get("titel")
                    if t and t not in kandidaten:
                        kandidaten.append(t)
            if kandidaten:
                break
        if _ws and kandidaten:
            kandidaten = list(dict.fromkeys(kandidaten + _namen_mit_fachwort(woerter + teile, such_namen, kandidaten)))
        gefragt_k = assistent._kunststoffe(begriffe)
        # Auch wenn das Modell spaeter nur Fachbegriffe sucht ("GPC <Kunde>"), zaehlt die Frage des Menschen
        # (fragetext, oben).
        ergebnisfrage = assistent.fragt_nach_ergebnis(fragetext)
        _kst = {}

        def kst(n):
            if n not in _kst:
                _kst[n] = assistent.kunststoffe_dokument(n)
            return _kst[n]
        kp = None
        katalogplaetze = set()
        namensteile = assistent.bindende_namensteile(
            begriffe, namen, quer=assistent.fragt_quer(frage or begriffe, namen)) if gefragt_k else []
        if gefragt_k and not namensteile and bindung is not None and frage:
            namensteile = assistent.bindende_namensteile(
                assistent._NORM_OHNE_TEIL.sub(" ", assistent._NORMTEIL.sub(" ", frage)), namen, quer=False)

        def anderer_werkstoff(n):
            return bool(kst(n)) and not gefragt_k & kst(n)
        gebunden = bool(namensteile)
        if gebunden:
            terme = [t for t in terme if assistent.ohne_werkstoff(t, gefragt_k)] or terme
        if gefragt_k:
            w_kp = woerter + teile
            if gebunden:
                w_kp = [x for x in (assistent.ohne_werkstoff(w, gefragt_k) for w in w_kp) if x]
            try:
                kp = assistent.katalog_punkte(w_kp, such_namen)
            except Exception:
                kp = {}
            if gebunden:
                passend = sorted((n for n in such_namen if assistent.traegt_namensteil(n, namensteile)
                                  and not anderer_werkstoff(n)),
                                 key=lambda n: (-kp.get(n, 0), assistent.art_rang(n)))
            else:
                passend = sorted((n for n in kp if gefragt_k & kst(n)), key=lambda n: -kp[n])
            if ergebnisfrage:
                passend = assistent.ergebnis_vor_verwaltung(passend, fragetext)
            passend = passend[:8]
            katalogplaetze = {n for n in passend if gefragt_k & kst(n)}
            kandidaten = list(dict.fromkeys(passend + [k for k in kandidaten if not anderer_werkstoff(k)]))
        if not kandidaten:
            kandidaten = self._katalog_kandidaten(woerter + teile, such_namen, punkte=kp)
        # Rueckfall bei Bindung: die Dokumente des Kunden (und der gefragten Norm) ganz lesen, nicht die ohne Kunden.
        kern = getattr(bindung, "kern", None)
        ganz = such_namen if kern is None else [n for n in such_namen if kern(n)]
        if not kandidaten and len(ganz) <= 40:
            kandidaten = list(ganz)
        if not kandidaten and (_ws is None or (gefragt_lang and not auskunft)):
            return ende([], None)        # Wortverzeichnis fehlt: Suche nicht moeglich
        punkte, stufe = [], {}
        ungelesen = 0
        liste = assistent.ergebnis_in_leseplaetze(kandidaten, fragetext) if ergebnisfrage else kandidaten[:40]
        for i, dok in enumerate(liste):
            try:
                sch, seiten = _seitentexte_von(dok)
            except pdfstelle.Zeitablauf:
                ungelesen = len(liste) - i
                break
            if (sch and not dokument_erlaubt(sch, self.headers)) or not seiten:
                continue
            nummern, _t = fadenfrage.seiten_waehlen(begriffe, seiten, hoechstens=2, ergebnis=ergebnisfrage)
            if not nummern and ergebnisfrage and dok in katalogplaetze:
                # Der Katalog fuehrt den Kunststoff, die Seiten schreiben ihn anders aus: die
                # Zusammenfassung kommt ohne Suchwort mit, hinter allen Treffern.
                nummern = fadenfrage.ergebnisseiten(seiten, 1)
            for j, n in enumerate(nummern):
                g = fadenfrage.gefaltet(seiten[n - 1])
                gewicht = sum(fadenfrage.anzahl(g, t) + int(fadenfrage.vollstaendig(g, t)) for t in terme)
                if ergebnisfrage:
                    rang = max(-1, fadenfrage.ergebnis_rang(seiten[n - 1], n))
                    breite = sum(1 for t in terme if fadenfrage.anzahl(g, t))
                    stufe[(dok, n)] = (not gewicht, -min(1, rang), -breite, -rang, j)
                if gebunden:
                    kunststoff = assistent.traegt_namensteil(dok, namensteile) and not anderer_werkstoff(dok)
                else:
                    kunststoff = bool(gefragt_k and gefragt_k & (kst(dok) | assistent._kunststoffe(seiten[n - 1])))
                punkte.append((kunststoff, gewicht, dok, n, seiten[n - 1]))
        punkte.sort(key=lambda x: (-x[0], stufe.get((x[2], x[3]), (False, 0, 0, 0, 0)), -x[1]))
        if ergebnisfrage:
            nach_gewicht = sorted(punkte, key=lambda x: (-x[0],) + stufe[(x[2], x[3])][:3]
                                  + (stufe[(x[2], x[3])][4], -x[1]))
            punkte = fadenfrage.abwechselnd(punkte, nach_gewicht, schluessel=lambda x: (x[2], x[3]))
        if ergebnisfrage:
            punkte = assistent.ergebnis_vor_verwaltung(punkte, fragetext, dok=lambda x: x[2], gruppe=lambda x: x[0])
        aus, gesehen = [], set()
        for _k, _g, d, n, t in punkte:
            if schl(d, n) in gesehen:
                continue
            gesehen.add(schl(d, n))
            aus.append((d, n, t))
        aus = _ohne_fassungen(aus)
        if kern is not None:
            eigen = [e for e in aus if kern(e[0])]
            if assistent.meint_mehrere_auftraege(frage or begriffe):
                eigen = assistent.hauptdokumente_gestreut(eigen, frage or begriffe, dok=lambda x: x[0])
            aus = eigen + [e for e in aus if not kern(e[0])]
        return ende(aus, ungelesen)

    @staticmethod
    def _katalog_kandidaten(woerter, namen, hoechstens=40, punkte=None):
        if punkte is None:
            try:
                punkte = assistent.katalog_punkte(woerter, namen)
            except Exception:
                punkte = {}
        if not punkte:
            return []
        best = max(punkte.values())
        gruppe = [n for n in namen if punkte.get(n) == best]
        return gruppe if len(gruppe) <= hoechstens else []

    def _sperre_nehmen(self, frage):
        """Gespraechssperre fuer diese Anfrage. True = wir halten sie (eben
        genommen oder schon gehalten), False = dort laeuft eine andere
        Frage; der Wartetext ist dann schon raus."""
        kennung = GESPRAECHE.kennung(self.path, self.headers)
        gehalten = getattr(self, "_besitzt_sperre", None)
        if gehalten and gehalten[0] == kennung:
            return True
        if getattr(self, "_json_weg", False) and not GESPRAECHE._dauerhaft(kennung):
            # API-Aufruf OHNE sessionId ist kein Gespraech: Alle
            #   Automationen mit demselben Schluessel (n8n) teilen sich EINE
            #   Kennung. Eine Sperre wiese sie gegenseitig mit dem Wartetext
            #   ab - vorher hatte der JSON-Weg gar keine. Gezaehlt wird
            #   trotzdem (in do_POST): die Hintergrundpause wartet auch sie ab.
            self._besitzt_sperre = (kennung, None)
            return True
        marke = _arbeitet_nehmen(kennung, frage, angekommen=getattr(self, "_angekommen", None))
        if marke is None:
            try:
                self._sende_strom([{"uuid": _neue_marke("warten"), "type": "textResponseChunk",
                                    "textResponse": WARTE_TEXT, "sources": [],
                                    "close": True, "error": False}])
            except Exception:
                pass
            return False
        self._besitzt_sperre = (kennung, marke)
        return True

    def _sperre_loesen(self):
        gehalten = getattr(self, "_besitzt_sperre", None)
        self._besitzt_sperre = None
        if gehalten and gehalten[1]:
            _arbeitet_weg(*gehalten)

    def _gespraech_antwort(self, frage):
        """Stufe 2: Das Modell fuehrt den Zug - mit Werkzeugen und Faden.
        True = beantwortet. False = alter Weg."""
        if not bereich_sichtbar(self.path, self.headers):
            self._bereich_abweisen()
            return True
        if not self._sperre_nehmen(frage):
            return True
        self._takt("gespraech_tor")
        if getattr(self, "_messung", None) is not None:
            return self._gespraech_antwort_zug(frage)    # verschachtelt: die aeussere misst
        self._messung = messung.Messung(eingang=getattr(self, "_eingang", None))
        self._mess(parallel=max(0, chat_aktiv() - 1), hintergrund=_hintergrund_aktiv())
        self._frist = (frist.Frist(eingang=getattr(self, "_eingang", None),
                                   dauer=self._fristdauer(frage)) if frist.AN else None)
        try:
            return self._gespraech_antwort_zug(frage)
        finally:
            self._frist = None
            m, self._messung = self._messung, None
            if m is not None and m.hat("weg"):
                m.setze(ms_gesamt=m.seit_eingang_ms())
                m.schreiben()

    def _nachtrag_nur(self, frage, text):
        try:
            _schl = _nachtrag_schluessel(self.path, self.headers)
            if _schl:
                _nachtrag_merken(_schl, frage or "", text, [],
                                 int(self._angekommen or time.time()), self._anfrage)
        except Exception:
            pass

    def _faden_merken(self, frage, namen, dokumente, gespraech_k, faden_dok, verworfen=None, nur_genannt=False):
        try:
            _genannt = assistent.dokument_gemeint(frage, namen, streng=True)[0]
        except Exception:
            _genannt = None
        if nur_genannt:
            if _genannt and _genannt != verworfen and _genannt in (dokumente or []) \
                    and self._dok_im_bereich(_genannt):
                GESPRAECHE.dokument_merken(gespraech_k, _genannt)
            return
        if _genannt and _genannt != verworfen and self._dok_im_bereich(_genannt):
            GESPRAECHE.dokument_merken(gespraech_k, _genannt)
        elif dokumente:
            if faden_dok and faden_dok in dokumente:
                GESPRAECHE.dokument_merken(gespraech_k, faden_dok)
            else:
                GESPRAECHE.dokument_merken(gespraech_k, dokumente[-1])

    def _zum_schluss_senden(self, *stuecke):
        """Die fertige Antwort senden. Ist die Leitung weg (Stop, Tab zu),
        wird nicht gesendet - die Antwort ist dann schon festgehalten und
        erscheint als Nachtrag im Verlauf (Spec 1.3). Wirft nie."""
        if getattr(self, "_leitung_weg", False):
            return False
        try:
            for s in stuecke:
                self._strom_stueck(s)
            self._strom_schliessen()
            return True
        except (BrokenPipeError, ConnectionError, OSError):
            self._leitung_weg = True
            return False

    def _fristdauer(self, frage):
        """Spec 1.3: Ein ganzes Dokument zusammenzufassen darf laenger dauern -
        heute wird es fertig, nur langsam; das bleibt so."""
        try:
            if self._will_zusammenfassung(frage) and not assistent.ist_bestandsfrage_unscharf(frage):
                return frist.FRIST_ZUSAMMENFASSUNG
        except Exception:
            pass
        return frist.FRIST

    def _mess(self, **werte):
        """Messwerte setzen - bricht nie eine Antwort ab."""
        m = getattr(self, "_messung", None)
        if m is None:
            return
        try:
            m.setze(**werte)
        except Exception as e:
            print("[Messung] %s" % type(e).__name__, file=sys.stderr, flush=True)

    def _takt(self, schritt):
        """Vorlauf: die Zeit seit der letzten Marke dieser Anfrage `schritt` zuschreiben."""
        eingang = getattr(self, "_eingang", None)
        if eingang is None:
            return
        jetzt = time.monotonic()
        if getattr(self, "_teile_eingang", None) != eingang:
            self._teile, self._teile_eingang, self._teile_marke = {}, eingang, eingang
        self._teile[schritt] = self._teile.get(schritt, 0) + int((jetzt - self._teile_marke) * 1000)
        self._teile_marke = jetzt

    def _vorlauf_messen(self):
        """Beim ersten Modellaufruf des Zugs: Vorlauf und Teile in die Messzeile."""
        m = getattr(self, "_messung", None)
        if m is None or m.hat("ms_vorlauf"):
            return
        self._takt("modell_vorbereiten")
        self._mess(ms_vorlauf=m.seit_eingang_ms(), vorlauf_teile=dict(getattr(self, "_teile", None) or {}))

    def _gespraech_antwort_zug(self, frage):
        """Der Zug selbst (Stufe 2). Sperre und Messzeile liegen in der
        Huelle _gespraech_antwort."""
        gespraech_k = GESPRAECHE.kennung(self.path, self.headers)
        self._takt("gespraech_kennung")
        BESTAND.aktualisiere()
        self._takt("bestand_aktualisieren")
        namen = namen_der_anfrage(self.path, self.headers)
        self._takt("namen_der_anfrage")
        if not namen:
            if zugang_grund(self.path, self.headers) == "anmeldung":
                self._bereich_abweisen()
                return True
            return False
        faden_dok = GESPRAECHE.letztes_dokument(gespraech_k)
        if faden_dok and not self._dok_im_bereich(faden_dok):
            faden_dok = None            # fremdes Dokument aus einem alten Faden
        _mehrteil = len(assistent.normteile_der_frage(frage)) >= 2
        if _mehrteil:
            faden_dok = None
        _faden_aus_frage = False
        _faden_verworfen = None
        if assistent.fremde_norm(frage, faden_dok) and assistent.allgemeine_fachfrage(frage, namen):
            _faden_verworfen, faden_dok = faden_dok, None
        _faden_fremd = bool(faden_dok) and assistent.faden_passt_nicht(frage, faden_dok, namen)
        if _faden_fremd:
            _faden_verworfen, faden_dok = faden_dok, None
        _quer = assistent.fragt_quer(frage, namen, faden_dok)
        if _quer:
            faden_dok = None            # klare Querfrage schlaegt den Faden; eine vage gilt mit Faden nicht als quer
        _uebergreifend = assistent.fragt_dokumentuebergreifend(frage)
        if faden_dok and _uebergreifend:
            _faden_verworfen, faden_dok = faden_dok, None
            _faden_fremd = True
        if not faden_dok and not _quer and not _uebergreifend:
            # Nennt die Frage ein Dokument ("Was sagt die DVS 2213 zu ..."), gilt es
            # fuer diesen Zug als Faden - sonst sucht das Modell im ganzen Bereich.
            try:
                _g = assistent.dokument_gemeint(frage, namen, streng=True)[0]
                if _g and self._dok_im_bereich(_g) and not assistent.ergebnis_anderswo(frage, _g, namen):
                    faden_dok, _faden_aus_frage = _g, True
            except Exception:
                pass
        _angebot = GESPRAECHE.notiz(gespraech_k, "angebot")
        _angebot_hinweis = None
        _zusage_dok = None
        _zusage_ankuendigung = False
        _zusage_zeigen = None
        # Mischweg: in die Vektorsuche nur die Frage des Menschen - ohne angehaengten Text (wortsuche.py).
        _frage_vektor = frage
        _einspruch = bool(_angebot) and not (assistent.ist_zustimmung(frage) or assistent.ist_zusage(frage)) \
            and assistent.ist_ausfuehrungs_einspruch(frage)
        _zeigezusage = isinstance(_angebot, dict) and bool(_angebot.get("zeigen")) and assistent.ist_zeigezusage(frage)
        if _angebot and (assistent.ist_zustimmung(frage) or assistent.ist_zusage(frage) or _einspruch or _zeigezusage):
            _zusage_roh = frage
            frage = (_angebot.get("frage") if isinstance(_angebot, dict) else None) or frage
            _frage_vektor = frage
            _satz = _angebot.get("satz") if isinstance(_angebot, dict) else None
            _zd = _angebot.get("dokument") if isinstance(_angebot, dict) else None
            if _zd and _zd in namen and self._dok_im_bereich(_zd):
                faden_dok = _zusage_dok = _zd
            if isinstance(_angebot, dict) and _angebot.get("ankuendigung"):
                _angebot_hinweis = (gespraechsmodus.EINSPRUCH_HINWEIS if _einspruch else gespraechsmodus.ZUSAGE_HINWEIS) % (
                    _zusage_roh.strip(), assistent._titel_saubern(_zusage_dok) if _zusage_dok else "dem dort genannten Dokument")
                _zusage_ankuendigung = True
            elif _einspruch:
                _angebot_hinweis = gespraechsmodus.EINSPRUCH_HINWEIS % (
                    _zusage_roh.strip(), assistent._titel_saubern(_zusage_dok) if _zusage_dok else "dem dort genannten Dokument")
            elif _satz:
                _angebot_hinweis = ("Der Mensch hat dein Angebot angenommen: „%s“ – "
                                    "fuehre es jetzt aus." % _satz)
            if isinstance(_angebot, dict) and _angebot.get("zeigen"):
                _zusage_zeigen = (_zusage_dok, _angebot.get("seite"))
                if not _angebot_hinweis:
                    _angebot_hinweis = ("Der Mensch hat dein Angebot angenommen: „%s“ – "
                                        "fuehre es jetzt aus." % (_satz or _zusage_roh))
            GESPRAECHE.notiz_setzen(gespraech_k, "angebot", None)
            _fr0 = getattr(self, "_frist", None)
            if _fr0 is not None and self._fristdauer(frage) > _fr0.dauer:
                self._frist = frist.Frist(eingang=getattr(self, "_eingang", None),
                                          dauer=self._fristdauer(frage))
        elif (assistent.ist_vertiefung(frage) or assistent.ist_fortsetzung(frage)) \
                and GESPRAECHE.letzte_frage(gespraech_k):
            _frage_vektor = GESPRAECHE.letzte_frage(gespraech_k)[0]
            frage = "%s — bitte ausführlicher: weitere Einzelheiten und Belege%s." % (
                GESPRAECHE.letzte_frage(gespraech_k)[0],
                (" aus %s" % assistent._titel_saubern(faden_dok)) if faden_dok else "")
            _fr0 = getattr(self, "_frist", None)
            if _fr0 is not None and self._fristdauer(frage) > _fr0.dauer:
                self._frist = frist.Frist(eingang=getattr(self, "_eingang", None),
                                          dauer=self._fristdauer(frage))
        _zeige_vorige = False
        if not _zusage_zeigen and not _angebot_hinweis and gespraechsmodus.zeigewunsch(frage) \
                and not re.search(r"\d", frage or ""):
            try:
                _zv = self._vorige_zeigeseite(gespraech_k, namen, frage)
            except Exception:
                traceback.print_exc(file=sys.stderr)
                _zv = None
            if _zv:
                _zusage_zeigen, _zeige_vorige = _zv, True
        _ungebunden = None
        if not faden_dok and not _zusage_dok and not _angebot_hinweis and not _zusage_zeigen:
            try:
                _ungebunden = assistent.ungebundener_dokumentbezug(frage, namen)
            except Exception:
                traceback.print_exc(file=sys.stderr)
        _ungebunden_hinweis = None
        if _ungebunden:
            _kand = assistent.ungebundene_kandidaten(_ungebunden, namen)
            # R4: nach Relevanz zur Frage (Wortverzeichnis, Katalog), hoechstens 10 - nie alphabetisch.
            _rang = _nach_relevanz(frage, _kand) if len(_kand) > 1 else _kand
            if len(_kand) == 1:
                faden_dok = _kand[0]
            elif _kand and not _rang:
                # Kein Bericht passt zur Frage: keine Liste (R4); ohne freigegebenen Text fragt das Modell (R2).
                # Vorfinal g: ganz ohne Kandidaten bleibt es beim gewoehnlichen Weg.
                _ungebunden_hinweis = gespraechsmodus.UNGEBUNDEN_HINWEIS
            elif _kand:
                _kand = _rang
                _liste = "\n".join("- %s" % assistent.dokument_zeile(k) for k in _kand[:10])
                if len(_kand) > 10:
                    _liste += "\n\n*Die ersten 10 von %d Dokumenten im Arbeitsbereich.*" % len(_kand)
                GESPRAECHE.notiz_setzen(gespraech_k, "rueckfrage", {"frage": frage, "kandidaten": _kand[:10]})
                self._direkt_senden("rueckfrage", frage, "Welches Dokument meinst du? Nenn Kennung oder Verfasser "
                                    "oder eines aus der Liste:\n\n" + _liste)
                print("[Gespraech] Rueckfrage: '%s' ohne bestimmtes Dokument, %d zur Wahl" % (_ungebunden, len(_kand)),
                      file=sys.stderr, flush=True)
                return True
        self._takt("faden_dokument")
        _kategorien = None
        if len(namen) <= gespraechsmodus.LISTE_BIS:
            zeilen = [_dokumentzeile_fuers_modell(n) for n in sorted(namen)]
        else:
            # Grosser Bereich: die echte Zahl und die Kategorien, keine Teilliste.
            zeilen = sorted(namen)
            try:
                import collections as _c
                _je = _c.Counter(assistent._titel_saubern(n) for n in namen)
                _kategorien = assistent._gruppieren(sorted(_je), _je) or None
            except Exception:
                traceback.print_exc(file=sys.stderr)
        self._takt("dokumentliste")
        begonnen = time.time()
        self._strom_beginnen()
        stand = "gespraech-%d" % id(self)
        self._stand(stand, "Denke nach …")
        _m0 = re.match(r"^/api/(?:v1/)?workspace/([^/]+)", self.path or "")
        self._werkzeugaufrufe = []
        _vorher = GESPRAECHE.verlauf_kurz(gespraech_k, 1)
        _nach_fachfrage = bool(_vorher and _vorher[-1][0] == GESPRAECHE.notiz(gespraech_k, "fachfrage"))
        zustand = {"namen": namen, "frage": frage, "dokumente": [], "seiten": {}, "abbildungen": {},
                   "gezeigt": [], "seiten_gezeigt": [], "zusammengefasst": [], "stand": stand, "gespraech": gespraech_k,
                   "bestand_text": "", "allgemeinwissen": (_bereich_modus(_m0.group(1) if _m0 else None) == "chat") or (
                       ALLGEMEIN_FACHFRAGE and assistent.allgemeine_fachfrage(
                           frage, namen, None if (_faden_aus_frage or (_nach_fachfrage and assistent.rueckverweis(frage)))
                           else faden_dok)
                       # Nach einer Antwort, die keine Fachfrage war, meint "Gilt das auch fuer PP?" deren Material.
                       and not (_vorher and not _nach_fachfrage and assistent.rueckverweis(frage))
                       and gespraechsmodus.FACHFRAGE),
                   "fundstellen": [], "kalt": set(), "zeitgrenze": False,
                   "frist": getattr(self, "_frist", None),
                   # Werkzeuge mit / ohne gelesenen Inhalt - fuer den Fuss.
                   "werkzeug_voll": set(), "werkzeug_leer": set(),
                   # Was die Werkzeuge in diesem Zug geliefert haben - fuer die Tabellenpruefung.
                   "werkzeug_texte": [],
                   # Mischweg (doku/MISCHWEG.md): an/aus fuer diese Anfrage, Frage fuer die Vektorsuche, Bereich.
                   "vektor": vektorsuche.an(getattr(self, "_vektor_wunsch", None)), "vektor_frage": _frage_vektor,
                   "slug": _m0.group(1) if _m0 else None,
                   "vektor_faden": faden_dok,
                   "vektor_vorige": (GESPRAECHE.letzte_frage(gespraech_k) or (None,))[0],
                   "faden_verworfen": _faden_verworfen, "faden_nur_genannt": _faden_verworfen is not None and not _faden_fremd,
                   "zf_hoechstens": 1 if _ungebunden else None}
        self._mess(vektor="an" if zustand["vektor"] else "aus")
        self._mess(modus={True: "chat", gespraechsmodus.FACHFRAGE: "fachfrage"}.get(zustand["allgemeinwissen"], "abfrage"))
        # Fuer die naechste Frage: war diese eine Fachfrage? (gilt nur, solange sie der letzte Schritt ist)
        GESPRAECHE.notiz_setzen(gespraech_k, "fachfrage",
                                frage if zustand["allgemeinwissen"] == gespraechsmodus.FACHFRAGE else None)
        # Je Werkzeug: Meldung mit Dokument, Meldung ohne Dokument.
        _melde = {"seiten_lesen": ("Lese Seiten in %s …", "Lese Seiten …"),
                  "abbildungen_auflisten": ("Suche Abbildungen in %s …", "Suche Abbildungen …"),
                  "abbildung_zeigen": ("Hole die Abbildung aus %s …", "Hole die Abbildung …"),
                  "zusammenfassen": ("Lese %s vollständig …", "Lese das Dokument vollständig …"),
                  "zaehlen": ("Zähle in %s …", "Zähle …"),
                  "bestand": "Sehe in der Dokumentliste nach …",
                  "dokument_finden": "Suche das Dokument …",
                  "abkuerzung": ("Suche die Abkürzung in %s …", "Suche die Abkürzung …"),
                  "exportieren": "Stelle den Export zusammen …",
                  "seite_zeigen": ("Hole die Seite aus %s …", "Hole die Seite …"),
                  "bestand_durchsuchen": "Durchsuche alle Dokumente …",
                  "stoerfall_suchen": "Suche in Fehlerkatalogen und Handbüchern …",
                  "pruefungsfrage": "Hole die Frage aus dem Prüfungskatalog …"}

        def melden(name, args):
            t = _melde.get(name, "Arbeite …")
            if isinstance(t, tuple):
                dok = (args or {}).get("dokument")
                dok = assistent._titel_saubern(str(dok)) if dok else ""
                t = t[0] % dok if dok else t[1]
            self._stand(stand, t)

        _kx = {k: v for k, v in stoerfall.erkennen(frage).items() if v}
        _frage_modell = frage
        if _kx and stoerfall.ist_stoerfall(frage):
            _frage_modell = frage + "\n[Erkannter Störfall-Kontext: %s]" % stoerfall.kontext_zeile(_kx)
        # VORAB BELEGE HOLEN (deterministisch), damit das Modell nicht raet:
        #   Pruefungsfrage -> je Option; Stoerfall -> Stoerfallsuche; sonst ohne
        #   Faden-Dokument -> Bestandssuche mit den Fachwoertern der Frage.
        self._takt("zug_vorbereiten")
        _t_vor = time.monotonic()
        vorwissen = []
        _fr = zustand.get("frist")

        def _werkzeug_vermerkt(name, args, vorab=False, nachlese=False):
            zustand["_geliefert"], zustand["_abgebrochen"], zustand["_vektor_geliefert"] = [], 0, []
            zustand["_vorab"], zustand["_nachlese"] = vorab, nachlese
            _t0 = time.monotonic()
            erg = None
            try:
                erg = self._werkzeug(name, args, zustand)
            except Exception:
                zustand["werkzeug_leer"].add(name)
                raise
            finally:
                self._werkzeugaufrufe.append({
                    "name": name, "args": dict(args or {}), "paare": list(zustand.get("_geliefert") or []),
                    "vektor_paare": list(zustand.get("_vektor_geliefert") or []),
                    "ms": int((time.monotonic() - _t0) * 1000), "vorab": vorab,
                    "abgebrochen": zustand.get("_abgebrochen") or None,
                    "zeitgrenze": isinstance(erg, str) and erg.startswith("Nicht gelesen")})
            zustand["werkzeug_voll" if gespraechsmodus._ist_material(erg) else "werkzeug_leer"].add(name)
            if isinstance(erg, str):
                zustand["werkzeug_texte"].append(_ohne_bildmodell(erg))
            return erg
        _vorab = {"n": 0}

        def _vorab_werkzeug(name, args):
            """Ein Vorwissen-Werkzeug - nur unter dem Deckel und mit
            Werkzeugzeit (Spec 1.3); gezaehlt wird jede Ausfuehrung, nicht
            jeder Eintrag. None = nicht ausgefuehrt."""
            if _vorab["n"] >= frist.JE_FRAGE:
                return None
            if _fr is not None and _fr.fuer_werkzeug() is None:
                zustand["zeitgrenze"] = True
                return None
            _vorab["n"] += 1
            return _werkzeug_vermerkt(name, args, vorab=True)

        def _vorwissen_holen():
            nonlocal faden_dok
            try:
                # Offene Pruefungsfrage ("warum ist b richtig?"): der Katalogeintrag
                # samt Loesung liegt dem Modell vor - es muss nichts raten.
                _pf = GESPRAECHE.notiz(gespraech_k, "pruefung") or {}
                if _pf.get("dok") and _pf.get("nr"):
                    _f = self._katalogfrage(_pf["dok"], _pf["nr"])
                    if _f:
                        vorwissen.append(("pruefungsfrage", {"dokument": assistent._titel_saubern(_pf["dok"]), "nummer": _pf["nr"]},
                                          pruefungskatalog.zeile_fuer_modell(_f, assistent._titel_saubern(_pf["dok"]))))
                        if _pf["dok"] not in zustand["dokumente"]:
                            zustand["dokumente"].append(_pf["dok"])
                # Zusammenfassung gewuenscht: die VOLLSTAENDIGE Lesung (mehrstufig, mit Vorrat)
                # liegt dem Modell vor, bevor es antwortet - es kann sie mit Belegen aus
                # seiten_lesen ergaenzen und weitere Wuensche im selben Satz erledigen.
                _zdoks = []
                if _zusage_zeigen and _zusage_zeigen[0] and _zusage_zeigen[1]:
                    _za = {"dokument": _zusage_zeigen[0], "seite": int(_zusage_zeigen[1])}
                    _zerg = _vorab_werkzeug("seite_zeigen", _za)
                    if _zerg is not None:
                        vorwissen.append(("seite_zeigen", {"dokument": assistent._titel_saubern(_za["dokument"]),
                                                           "seite": _za["seite"]}, _zerg))
                if self._will_zusammenfassung(frage) and not assistent.ist_bestandsfrage_unscharf(frage):
                    if _mehrteil:
                        _zdoks = [d for d in assistent.normteil_dokumente(frage, namen) if self._dok_im_bereich(d)]
                    else:
                        _zdoks = [d for d in [_zusage_dok or assistent.dokument_gemeint(frage, namen)[0] or faden_dok] if d]
                for _zdok in _zdoks:
                    self._stand(stand, "Lese %s vollständig …" % assistent._titel_saubern(_zdok))
                    _zerg = _vorab_werkzeug("zusammenfassen", {"dokument": _zdok})
                    if _zerg is not None:
                        vorwissen.append(("zusammenfassen", {"dokument": assistent._titel_saubern(_zdok)}, _zerg))
                        if not _zerg.startswith("Nicht gelesen") and _zdok not in zustand["dokumente"]:
                            zustand["dokumente"].append(_zdok)
                optionen = assistent.optionen_finden(frage)
                if len(optionen) >= 2:
                    self._stand(stand, "Prüfungsfrage: suche Belege je Option …")
                    for buchstabe, text_opt in optionen[:6]:
                        erg = _vorab_werkzeug("bestand_durchsuchen", {"begriffe": text_opt})
                        if erg is None:
                            break
                        vorwissen.append(("bestand_durchsuchen", {"begriffe": "Option %s: %s" % (buchstabe, text_opt)}, erg))
                elif _kx and stoerfall.ist_stoerfall(frage):
                    self._stand(stand, "Störfall: suche in Fehlerkatalogen und Handbüchern …")
                    args = {"anlage": _kx.get("anlage", ""), "fehlercode": _kx.get("fehlercode", ""), "symptom": _kx.get("symptom", "")}
                    erg = _vorab_werkzeug("stoerfall_suchen", args)
                    if erg is not None:
                        vorwissen.append(("stoerfall_suchen", args, erg))
                elif faden_dok and not fadenfrage.gefragte_seiten(frage) and self._bildfrage_zu(faden_dok, frage):
                    self._stand(stand, "Suche Abbildungen in %s …" % assistent._titel_saubern(faden_dok))
                    erg = _vorab_werkzeug("abbildungen_auflisten", {"dokument": faden_dok})
                    if erg is not None:
                        vorwissen.append(("abbildungen_auflisten", {"dokument": assistent._titel_saubern(faden_dok)}, erg))
                elif (_mehrteil and not _zdoks) or (
                        not assistent.ist_anlagefrage(frage) and not assistent._ist_bestandsfrage(frage)
                        and not assistent.ist_fortsetzung(frage) and not assistent.ist_zusage(frage)
                        and fadenfrage.suchwoerter(frage, normnummern=False)
                        and not re.search(r"\b(?:bild|abbildung|grafik|diagramm|foto|zeig)\w*", frage, re.I)):
                    gefunden, erg = False, None
                    _absage = ("Zu '", "Dokument '", "Dieses Dokument", "Nicht gelesen", "Kein Volltext")
                    _normteile = assistent.normteile_der_frage(frage)
                    if _mehrteil:
                        _teile = [d for d in assistent.normteil_dokumente(frage, namen) if self._dok_im_bereich(d)]
                        gefunden = len(_teile) >= len(_normteile)
                        for _d in _teile:
                            self._stand(stand, "Lese Seiten in %s …" % assistent._titel_saubern(_d))
                            _e = _vorab_werkzeug("seiten_lesen", {"dokument": _d, "frage": frage})
                            if _e and not _e.startswith(_absage):
                                vorwissen.append(("seiten_lesen", {"dokument": assistent._titel_saubern(_d),
                                                                   "frage": frage}, _e))
                            else:
                                gefunden = False
                    else:
                        _gen = _zusage_dok or assistent.dokument_gemeint(frage, namen, streng=True)[0]
                        if assistent.ergebnis_anderswo(frage, _gen, namen):
                            _gen = None
                        _lesen = _gen if (_gen and self._dok_im_bereich(_gen)) else faden_dok
                        if _quer:
                            _lesen = None       # ueber mehrere Kunden: gleich der ganze Bestand
                        if _lesen:
                            self._stand(stand, "Lese Seiten in %s …" % assistent._titel_saubern(_lesen))
                            erg = _vorab_werkzeug("seiten_lesen", {"dokument": _lesen, "frage": frage})
                            if erg and not erg.startswith(_absage):
                                vorwissen.append(("seiten_lesen", {"dokument": assistent._titel_saubern(_lesen),
                                                                   "frage": frage}, erg))
                                gefunden = True
                        # Nur eine echte Fehlanzeige verwirft den Faden - keine Zeit- oder Werkzeuggrenze.
                        if erg and erg.startswith(("Zu '", "Dokument '")) and _faden_aus_frage:
                            # Erst diese Frage hat das Dokument festgelegt, und es traegt das
                            # Thema nicht: kein Faden, das Modell sucht im Bestand.
                            zustand["faden_verworfen"], faden_dok = faden_dok, None
                    if not gefunden:
                        self._stand(stand, "Durchsuche alle Dokumente …")
                        erg = _vorab_werkzeug("bestand_durchsuchen", {"begriffe": frage})
                        if erg is not None:
                            vorwissen.append(("bestand_durchsuchen", {"begriffe": frage}, erg))
            except Exception:
                traceback.print_exc(file=sys.stderr)
        _wach_vor = time.time()
        gespraechsmodus.mit_lebenszeichen(
            _vorwissen_holen,
            lambda: self._stand(stand, "%s (%d s)" % (getattr(self, "_letzter_stand", None) or "Suche Belege …",
                                                     int(time.time() - _wach_vor)), lebenszeichen=True),
            abstand=float(os.environ.get("KI4KI_LEBENSZEICHEN") or "20"))
        self._mess(ms_vorwissen=int((time.monotonic() - _t_vor) * 1000))
        self._takt("vorwissen")
        if self._abfrage_ohne_treffer(frage, namen, faden_dok, zustand, vorwissen):
            _text = fusszeile.abfrage_hinweis(_fachwissen_bereich_da())
            try:
                self._stand_weg(stand)
            except (BrokenPipeError, ConnectionError, OSError):
                self._leitung_weg = True
            self._mess(weg="hinweis")
            self._festhalten("gespraech", frage, _text, seit=begonnen)
            GESPRAECHE.merken(gespraech_k, frage, "gespraech", [], antwort=_text)
            _m = _neue_marke("gespraech")
            self._zum_schluss_senden(
                {"uuid": _m, "type": "textResponseChunk", "textResponse": _text, "sources": [],
                 "close": False, "error": False},
                self._abschluss_stueck(_m))
            return True
        if _zusage_zeigen and _angebot_hinweis:
            _gez = bool(_zusage_zeigen[0]) and any(d == _zusage_zeigen[0] for d, _s in zustand.get("seiten_gezeigt") or [])
            _angebot_hinweis += " " + (gespraechsmodus.ZUSAGE_GEZEIGT if _gez else gespraechsmodus.ZUSAGE_ZEIGEN)
        elif _zeige_vorige and any(d == _zusage_zeigen[0] for d, _s in zustand.get("seiten_gezeigt") or []):
            _angebot_hinweis = gespraechsmodus.ZUSAGE_GEZEIGT
        elif _zusage_ankuendigung and _angebot_hinweis:
            _vorab_da = bool(_zusage_dok) and (_zusage_dok in (zustand.get("zusammengefasst") or [])
                                               or any(d == _zusage_dok for d, _s in zustand.get("fundstellen") or []))
            _angebot_hinweis += " " + (gespraechsmodus.ZUSAGE_GELESEN if _vorab_da else gespraechsmodus.ZUSAGE_LESEN)
        _m = re.match(r"^/api/(?:v1/)?workspace/([^/]+)", self.path or "")
        _slug = _m.group(1) if _m else None
        _modell_b = modell_fuer_bereich(_slug)
        _wach_seit = time.time()

        def _wachhalten():
            self._stand(stand, "Formuliere die Antwort … (%d s)"
                        % int(time.time() - _wach_seit))

        def _klammern_vorbereitet(roh):
            """Der Antworttext, wie ihn Belegpruefer und Belegleser lesen: ohne Pruef-Auszeichnung und Allgemeinwissen,
            Klammern vereinzelt, lange Namen gekuerzt. -> (Text, nach Titel, nach Abdruck, lesbar)."""
            t = fadenfrage.ohne_pruefauszeichnung(roh or "")
            ab = gespraechsmodus.allgemein_ab(t)
            if ab >= 0:
                t = t[:ab]
            t = re.sub(r"([^\s(;,\n][^(),;\n]{0,89}?)\.(?:md|pdf)(\s*,\s*S(?:eite)?\.?\s*\d)", r"\1\2", t)
            nt, na, nl = _belegverzeichnis(namen)
            t = _belegklammern_vereinzeln(t, lambda n: _beleg_dokument(n, nt, na, nl)[0] is not None)
            t = _lange_namen_kuerzen(t, na, nl)
            return t, nt, na, nl

        def _belegleser_lauf(roh, rufen, zeit):
            t, nt, na, nl = _klammern_vorbereitet(roh)
            ablage = zustand.setdefault("_belegleser", {})
            zahl = zustand.setdefault("_belegleser_zahl", {"lief": 0, "saetze": 0, "hoch": 0, "runter": 0,
                                                            "fehler": 0, "ms": 0})
            erster_lauf = not zahl.get("laeufe")
            zahl["laeufe"] = int(zahl.get("laeufe") or 0) + 1
            faelle, heute = [], {}
            for m in gespraechsmodus._BELEG.finditer(t):
                k, _lesbar = _beleg_dokument(m.group(1), nt, na, nl)
                if not k or k in (zustand.get("kalt") or ()):
                    continue
                satz, sammel = _klammer_aussage(t, m)
                n = int(m.group(2))
                if sammel or not satz or gespraechsmodus.abwesenheit(satz) \
                        or self._aus_bildbeschreibung(k, n, satz, zustand):
                    continue
                u_heute, s_heute = _klammer_urteil(k, satz, m)
                ziel = _leser_ziel(k, satz, u_heute, s_heute, n)
                if ziel:
                    schl = _leser_schluessel(k, ziel, satz)
                    heute.setdefault(schl, u_heute)
                    faelle.append((schl, k, ziel, satz))
            if not faelle:
                return
            faelle.sort(key=lambda f: heute.get(f[0]) != "belegt")
            reserviert = _leser_reserviert()
            zahl["aufrufe_reserviert"] = reserviert
            neu = belegleser.lauf(faelle, _leser_seite, rufen, zeit, _zahlen,
                                  BELEGLESER_AUFRUFE - int(zahl.get("lief") or 0), BELEGLESER_SAETZE,
                                  zaehler=zahl, schon=ablage,
                                  sekunden=belegleser.GESAMT_SEKUNDEN - int(zahl.get("ms") or 0) / 1000.0,
                                  vorrang={f[0] for f in faelle if heute.get(f[0]) == "belegt"},
                                  vorrang_hoechstens=(BELEGLESER_AUFRUFE - reserviert
                                                      - int(zahl.get("vorrang_lief") or 0)),
                                  halten=_LESER_HALTEN if erster_lauf else 0)
            for schl, e in neu.items():
                ablage[schl] = e
                if e[0] == "belegt" and heute.get(schl) != "belegt":
                    zahl["hoch"] += 1
                elif e[0] in ("nein", "offen") and heute.get(schl) == "belegt":
                    zahl["runter"] += 1

        def _belegpruefer(roh):
            t, nt, na, nl = _klammern_vorbereitet(roh)
            gelesen = [assistent._titel_saubern(d) for d in zustand["dokumente"]]
            aus = {"bestaetigt": 0, "offen": [], "unbekannt": 0}
            for m in gespraechsmodus._BELEG.finditer(t):
                k, lesbar = _beleg_dokument(m.group(1), nt, na, nl)
                if not k:
                    aus["unbekannt"] += 1
                    continue
                if k in (zustand.get("kalt") or ()):
                    continue
                satz, sammel = _klammer_aussage(t, m)
                n = int(m.group(2))
                if sammel or self._aus_bildbeschreibung(k, n, satz, zustand):
                    continue
                if BELEGLESER and gespraechsmodus.abwesenheit(satz):
                    continue
                _heute, _hs = _klammer_urteil(k, satz, m)
                urteil, _s, _z = _leser_verrechnen(zustand, k, satz, n, _heute, _hs)
                if urteil is None or _zu_kurz(k, satz, urteil):
                    continue
                # Final Minor 8: nach einer Herabstufung durch den Belegleser kein Umzug per Wortdeckung.
                if urteil == "belegt" or (_heute != "belegt" and _quelle_umziehen(k, satz, gelesen)[0]):
                    aus["bestaetigt"] += 1
                elif _ohne_seitenansicht(k, zustand.setdefault("_ohne_seitenansicht", {})):
                    continue
                else:
                    aus["offen"].append((m.group(1).strip(), n, satz))
            return aus

        def _modell_fuehren(frage_m, hinweis=None, werkzeuge_vorab=None):
            return gespraechsmodus.mit_lebenszeichen(lambda: gespraechsmodus.fuehren(
                frage_m, GESPRAECHE.verlauf_kurz(gespraech_k, hoechstens=20), assistent._titel_saubern(faden_dok) if faden_dok else None,
                zeilen, _werkzeug_vermerkt,
                rolle=rolle.fuer_gespraech(_rolle_lesen(_slug)),
                allgemeinwissen=zustand["allgemeinwissen"],
                melden=melden, vorwissen=vorwissen,
                denken=True if (len(assistent.optionen_finden(frage)) >= 2 or assistent.ist_negativfrage(frage)) else None,
                kennungen=[assistent._titel_saubern(n) for n in namen], modell=_modell_b,
                frist=zustand.get("frist"),
                werkzeuge_vorab=_vorab["n"] if werkzeuge_vorab is None else werkzeuge_vorab, hinweis=hinweis,
                beim_ersten_aufruf=self._vorlauf_messen, kategorien=_kategorien,
                vor_angebot=lambda: zustand.__setitem__("_vor_angebot", _gelesen_stand(zustand)),
                werkzeug_waechter=lambda n, a: _werkzeug_vermerkt(n, a, nachlese=True),
                belegpruefer=_belegpruefer if BELEGRUNDE else None,
                belegleser=_belegleser_lauf if BELEGLESER else None),
                _wachhalten, abstand=float(os.environ.get("KI4KI_LEBENSZEICHEN") or "20"))
        e = _modell_fuehren(_frage_modell, hinweis=_angebot_hinweis or _ungebunden_hinweis)
        try:
            self._stand_weg(stand)
        except (BrokenPipeError, ConnectionError, OSError):
            # Leitung weg (Stop, Tab zu): Hier warf es bisher, und Pruefen,
            #   Festhalten und Gedaechtnis entfielen - die Antwort war verloren,
            #   obwohl ARBEITET_TEXT sie spaeter verspricht (Spec 1.3).
            self._leitung_weg = True
        if getattr(self, "_messung", None) is not None:
            try:
                self._messung.aus_ergebnis(e)
            except Exception as _me:
                print("[Messung] %s" % type(_me).__name__, file=sys.stderr, flush=True)
        self._mess(weg="schleife", dokumente=len(zustand.get("dokumente") or []),
                   zeitgrenze=bool(zustand.get("zeitgrenze")) or e.get("abschluss") in ("zeit", "aus"))
        if e.get("abschluss") == "leer" and not (zustand.get("fundstellen") or zustand.get("gelesen")):
            e["abschluss"] = None          # nichts zu zeigen: Fehlerweg wie bisher
        if e.get("abschluss") in ("aus", "leer"):
            return self._fundstellen_antwort(frage, zustand, e, gespraech_k, begonnen, faden_dok)
        # ---- Keine Kopie der vorigen Antwort -------------------------------
        # Bei einer Kopie ein zweiter Versuch mit Hinweis, sonst eine Kurzantwort;
        # "nochmal"/"wiederhol" darf wiederholen. Verglichen wird die volle Antwort,
        # nur wenn sie fehlt die Verlaufsfassung.
        _vorige = (GESPRAECHE.letzte_antwort(gespraech_k)
                   or (GESPRAECHE.verlauf_kurz(gespraech_k, 1) or [("", "", "")])[-1][2])

        def _ist_kopie(neu):
            # letzte_antwort haelt nur das ENDE langer Antworten - dann nur das
            # gleich lange Ende der neuen vergleichen.
            if len(_vorige) >= assistent.LETZTE_ANTWORT_ZEICHEN:
                neu = neu[-len(_vorige):]
            return assistent.ist_kopie(neu, _vorige)
        if (_vorige and e.get("text") and not e.get("fehler") and not assistent.will_wiederholung(frage)
                and _ist_kopie(e["text"])):
            _fr = zustand.get("frist")
            _e2 = None
            # Bilder des verworfenen Versuchs nicht an die neue Antwort haengen.
            zustand["gezeigt"][:] = []
            zustand["seiten_gezeigt"][:] = []
            if _fr is None or _fr.fuer_modell(30) is not None:
                print("[Gespraech] Kopie der vorigen Antwort - zweiter Versuch", file=sys.stderr, flush=True)
                # Hinweis nur ans Modell (an der Frage hielte ihn der Waechter
                # fuer eine Korrektur); der Werkzeug-Deckel gilt fuer beide Versuche zusammen.
                _hinweis2 = ("(Hinweis der Anlage: Das ist woertlich deine vorige Antwort - reagiere auf "
                             "die NEUE Eingabe: \u201e%s\u201c)" % frage)
                _e2 = _modell_fuehren(
                    _frage_modell,
                    hinweis=("%s\n\n%s" % (_angebot_hinweis, _hinweis2)) if _angebot_hinweis else _hinweis2,
                    werkzeuge_vorab=max(_vorab["n"], int(e.get("werkzeuge") or 0)))
                try:
                    self._stand_weg(stand)
                except (BrokenPipeError, ConnectionError, OSError):
                    self._leitung_weg = True
                if getattr(self, "_messung", None) is not None:
                    try:
                        _summe = dict(_e2)
                        for _f in ("modellaufrufe", "ms_modell", "ms_werkzeuge", "schluss_rueckfall"):
                            _summe[_f] = int(e.get(_f) or 0) + int(_e2.get(_f) or 0)
                        _summe["belegrunde"] = gespraechsmodus.belegrunde_zusammen(e.get("belegrunde"),
                                                                                   _e2.get("belegrunde"))
                        _summe["aufrufe_modell"] = gespraechsmodus.aufrufe_zusammen(e.get("aufrufe_modell"),
                                                                                    _e2.get("aufrufe_modell"))
                        self._messung.aus_ergebnis(_summe)
                    except Exception as _me:
                        print("[Messung] %s" % type(_me).__name__, file=sys.stderr, flush=True)
            if _e2 and _e2.get("fehler"):
                # Modellfehler im Zweitversuch: Fehlerweg, nicht die Kurzantwort.
                e = dict(_e2)
                e["text"] = ""
            elif (_e2 and _e2.get("text") and _e2.get("abschluss") != "aus"
                    and not _ist_kopie(_e2["text"])):
                e = _e2
            else:
                print("[Gespraech] Kopie bleibt - Kurzantwort", file=sys.stderr, flush=True)
                e = dict(_e2 or e)
                e["text"] = assistent.KOPIE_TEXT
                e["fehler"] = None
        if e.get("angebot_verworfen") and zustand.get("_vor_angebot") is not None:
            _gelesen_zuruecksetzen(zustand, zustand["_vor_angebot"])
        # Vorfinal i (Sicherheitsnetz): ein abgeschriebener Anlagenvermerk faellt vor jeder Pruefung weg.
        text = gespraechsmodus.vermerke_entfernen(e.get("text") or "")
        # Pruef-Auszeichnung kommt nur von der Anlage: Mitkopierte Links und
        # Vermerke werden zur nackten Klammer und neu geprueft.
        text = fadenfrage.ohne_pruefauszeichnung(text)
        # Regel 10 haelt das Modell nicht ein: Meta- und Fuellsaetze hier entfernen.
        # Fachfrage: Allgemeinwissen ans Ende unter die Kopfzeile, vor allem anderen - der Schutz
        # der Kennung gilt dann nur fuer diesen Absatz.
        _fachfrage = zustand.get("allgemeinwissen") == gespraechsmodus.FACHFRAGE
        if zustand.get("allgemeinwissen"):
            text = gespraechsmodus.allgemein_kopf(text)
        # Set 2, Frage 10: Wiederholungsschleife des Modells ("Zyklus 1, 2, 3, ... 197,").
        text = gespraechsmodus.entartung_entfernen(text)
        text = gespraechsmodus.meta_saetze_entfernen(text)
        text = gespraechsmodus.schlussangebot_entfernen(gespraechsmodus.rollenfragen_entfernen(text))
        if _fachfrage:
            text = gespraechsmodus.allgemein_ohne_bestand(text, zustand["werkzeug_texte"], namen)
            text = gespraechsmodus.allgemein_ohne_normzahlen(text, frage)
        if not text.strip() and not e.get("fehler"):
            e["fehler"] = "leere Antwort vom Modell"
            self._mess(fehler="leer")
        if e.get("fehler") and not text:
            print("[Gespraech] ausgefallen: %s" % e["fehler"], file=sys.stderr, flush=True)
            try:
                if GESPRAECHE.notiz(gespraech_k, "angebot"):
                    GESPRAECHE.notiz_setzen(gespraech_k, "angebot", None)
                GESPRAECHE.merken(gespraech_k, frage, "gespraech", antwort="", offen=True,
                                  pruefungsschritt=True)
            except Exception:
                traceback.print_exc(file=sys.stderr)
            _m = _neue_marke("gespraech")
            _meldung = gespraechsmodus.fehler_meldung(e["fehler"])
            if not self._zum_schluss_senden(
                    {"uuid": _m, "type": "textResponseChunk",
                     "textResponse": _meldung, "sources": [], "close": True, "error": False},
                    self._abschluss_stueck(_m)):   # sonst bleibt die Oberflaeche auf "Stop"
                self._nachtrag_nur(frage, _meldung)
            return True
        _werkzeugnamen = {n for n, _, _ in e["aufrufe"] if n != "waechter"}
        if zustand.get("bestand_text") and _werkzeugnamen and _werkzeugnamen <= {"bestand", "dokument_finden"} \
                and ("|" in zustand["bestand_text"] or "](" in zustand["bestand_text"]) \
                and "|" not in text and "](" not in text:
            text = zustand["bestand_text"]
        # ---- Pruefen und einbetten: Bilder nur, wenn es sie gibt ----------
        gezeigt = set()

        def _platzhalter(m):
            k, seite, nummer = m.group(1), int(m.group(2)), m.group(3)
            dok = absicht._kennung_finden(k, namen) or k
            for n, s, u in self._abbildungen_liste(dok):
                if n == nummer or s == seite:
                    gezeigt.add((dok, n))
                    return "\n\n" + self._bild_block(dok, n, s, u) + "\n\n"
            return ""
        text = gespraechsmodus.BILD_MARKE.sub(_platzhalter, text)

        def _seiten_platzhalter(m):
            k, seite = m.group(1), int(m.group(2))
            dok = absicht._kennung_finden(k, namen) or k
            return "\n\n" + self._seiten_block(dok, seite) + "\n\n"
        text = re.sub(r"\[\[SEITE:([^:\]]+):(\d{1,4})\]\]", _seiten_platzhalter, text)
        for dok, n, s, u in zustand["gezeigt"]:
            if (dok, n) not in gezeigt:
                text += "\n\n" + self._bild_block(dok, n, s, u)
                gezeigt.add((dok, n))
        for dok, seite in zustand["seiten_gezeigt"]:
            if "/seitenbild?dok=%s&seite=%d" % (quote(str(_pdf_schluessel(dok) or dok), safe=""), seite) not in text:
                text += "\n\n" + self._seiten_block(dok, seite)
        _kalt = zustand.get("kalt") or set()
        _warm = [d for d in zustand["dokumente"] if d not in _kalt]
        _faden_warm = faden_dok if faden_dok and faden_dok not in _kalt else None
        dok_fuer_bilder = _warm[-1] if _warm else _faden_warm
        gestrichen = []
        if dok_fuer_bilder:
            liste = {n: (s, u) for n, s, u in self._abbildungen_liste(dok_fuer_bilder)}
            def _seite_richtig(m):
                n = m.group(2).replace("-", ".")
                if n in liste and int(m.group(3)) != liste[n][0]:
                    return "%s%s – S. %d *(Seite korrigiert)*" % (m.group(1), n, liste[n][0])
                return m.group(0)
            text = re.sub(r"((?:Bild|Abbildung|Figure)\s*)(\d{1,2}[.\-]\d{1,3})\s*(?:—|-|–)\s*\[?S\.\s*(\d{1,4})\]?", _seite_richtig, text)
            for nummer in gespraechsmodus.bildnennungen(text)[:12]:
                if (dok_fuer_bilder, nummer) in gezeigt:
                    continue
                if nummer in liste:
                    if not gezeigt and len([1 for g in gezeigt]) < 3 and not zustand["gezeigt"]:
                        s, u = liste[nummer]
                        text += "\n\n" + self._bild_block(dok_fuer_bilder, nummer, s, u)
                        gezeigt.add((dok_fuer_bilder, nummer))
                else:
                    gestrichen.append(nummer)
            if gestrichen:
                _bild_titel = assistent._titel_saubern(dok_fuer_bilder)
                text = re.sub(r"\[?\b(Abbildung|Abb\.?|Bild)\s*(%s)\b\]?" % "|".join(re.escape(g) for g in gestrichen),
                              lambda m: "~~%s %s~~ (nicht in %s)" % (
                                  "Abbildung" if m.group(1).startswith("Abb") else "Bild", m.group(2), _bild_titel),
                              text)
                alle = self._abbildungen_liste(dok_fuer_bilder)
                echte = alle[:8]
                if echte:
                    dq = quote(str(_pdf_schluessel(dok_fuer_bilder) or dok_fuer_bilder), safe="")
                    if len(echte) < len(alle):
                        text += "\n\n**Die ersten %d Abbildungen in %s:**\n" % (len(echte), _bild_titel)
                    else:
                        text += "\n\n**Die Abbildung%s in %s:**\n" % ("" if len(alle) == 1 else "en", _bild_titel)
                    text += "\n".join("- Bild %s – [S. %d](/stelle?dok=%s&seite=%d): %s" % (n, s_, dq, s_, u)
                                       for n, s_, u in echte)
                    text += "\n\n*%d Abbildung%s insgesamt. „Zeig mir Bild %s“ holt eine davon.*" % (
                        len(alle), "" if len(alle) == 1 else "en", echte[0][0])
        text = re.sub(r"([^\s(;,\n][^(),;\n]{0,89}?)\.(?:md|pdf)(\s*,\s*S(?:eite)?\.?\s*\d)",
                      r"\1\2", text)
        _kenn = sorted({assistent._titel_saubern(n) for n in namen if n}, key=len, reverse=True)
        if _kenn:
            _k_muster = "|".join(re.escape(k) for k in _kenn)
            # Zwei Dinge bleiben bewusst unangetastet:
            #   - ein fertiger Markdown-Link "[X, S. 5](/stelle...)"  -> (?!\()
            #   - Literaturverweise des Originaltextes wie "[12, S. 45]" oder
            #     "[Ehr06, S. 7]": Der Name muss ein Dokument DIESES Bestands
            #     sein, sonst entstuende ein Link auf eine fremde Quelle.
            text = re.sub(r"\[(%s)\s*,\s*S\.?\s*(\d{1,4})\](?!\()" % _k_muster,
                          r"(\1, S. \2)", text)
            # Belege OHNE jede Klammer einklammern (s. o.).
            text = re.sub(r"(?<![\(\[\w])(%s)\s*,\s*S\.?\s*(\d{1,4})(?![\w)])" % _k_muster,
                          r"(\1, S. \2)", text)
        # Doppelte Zeilen (das Modell wiederholt "Bild 4.11 - ..., Seite 51" neben dem Block)
        _gesehen, _zeilen = set(), []
        for _z in text.split("\n"):
            _k = _z.strip().lower()
            if len(_k) > 12 and not _k.startswith(("|", "-", "*", "#")) and _k in _gesehen:
                continue
            _gesehen.add(_k)
            _zeilen.append(_z)
        text = _werkzeugmarken_entfernen("\n".join(_zeilen))
        if zustand.get("bildmodell"):
            text = _ohne_bildmeta(text)
        if e.get("text") != assistent.KOPIE_TEXT:
            text = _bildmodell_hinweis(text, zustand.get("bildmodell") if _bildmodell_hinweis_faellig(text, zustand, frage) else None)
        # ---- Jede Aussage mit Seitenangabe gegen die Seite pruefen --------
        _t_beleg = time.monotonic()
        unbelegt = 0
        belegt_z = 0
        offen_z = 0
        korrigiert_z = 0
        ungeprueft_z = 0        # sichtbar "nicht geprueft" statt roh
        kalt_z = 0              # Teil von offen_z
        leser_ohne_z = 0
        leser_gruende = {}
        klammer_v = 0
        # Gelesen = was die Werkzeuge fuer DIESE Antwort angefasst haben.
        _gelesen_roh = {assistent._titel_saubern(d): d for d in zustand["dokumente"]}
        zitiert = {}            # Dokument -> bestes Urteil (0 belegt, 1 offen, 2 nein)
        zum_verlinken = {}      # Name in der Klammer -> Dokument, nur belegte
        genannt = {}            # jedes Dokument, das eine Klammer nennt - fuer die Warnungen
        _sichtbar = {}          # Name, wie er in der Klammer steht -> Dokument
        _schlicht = []          # R12: (Name, Seite) der schlichten Klammern, die nie nachgeschlagen wurden
        _nach_titel, _nach_abdruck, _lesbar = _belegverzeichnis(namen)
        text = _dokumentlinks_lesbar(text, _nach_abdruck, _lesbar)

        def _beleg(m):
            nonlocal unbelegt, belegt_z, offen_z, korrigiert_z, ungeprueft_z, kalt_z, leser_ohne_z, klammer_v
            n = int(m.group(2))
            k, lesbar = _beleg_dokument(m.group(1), _nach_titel,
                                        _nach_abdruck, _lesbar)
            if not k:
                return m.group(0)          # Klammertext, kein Dokument des Bereichs
            genannt.setdefault(k, None)
            _sichtbar.setdefault(lesbar, k)
            if k in (zustand.get("kalt") or ()):
                ungeprueft_z += 1
                kalt_z += 1
                return _ungeprueft_klammer(lesbar, n, _schlicht)
            # Die Klammer allein auf ihrer Zeile: es zaehlt nur die unmittelbar vorige
            # Zeile; steht dort ein Block (Absatz, Tabelle, Liste), ist es ein Sammelbeleg.
            satz, sammel = _klammer_aussage(text, m)
            if sammel:
                # Ein Urteil ueber den ganzen Block wuerde auch erfundene Punkte verlinken.
                # R12: nie nachgeschlagen - schlichte Klammer, kein Vermerk, kein Link.
                ungeprueft_z += 1
                return _ungeprueft_klammer(lesbar, n, _schlicht)
            if self._aus_bildbeschreibung(k, n, satz, zustand):
                return _bildbeschreibung_klammer(lesbar, n)
            if BELEGLESER and gespraechsmodus.abwesenheit(satz):
                ungeprueft_z += 1
                return _ungeprueft_klammer(lesbar, n, _schlicht)
            urteil, seite = _klammer_urteil(k, satz, m)
            _heute, _heute_seite = urteil, seite
            _grund = {}
            urteil, seite, _leser_zitat = _leser_verrechnen(zustand, k, satz, n, urteil, seite, grund=_grund)
            if urteil is None:
                # Ohne Seiten nicht pruefbar - "nicht nachpruefbar", nie "nicht belegt".
                ungeprueft_z += 1
                return _ungeprueft_klammer(lesbar, n, _schlicht)          # R12
            if _zu_kurz(k, satz, urteil):
                # Zu kurz fuer ein Urteil. Nur eine Zahl, die im ganzen Dokument
                # fehlt, heisst weiter "nicht belegt". R12: schlichte Klammer.
                ungeprueft_z += 1
                return _ungeprueft_klammer(lesbar, n, _schlicht)
            if urteil in ("nein", "offen") and _heute != "belegt":
                # Falsches Dokument genannt? Nur gelesene, nur derselbe Kunde.
                # Final Minor 8: hat der Belegleser ein heutiges "belegt" herabgestuft (falsche Zeile), zieht die
                #   Wortdeckung die Aussage nicht in ein anderes Dokument um - dort stuende dieselbe falsche Zeile.
                d, s_d = _quelle_umziehen(k, satz, list(_gelesen_roh))
                if d:
                    roh_d = _gelesen_roh.get(d, d)
                    lesbar_d = _lesbar.get(roh_d) or _anzeigename(roh_d)
                    zitiert[d] = 0
                    genannt.setdefault(d, None)
                    zum_verlinken[lesbar_d] = d
                    _sichtbar.setdefault(lesbar_d, d)
                    belegt_z += 1
                    korrigiert_z += 1
                    return "(%s, S. %d) *(Quelle korrigiert)*" % (lesbar_d, s_d)
            if urteil in ("nein", "offen") and _ohne_seitenansicht(k, zustand.setdefault("_ohne_seitenansicht", {})):
                ungeprueft_z += 1
                return _ungeprueft_klammer(lesbar, n, _schlicht)
            zitiert[k] = min(zitiert.get(k, 2), {"belegt": 0, "offen": 1}.get(urteil, 2))
            if urteil in ("nein", "offen") and BELEGLESER:
                _geprueft = _leser_geprueft(zustand, k, satz, n, _heute, _heute_seite)
                if not _geprueft:
                    leser_ohne_z += 1
                _leser_grund_zaehlen(leser_gruende, _geprueft, _grund.get("grund"))
            if urteil == "nein":
                unbelegt += 1
                klammer_v += 1
                return fusszeile.vermerk(lesbar, n, "nein", link=_vermerk_link(k, n))
            if urteil == "offen":
                offen_z += 1
                klammer_v += 1
                return fusszeile.vermerk(lesbar, n, "offen", link=_vermerk_link(k, n))
            belegt_z += 1
            zum_verlinken[lesbar] = k
            if _leser_zitat:
                try:
                    _sch_l, _seiten_l = _belegquelle(k)
                except Exception:
                    _sch_l, _seiten_l = None, []
                if _sch_l and 0 < seite <= len(_seiten_l or []):
                    return "[%s, S. %d](/stelle?dok=%s&seite=%d&zitat=%s)" % (
                        lesbar, seite, quote(str(_sch_l), safe=""), seite, quote(_leser_zitat[:400], safe=""))
            return "(%s, S. %d)" % (lesbar, seite)
        text = _belegklammern_vereinzeln(
            text, lambda n: _beleg_dokument(n, _nach_titel, _nach_abdruck, _lesbar)[0] is not None)
        text = _lange_namen_kuerzen(text, _nach_abdruck, _lesbar)
        # Modelltabellen ohne Belegklammer: jede Zeile gegen die Zahlen der
        # Werkzeugtexte und aller Seiten der in diesem Zug beruehrten Dokumente.
        def _gelesen_zahlen():
            return _gelesene_zahlen(zustand["werkzeug_texte"], zustand["dokumente"], _kalt)
        def _gelesen_text():
            teile = [_material_text(zustand["werkzeug_texte"])]       # Vorfinal e: ohne Koepfe und Vermerke
            for _d in zustand["dokumente"]:
                if _d in _kalt:
                    continue
                try:
                    teile += list(_seitentexte_von(_d)[1] or [])
                except Exception:
                    traceback.print_exc(file=sys.stderr)
            return "\n".join(t or "" for t in teile)
        def _gelesen_zahlen_seiten():
            aus = _zahlen_und_daten(_material_text(zustand["werkzeug_texte"]))
            try:
                _vorher = [GESPRAECHE.letzte_antwort(gespraech_k) or ""] + \
                    [str(x[2] or "") for x in GESPRAECHE.verlauf_kurz(gespraech_k, hoechstens=20)]
            except Exception:
                _vorher = []
            for _t in _vorher:
                aus |= _zahlen_und_daten(_t)
            for _d, _s in zustand.get("fundstellen") or []:
                if _d in _kalt:
                    continue
                _txt = _leser_seite(_d, _s)
                if _txt:
                    aus |= _zahlen_und_daten(_txt)
            return aus
        _tab_n = _wert_n = 0
        if text != zustand.get("bestand_text"):
            text, _tab_n = _tabellenzeilen_pruefen(text, _gelesen_zahlen_seiten if BELEGLESER else _gelesen_zahlen)
            unbelegt += _tab_n
            if not zustand.get("allgemeinwissen") and (zustand.get("dokumente") or zustand.get("fundstellen")):
                text, _wert_n = _wertsaetze_vermerken(text, _gelesen_zahlen, texte=_gelesen_text)
                unbelegt += _wert_n
        text = gespraechsmodus._BELEG.sub(_beleg, text)
        # ---- Zitate und Seiten pruefen ------------------------------------
        # Verlinkt wird nur, was _beleg belegt hat (zum_verlinken).
        beruehrt = {}
        _verlinkbar_ergaenzen(beruehrt, zum_verlinken)
        ok = nein = 0
        if beruehrt:
            _zitat_schlicht = []

            def _zitat_ungeprueft(kennung, seite):
                _zitat_schlicht.append(kennung)
                return _ungeprueft_klammer(kennung, seite, _schlicht)
            text, ok, nein = fadenfrage.verlinken_mehrfach(text, beruehrt, schlicht=_zitat_ungeprueft)
            belegt_z = max(0, belegt_z - len(_zitat_schlicht))
            ungeprueft_z += len(_zitat_schlicht)
        text = _ungeprueft_aufloesen(text)
        self._mess(ms_beleg=int((time.monotonic() - _t_beleg) * 1000))
        if BELEGLESER and (zustand.get("_belegleser_zahl") or leser_ohne_z):
            _lz = dict(zustand.get("_belegleser_zahl") or {})
            _lz["vermerkt_ungeprueft"] = leser_ohne_z
            _lz.setdefault("aufrufe_reserviert", _leser_reserviert())
            _lz["gruende"] = {s: int(leser_gruende.get(s, 0)) for s in _LESER_GRUENDE}
            self._mess(belegleser=_lz)
        self._mess(vermerk_wege={"klammer": klammer_v, "tabellenzeile": int(_tab_n or 0),
                                 "wertsatz": int(_wert_n or 0), "zitat": int(nein or 0)})
        # ---- Fuss --------------------------------------------------------
        _bestand_antw = _ist_bestandsantwort(text, zustand.get("bestand_text"))
        try:
            import bestand as _bst
            _anz = _bst._anzeige
        except Exception:
            _anz = lambda t: t          # noqa: E731

        def _lesbar(d):
            return _anz(assistent._titel_saubern(d))
        _sauber_zu_roh = {assistent._titel_saubern(d): d
                          for d in zustand["dokumente"]}
        # Kurze Linktexte nur im Browser: Der JSON-Weg (Selbst-Check, n8n) liest die alte Form.
        _kurz, _kurz_je_dok = {}, {}
        if self._sammeln is None:
            try:
                # R12: die schlichten Klammern zaehlen bei der Wahl der Kurznamen mit (als Vermerkform).
                _wahl = text
                for _nm, _s in _schlicht:
                    _wahl = _wahl.replace("(%s, S. %d)" % (_nm, _s), fusszeile.vermerk(_nm, _s, "kurz"))
                _kurz_faden = [tuple(x) for x in (GESPRAECHE.notiz(gespraech_k, "kurznamen") or [])
                               if isinstance(x, (list, tuple)) and len(x) == 3]
                _kurz, _kurz_je_dok = _kurznamen_waehlen(_wahl, _sichtbar, _lesbar, bekannt=_kurz_faden)
            except Exception:
                traceback.print_exc(file=sys.stderr)
        _geprueft, _gesamt = fusszeile.belegzaehlung(
            belegt_z, zitat_nicht_gefunden=nein, nicht_belegt=unbelegt,
            seite_offen=offen_z, ungeprueft=ungeprueft_z)
        fuss = []
        if _gesamt:
            _zeile = fusszeile.belegzeile(_geprueft, _gesamt, ungeprueft=ungeprueft_z,
                                          fehlanzeige=gespraechsmodus.enthaelt_fehlanzeige(text))
            if _zeile:
                fuss.append(_zeile)
        elif (not _bestand_antw and e["aufrufe"] and not (
                zustand.get("fundstellen") or zustand.get("zusammengefasst") or zustand.get("gelesen")
                or zustand.get("seiten_gezeigt") or zustand.get("gezeigt") or zustand.get("bildmodell"))
                and not _nennt_bestandsdokument(text, namen)):
            # Gesucht, und in diesem Zug keine Seite, keine Zusammenfassung,
            # kein Volltext getroffen. Hat ein Werkzeug Inhalt gelesen und die
            # Antwort nennt nur keine Klammer (z. B. eine Zusammenfassung),
            # waere "nichts gefunden" falsch - dann steht keine Zeile da.
            fuss.append(fusszeile.NICHTS_GEFUNDEN)
        if e.get("abschluss") in ("zeit", "deckel"):
            # Grenze bleibt: ohne sie haelt der Leser eine abgebrochene Antwort fuer vollstaendig.
            _fs = zustand.get("fundstellen") or []
            fuss.append(fusszeile.grenze_zeile(e["abschluss"], len(_fs), len({d for d, _ in _fs}),
                                               werkzeuge=frist.JE_FRAGE))
        _warn = _fuss_warnungen([d for d in zitiert if zitiert[d] == 0],
                                [_sauber_zu_roh.get(d, d) for d in genannt], titel_von=_lesbar)
        if _warn:
            fuss.insert(0, "⚠ " + "; ".join(_warn))
        text = assistent.abgerissenes_ende_heilen(
            text, an_grenze=bool((e.get("nutzung") or {}).get("abgeschnitten"))
            or e.get("done_reason") == "length")
        _lang_ohne_fuss = text
        _titel_kurz = _kurz_titel(_kurz, _sichtbar, list(genannt) + list(zitiert), _lesbar)
        text, _legende = _kurz_mit_rueckweg(text, _kurz, _titel_kurz)
        if _schlicht and _kurz and not fadenfrage._offener_zaun(text.split("\n")):
            text, _leg_schlicht = _schlicht_kuerzen(text, _schlicht, _kurz, _titel_kurz)
            if not _legende:
                _legende = _leg_schlicht
        if _legende:
            try:
                _alt_k = [list(x) for x in (GESPRAECHE.notiz(gespraech_k, "kurznamen") or [])]
                _ids = {x[2] for x in _alt_k if len(x) == 3}
                for _n, _k in _kurz.items():
                    _i = _fuss_id(_sichtbar[_n])
                    if _k and _i not in _ids:
                        _alt_k.append([_k, _titel_kurz.get(_n) or _n, _i])
                        _ids.add(_i)
                GESPRAECHE.notiz_setzen(gespraech_k, "kurznamen", _alt_k[-200:])
            except Exception:
                traceback.print_exc(file=sys.stderr)
        # Die Legende steht VOR der Zeile, damit der Fuss die letzte Zeile bleibt.
        text = fadenfrage.legende_anhaengen(text, _legende)
        if fuss:
            text += "\n\n*" + " · ".join(fuss) + "*"
        # ---- Merken und senden -------------------------------------------
        self._faden_merken(frage, namen, zustand["dokumente"], gespraech_k, faden_dok,
                           zustand.get("faden_verworfen"), zustand.get("faden_nur_genannt"))
        _pruef = ([{"urteil": "woertlich"}] * ok + [{"urteil": "geglaettet"}] * belegt_z
                  + [{"urteil": "ungedeckt"}] * (nein + unbelegt))
        self._festhalten("gespraech", frage, text, quellen=[{"title": d} for d in zustand["dokumente"][:5]],
                         pruefungen=_pruef or None, seit=begonnen)
        _doks = list(zustand["dokumente"])
        if faden_dok:
            _doks = [faden_dok] + [d for d in _doks if d != faden_dok]
        # Nur an Anhaengen der Anlage (assistent._ANLAGE_ANHANG) schneiden, nicht an jeder
        # Trennlinie des Modells - sonst fiele das Angebot am Schluss weg.
        _ohne_anhang = assistent._ANLAGE_ANHANG.split(_lang_ohne_fuss)[0]
        try:
            _ang = assistent.angebot_aus(_ohne_anhang)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            _ang = None
        # Der Zug gehoert noch zur Pruefung, wenn das Modell die Pruefungsfrage
        # stellte oder eine Rueckfrage dazu ohne eigenes Angebot beantwortet.
        _pruefungsschritt = (any(n == "pruefungsfrage" for n, _, _ in e["aufrufe"][len(vorwissen):])
                             or (GESPRAECHE.letzte_art(gespraech_k) == "pruefung" and not _ang))
        GESPRAECHE.merken(gespraech_k, frage, "bestand" if _bestand_antw else "gespraech",
                          [{"title": d} for d in _doks[:3]],
                          antwort=re.sub(r"\n\n\*(?:%s|%s|Quelle:|durchsucht:|Bestand|Katalog|gelesen|gezählt|Bilder|Bild|Seite|Abkürzung|Export|Störfall|⚠|Antwort aus|Zeitgrenze|Suchgrenze)[^\n]*\*\s*$"
                                         % (fusszeile.BELEGZEILE_MUSTER, fusszeile.NICHTS_GEFUNDEN_MUSTER),
                                         "", _ohne_anhang).strip(),
                          pruefungsschritt=_pruefungsschritt)
        try:
            _zeig = gespraechsmodus.zeigeangebot(_ohne_anhang)
            if gespraechsmodus.handlung_angekuendigt(_ohne_anhang) or _zeig:
                if not _ang:
                    _ang = {"satz": [a for a in re.split(r"\n\s*\n", _ohne_anhang) if a.strip()][-1].strip(),
                            "frage": frage, "ankuendigung": True}
                if _zeig:
                    _ang["zeigen"], _ang["seite"] = True, _zeig.get("seite")
                _kenn = {assistent._titel_saubern(n): n for n in namen}
                _ad = _kenn.get(gespraechsmodus.angekuendigtes_dokument(_ohne_anhang, list(_kenn)))
                if _ad:
                    _ang["dokument"] = _ad
        except Exception:
            traceback.print_exc(file=sys.stderr)
        if _ang:
            try:
                GESPRAECHE.notiz_setzen(gespraech_k, "angebot", _ang)
            except Exception:
                traceback.print_exc(file=sys.stderr)
        _marke = _neue_marke("gespraech")
        _qs = self._quellen_fuer_oberflaeche(zustand) if (QUELLENLEISTE or self._sammeln is not None
                                                           or not _fuer_oberflaeche(self.path)) else []
        self._zum_schluss_senden(
            {"uuid": _marke, "type": "textResponseChunk",
             "textResponse": text, "sources": _qs, "close": False, "error": False},
            self._abschluss_stueck(_marke, _qs, e.get("nutzung"), e.get("ms")))
        print("[Gespraech] %d Werkzeuge in %d ms, Zitate %d/%d, unbelegt %d, Bilder %d%s"
              % (len(e["aufrufe"]), e["ms"], ok, ok + nein, unbelegt, len(gezeigt),
                 (", gestrichen " + ",".join(gestrichen)) if gestrichen else ""),
              file=sys.stderr, flush=True)
        # Messzeile: eine wegen der Frist nicht gelesene Klammer bleibt offen (R12 aendert nur Vermerk und Fuss).
        self._mess(belege_ok=ok + belegt_z, belege_offen=offen_z + kalt_z,
                   belege_nein=nein + unbelegt)
        return True

    def _abfrage_ohne_treffer(self, frage, namen, faden_dok, zustand, vorwissen):
        if ALLGEMEIN_FACHFRAGE or zustand.get("allgemeinwissen") or not vorwissen:
            return False
        if zustand.get("fundstellen") or zustand.get("dokumente") or zustand.get("zeitgrenze"):
            return False
        if not all(n == "bestand_durchsuchen" and _KEINE_STELLE.match(str(erg)) for n, _a, erg in vorwissen):
            return False
        try:
            if _bereich_modus(zustand.get("slug")) != "query":
                return False
            return bool(assistent.allgemeine_fachfrage(frage, namen, faden_dok))
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return False

    def _fundstellen_antwort(self, frage, zustand, e, gespraech_k, begonnen, faden_dok=None):
        """Keine Zeit mehr fuer eine ausformulierte Antwort (Spec 1.3): die
        bis dahin gelesenen Seiten als Liste - ohne Modell, ohne
        Belegpruefung, ohne langsame Leser. Erst senden, dann festhalten
        (das Festhalten kann den Thread benennen)."""
        reihe, je_dok = [], {}
        for dok, seite in list(zustand.get("fundstellen") or []) + list(zustand.get("listenseiten") or []):
            if dok not in je_dok:
                je_dok[dok] = []
                reihe.append(dok)
            if seite not in je_dok[dok]:
                je_dok[dok].append(seite)
        gelesen = zustand.get("gelesen") or {}
        nur_anfang = {d for d, _s in zustand.get("listenseiten") or []} - {d for d, _s in zustand.get("fundstellen") or []}
        for dok in gelesen:
            if dok not in je_dok:
                je_dok[dok] = []
                reihe.append(dok)
        gruppen = []
        import bestand as _bst          # lesbarer Titel wie im Fuss
        for dok in reihe:
            sch = _pdf_schluessel(dok)
            seiten = [(s, ("/stelle?dok=%s&seite=%d" % (quote(str(sch), safe=""), s)) if sch else None)
                      for s in je_dok[dok]]
            vermerk = ""
            g = gelesen.get(dok)
            if g and g[0] < g[1]:
                vermerk = "teilweise gelesen (%s von %s Zeichen)" % (
                    fusszeile.zahl(g[0]), fusszeile.zahl(g[1]))
            elif g:
                vermerk = "vollständig gelesen"
            elif dok in nur_anfang:
                vermerk = "nur Deckblatt und Inhalt gelesen"
            gruppen.append((_bst._anzeige(assistent._titel_saubern(dok)), seiten, vermerk))
        fr = getattr(self, "_frist", None)
        leer = e.get("abschluss") == "leer"
        text = fusszeile.fundstellenliste(gruppen, int(fr.dauer if fr is not None else frist.FRIST),
                                          gespeichert=bool(zustand.get("zf_gespeichert")), leer=leer)
        if leer:
            self._mess(weg="fundstellen", abschluss="leer", fehler="leer", dokumente=len(reihe))
        else:
            self._mess(weg="fundstellen", abschluss="aus", zeitgrenze=True, dokumente=len(reihe))
        try:
            # Quellenleiste nur aus dem Speicher (die Seiten wurden in diesem
            # Zug gelesen) - nie ein kaltes PDF.
            with pdfstelle.lesegrenze(lambda: 0.0):
                _qs = self._quellen_fuer_oberflaeche({"dokumente": reihe, "seiten": je_dok})
        except Exception:
            _qs = []
        _marke = _neue_marke("gespraech")
        self._zum_schluss_senden(
            {"uuid": _marke, "type": "textResponseChunk",
             "textResponse": text, "sources": _qs, "close": False, "error": False},
            self._abschluss_stueck(_marke, _qs, e.get("nutzung"), e.get("ms")))
        kurz = ("Keine Antwort%s. Gelesen: " % ("" if leer else " (Zeitgrenze)") + "; ".join(
            ("%s S. %s" % (assistent._titel_saubern(d), ", ".join(str(s) for s in je_dok[d])))
            if je_dok[d] else assistent._titel_saubern(d) for d in reihe) + ".") if reihe \
            else "Keine Antwort%s." % ("" if leer else " (Zeitgrenze)")
        self._festhalten("fundstellen", frage, text, quellen=[{"title": d} for d in reihe[:5]],
                         seit=begonnen)
        self._faden_merken(frage, zustand.get("namen") or [], reihe, gespraech_k, faden_dok,
                           zustand.get("faden_verworfen"), zustand.get("faden_nur_genannt"))
        GESPRAECHE.merken(gespraech_k, frage, "gespraech", [{"title": d} for d in reihe[:3]],
                          antwort=kurz, offen=True)
        return True

    def _bestand_zusatz(self, namen, hoechstens=120):
        """Spalte 'Art' des Index: Dissertation/Norm-Art aus der Kennung, sonst
        Dateiart (PDF · n S. / Excel / Word / Text) und ob es ein
        Pruefungskatalog ist. Schluessel = Anzeigetitel (wie in der Tabelle)."""
        aus = {}
        _mess_teile = getattr(self, "_bestand_teile", None)
        try:
            import bestand as _bst
        except Exception:
            _bst = None
        zeilen = []
        _t0 = time.monotonic()
        try:
            BESTAND.aktualisiere()
        except Exception:
            pass
        _teil_dazu(_mess_teile, "aktualisieren", _t0)
        _t0 = time.monotonic()
        for n in list(namen or [])[:hoechstens]:
            anzeige = assistent._titel_saubern(n)
            zeilen.append((n, anzeige, _pdf_schluessel(n)))
        _teil_dazu(_mess_teile, "schluessel", _t0)
        _t0 = time.monotonic()
        # Originaldateien aller Zeilen in einem Durchlauf, nicht einem je Titel.
        archiv = _archivdateien([a for _n, a, _s in zeilen] + [n for n, _a, s in zeilen if not s])
        _teil_dazu(_mess_teile, "archiv", _t0)
        _ms_seiten = _ms_katalog = 0.0
        for n, anzeige, sch in zeilen:
            teile = []
            try:
                art = _bst.art_von(anzeige) if _bst else None
            except Exception:
                art = None
            if art:
                teile.append(art)
            if sch:
                _t1 = time.monotonic()
                seiten = _seitenzahl_schnell(PDFS.get(sch, ""))
                _ms_seiten += time.monotonic() - _t1
                # Word/PowerPoint, das die Aufnahme nach PDF gewandelt hat (Phase 0)
                original = archiv.get(anzeige) or ""
                herkunft = {".docx": "Word", ".doc": "Word", ".odt": "Textdokument", ".rtf": "Textdokument",
                            ".pptx": "PowerPoint", ".ppt": "PowerPoint", ".odp": "Präsentation"}.get(
                    os.path.splitext(original)[1].lower(), "")
                teile.append(("%s → " % herkunft if herkunft else "") + ("PDF · %d S." % seiten if seiten else "PDF"))
            else:
                datei = archiv.get(anzeige) or archiv.get(n) or ""
                endung = os.path.splitext(datei)[1].lower()
                teile.append({".xlsx": "Excel", ".xls": "Excel", ".csv": "Tabelle (CSV)", ".docx": "Word", ".doc": "Word",
                              ".pptx": "PowerPoint", ".ppt": "PowerPoint", ".txt": "Text", ".html": "HTML",
                              ".htm": "HTML", ".md": "Text", ".odt": "Textdokument (ODT)"}.get(endung, "Datei" if datei else "Text"))
            _t1 = time.monotonic()
            try:
                anzahl = self._katalog_anzahl(n)
                if anzahl >= 3:
                    teile.append("Prüfungskatalog (%d Fragen)" % anzahl)
            except Exception:
                pass
            _ms_katalog += time.monotonic() - _t1
            aus[anzeige] = " · ".join(teile)
        for _s, _sek in (("seitenzahl", _ms_seiten), ("katalog", _ms_katalog)):
            if isinstance(_mess_teile, dict):
                _mess_teile[_s] = _mess_teile.get(_s, 0) + int(_sek * 1000)
        _ZUSATZ.sichern()
        return aus

    # ------------------------------------------------------ Pruefungskatalog
    _KATALOGE = {}      # bestandsschluessel -> (textlaenge, fragen)

    def _katalog_anzahl(self, dok):
        try:
            s = bestandsschluessel(dok, nachladen=False)
            stand = BESTAND.stand(s) if s else None
        except Exception:
            return 0
        if not stand:
            return 0
        alt = Griff._KATALOGE.get(s)
        if alt and alt[0] == stand:
            return len(alt[1])
        fp = _Dauerspeicher.schluessel("k", _katalog_stempel(), *stand)
        gemerkt = _ZUSATZ.hole("k", fp)
        if gemerkt is not None:
            return gemerkt
        # Wie _katalog_fragen - aber gemerkt wird nur, was aus GELESENEM Text kam (M2: rohtext liefert bei einem
        #   Lesefehler '' - das waere sonst dauerhaft "kein Katalog").
        try:
            t = BESTAND.rohtext(s)
        except Exception:
            return 0
        if not (t or "").strip():
            return 0
        fragen = pruefungskatalog.fragen_aus_text(t)
        Griff._KATALOGE[s] = (stand, fragen)
        _ZUSATZ.setze("k", fp, len(fragen))
        return len(fragen)

    def _katalog_fragen(self, dok, nachladen=True):
        """Die Fragen eines Dokuments - [] wenn es kein Katalog ist."""
        try:
            s = bestandsschluessel(dok, nachladen=nachladen)
            stand = BESTAND.stand(s) if s else None
        except Exception:
            return []
        if not stand:
            return []
        alt = Griff._KATALOGE.get(s)
        if alt and alt[0] == stand:
            return alt[1]
        t = BESTAND.rohtext(s)
        fragen = pruefungskatalog.fragen_aus_text(t) if t.strip() else []
        Griff._KATALOGE[s] = (stand, fragen)
        return fragen

    def _kataloge_im_bereich(self, namen):
        try:
            BESTAND.aktualisiere()
        except Exception:
            pass
        return [n for n in sorted(namen) if len(self._katalog_fragen(n, nachladen=False)) >= 3]

    def _katalogfrage(self, dok, nr):
        for f in self._katalog_fragen(dok):
            if f["nr"] == nr:
                return f
        return None

    def _pruefungsfrage_stellen(self, gespraech_k, dok, nummer=None, thema=""):
        """Die naechste (oder gewuenschte) Frage als Chat-Text; merkt sie im Faden."""
        fragen = self._katalog_fragen(dok)
        titel = assistent._titel_saubern(dok)
        if not fragen:
            return None
        alt = GESPRAECHE.notiz(gespraech_k, "pruefung") or {}
        gestellt = list(alt.get("gestellt") or []) if alt.get("dok") == dok else []
        f = pruefungskatalog.waehlen(fragen, gestellt, nummer, thema)
        if not f:
            return "Frage %s gibt es in %s nicht — der Katalog hat die Fragen 1 bis %d." % (nummer, titel, len(fragen))
        text, z = pruefungskatalog.stellen(f, gesamt=len(fragen), kennung=titel, quelle=self._katalog_quelle(dok, f))
        z.update({"dok": dok, "gestellt": (gestellt + [f["nr"]])[-500:]})
        GESPRAECHE.notiz_setzen(gespraech_k, "pruefung", z)
        GESPRAECHE.dokument_merken(gespraech_k, dok)
        return text

    def _katalog_quelle(self, dok, f, nummer=True):
        """Quellenangabe mit Link: PDF -> Seite, sonst die Originaldatei."""
        titel = assistent._titel_saubern(dok)
        # Die Nummer ist die laufende Fragennummer, nicht die Tabellenzeile.
        zusatz = " — Frage %d" % f.get("nr", 0) if nummer else ""
        sch = _pdf_schluessel(dok)
        if sch:
            seite = int(f.get("seite") or 0)
            if seite > 0:
                return "[%s, S. %d](/stelle?dok=%s&seite=%d)%s" % (
                    titel, seite, quote(str(sch), safe=""), seite, zusatz)
            return "[%s](/pdf/%s)%s" % (titel, quote(str(sch), safe=""), zusatz)
        return "[%s](/pdf/%s)%s" % (titel, quote(titel, safe=""), zusatz)

    def _katalog_fundort(self, dok, f):
        """Wo eine Katalogfrage steht - die Nummer nur einmal im Satz."""
        return "Die Frage %d steht in %s." % (f.get("nr", 0), self._katalog_quelle(dok, f, nummer=False))

    def _pruefungsfrage_werkzeug(self, args, zustand):
        """Werkzeug fuer das Modell (Stufe 2) - derselbe Weg wie der direkte."""
        namen = zustand["namen"]
        kat = self._kataloge_im_bereich(namen)
        dok = None
        wunsch = str(args.get("dokument") or "").strip()
        if wunsch:
            dok = absicht._kennung_finden(wunsch, namen) or assistent.dokument_gemeint(wunsch, namen)[0]
            if dok and dok not in kat:
                return "%s ist kein Pruefungskatalog (keine Fragen mit Optionen darin)." % assistent._titel_saubern(dok)
        if not dok:
            if len(kat) == 1:
                dok = kat[0]
            elif not kat:
                return "Im Bereich liegt kein Pruefungskatalog (keine Datei mit Fragen und Antwortoptionen)."
            else:
                return "Mehrere Kataloge im Bereich: " + "; ".join(assistent._titel_saubern(k) for k in kat) + \
                       " - frag den Menschen, welcher gemeint ist."
        if dok not in zustand["dokumente"]:
            zustand["dokumente"].append(dok)
        try:
            nummer = int(args.get("nummer") or 0) or None
        except Exception:
            nummer = None
        t = self._pruefungsfrage_stellen(zustand["gespraech"], dok, nummer, str(args.get("thema") or ""))
        return (t + "\n\n[Gib diesen Text UNVERAENDERT aus - Frage und Optionen woertlich.]") if t else "Katalog leer."

    def _pruefung_antwort(self, frage):
        """Deterministischer Pruefungsweg: Frage aus dem Katalog stellen,
        Antwort gegen den Katalog pruefen. True = erledigt."""
        offen = None
        gespraech_k = GESPRAECHE.kennung(self.path, self.headers)
        try:
            offen = GESPRAECHE.notiz(gespraech_k, "pruefung") or {}
        except Exception:
            offen = {}
        wunsch = pruefungskatalog.ist_wunsch(frage)
        if not wunsch and not offen:
            return False
        if not bereich_sichtbar(self.path, self.headers):
            return False
        BESTAND.aktualisiere()
        namen = namen_der_anfrage(self.path, self.headers)
        if not namen:
            return False
        kat = self._kataloge_im_bereich(namen)
        nennung = pruefungskatalog.genanntes_dokument(frage)
        genannt = assistent.dokument_gemeint(nennung, namen)[0] if nennung else None
        if nennung and not genannt:
            genannt = assistent.dokument_gemeint(frage, kat)[0] if kat else None

        def _kataloge_zeile():
            return "\n".join("- %s (%d Fragen)" % (assistent._titel_saubern(k), len(self._katalog_fragen(k))) for k in kat)
        _sachfrage = re.search(r"\b(?:zeig|bild|abbildung|was|wie|warum|wieso|welche|erkl(?:ä|ae)r|fasse|vergleich|liste)\w*", frage, re.I)
        if nennung and (wunsch or (offen and not _sachfrage)) and (not genannt or genannt not in kat):
            # Ohne Kataloge keine leere Liste, sondern ein Satz.
            if genannt and genannt not in kat:
                t = ("**%s** ist kein Prüfungskatalog.\n\nPrüfungskataloge in diesem Arbeitsbereich:\n%s"
                     % (assistent._titel_saubern(genannt), _kataloge_zeile()) if kat else
                     "**%s** ist kein Prüfungskatalog, und in diesem Arbeitsbereich liegt auch keiner."
                     % assistent._titel_saubern(genannt))
            else:
                t = ("Einen Prüfungskatalog „%s“ finde ich in diesem Arbeitsbereich nicht.\n\n"
                     "Prüfungskataloge in diesem Arbeitsbereich:\n%s\n\nSag mir, aus welchem ich fragen soll."
                     % (nennung, _kataloge_zeile()) if kat else
                     "Einen Prüfungskatalog „%s“ finde ich in diesem Arbeitsbereich nicht, und es liegt "
                     "hier auch kein anderer." % nennung)
            if kat:
                GESPRAECHE.notiz_setzen(gespraech_k, "pruefung", {"auswahl": kat})
            self._direkt_senden("pruefung", frage, t)
            print("[Pruefung] genanntes Dokument %r nicht als Katalog gefunden" % nennung, file=sys.stderr, flush=True)
            return True
        # 1) Es liegt eine Frage vor: Antwort pruefen / weiter / Quelle / Beschwerde / anderer Katalog
        if offen.get("dok") and offen.get("nr") and not wunsch:
            f = self._katalogfrage(offen["dok"], offen["nr"])
            if f:
                if genannt and genannt in kat and genannt != offen["dok"] and not _sachfrage:
                    t = self._pruefungsfrage_stellen(gespraech_k, genannt)
                    if t:
                        self._direkt_senden("pruefung", frage, t, dok=genannt)
                        return True
                if pruefungskatalog.will_link(frage) or pruefungskatalog.ist_beschwerde(frage):
                    t = self._katalog_fundort(offen["dok"], f) + "\n\n"
                    if f.get("richtig") is None:
                        t += "Der Katalog nennt keine Lösungen. Im Link siehst du das Original. "
                    t += "Nächste Frage: „weiter“."
                    self._direkt_senden("pruefung", frage, t, dok=offen["dok"])
                    return True
                if pruefungskatalog.ist_weiter(frage):
                    t = self._pruefungsfrage_stellen(gespraech_k, offen["dok"])
                    if t:
                        self._direkt_senden("pruefung", frage, t, dok=offen["dok"])
                        print("[Pruefung] naechste Frage aus %s" % offen["dok"], file=sys.stderr, flush=True)
                        return True
                urteil = pruefungskatalog.pruefen(frage, f, offen, kennung=assistent._titel_saubern(offen["dok"]))
                if urteil:
                    self._direkt_senden("pruefung", frage, urteil, dok=offen["dok"])
                    print("[Pruefung] Antwort zu Frage %d geprueft" % f["nr"], file=sys.stderr, flush=True)
                    return True
            return False        # "warum?", andere Frage -> Gespraech mit Vorwissen
        # 1b) Es wurde nach dem Katalog gefragt (mehrere): Auswahl
        if offen.get("auswahl") and not wunsch:
            g, _k = assistent.dokument_gemeint(frage, offen["auswahl"])
            if not g:
                return False
            t = self._pruefungsfrage_stellen(gespraech_k, g)
            if t:
                self._direkt_senden("pruefung", frage, t, dok=g)
                return True
            return False
        if not wunsch:
            return False
        # 2) Wunsch nach einer Frage
        dok = assistent.dokument_gemeint(frage, kat)[0] if kat else None
        if not dok and len(kat) == 1:
            dok = kat[0]
        if not dok:
            if not kat:
                _erstes = sorted(namen)[:1]
                t = ("In diesem Arbeitsbereich liegt kein Prüfungskatalog. Stell stattdessen eine Fachfrage "
                     "zu den Dokumenten%s." % ((", z. B. zu %s" % assistent._titel_saubern(_erstes[0])) if _erstes else ""))
                self._direkt_senden("pruefung", frage, t)
                return True
            GESPRAECHE.notiz_setzen(gespraech_k, "pruefung", {"auswahl": kat})
            t = "Es gibt mehrere Kataloge — welcher?\n\n" + "\n".join("- %s (%d Fragen)" % (
                assistent._titel_saubern(k), len(self._katalog_fragen(k))) for k in kat)
            self._direkt_senden("pruefung", frage, t)
            return True
        t = self._pruefungsfrage_stellen(gespraech_k, dok, pruefungskatalog.gewuenschte_nummer(frage),
                                         pruefungskatalog.gewuenschtes_thema(frage))
        if not t:
            return False
        self._direkt_senden("pruefung", frage, t, dok=dok)
        print("[Pruefung] Frage aus %s gestellt" % dok, file=sys.stderr, flush=True)
        return True

    def _absicht_ausfuehren(self, frage):
        """Die vom Modell erkannte Absicht mit den vorhandenen Werkzeugen
        ausfuehren. True = erledigt. False = der Regel-Weg macht weiter."""
        a = self._absicht
        if not a:
            return False
        gespraech = GESPRAECHE.kennung(self.path, self.headers)
        aktion = a["aktion"]
        dok = a.get("dokument")
        frage_um = a.get("frage") or frage
        # Ein genanntes Dokument wird zum Faden-Dokument (Pivot).
        if dok and dok != GESPRAECHE.letztes_dokument(gespraech) and aktion not in ("vergleich", "bestand"):
            GESPRAECHE.dokument_merken(gespraech, dok)
            print("[Absicht] Dokumentwechsel: %r" % dok, file=sys.stderr, flush=True)
        if aktion == "klaerfrage":
            namen = namen_der_anfrage(self.path, self.headers)
            kand = sorted(namen)[:10]
            if not kand:
                return False
            liste = "\n".join("- %s" % assistent.dokument_zeile(k) for k in kand)
            kopf = "Welches Dokument meinst du? Nenn Kennung oder Verfasser oder eines aus der Liste:"
            if len(namen) > 10:
                liste += "\n\n*Die ersten 10 von %d Dokumenten im Arbeitsbereich.*" % len(namen)
            GESPRAECHE.wahl_merken(gespraech, kand)
            self._direkt_senden("rueckfrage", frage, kopf + "\n\n" + liste, merk_art="zusammenfassung")
            return True
        if aktion == "smalltalk":
            self._direkt_senden("meta", frage, _meta_gruss_text(frage))
            return True
        if aktion == "bild":
            _ab = 3 if re.search(r"\b(?:andere|weitere|mehr|noch)\b", frage, re.I) and \
                GESPRAECHE.letzte_art(gespraech) == "bild" else 0
            return self._bild_antwort(frage, erzwinge=dok, ab=_ab, aspekt=a.get("aspekt") or "")
        if aktion == "fakten":
            return self._fakten_antwort(frage, dok)
        if aktion == "abkuerzung":
            kurz = assistent.abkuerzungs_frage(frage) or assistent.abkuerzungs_frage(frage_um) \
                or (a.get("aspekt") if a.get("aspekt") and sum(1 for c in a["aspekt"] if c.isupper()) >= 2 else None)
            if kurz and dok:
                return self._abkuerzung_antwort(frage, kurz, dok)
            return False
        if aktion == "vergleich":
            return self._vergleich_antwort(frage, dok, a.get("zweites_dokument"), a.get("aspekt") or "")
        if aktion == "export":
            return self._export_antwort(frage, dok)
        if aktion == "zusammenfassung":
            return self._zusammenfassung(frage, erzwinge=dok)
        if aktion == "frage_an_dokument":
            if not dok:
                return False
            if assistent.dokument_fakten_frage(frage):
                return self._fakten_antwort(frage, dok)
            # "welches Diagramm ist das Kernergebnis?" ist eine Bildfrage mit Aspekt.
            if re.search(r"\b(?:diagramm|grafik|abbildung|bild|figur|plot|kurve)\w*", frage, re.I):
                if self._bild_antwort(frage, erzwinge=dok, aspekt=a.get("aspekt") or ""):
                    return True
            # "Worum geht es?" traegt keine Inhaltswoerter - dann ist die
            # Zusammenfassung die richtige Antwort, nicht "keine Seite gefunden".
            if not fadenfrage.suchwoerter(frage_um, normnummern=False) \
                    and not fadenfrage.suchwoerter(frage, normnummern=False):
                return self._zusammenfassung(frage, erzwinge=dok)
            return self._faden_antwort(frage_um, dok)
        # bestand, rueckmeldung, anlage, gesamtbestand: die bestehenden Wege nach `art`
        return False

    def _rolle_festlegen(self, slug, fach, nutzer, besonderes, modus=None, glaetten=True):
        """Rolle schreiben (Vorlage, optional vom Modell geglaettet), Prompt und
        Modus einspielen. Rueckgabe (text, eingespielt, geglaettet)."""
        name = _ordnername(slug)
        text = rolle.vorlage(fach, nutzer, besonderes, slug=name)
        konf = _bereich_konf(slug)
        konf["rolle"] = {"fach": fach or "", "nutzer": nutzer or "", "besonderes": besonderes or "", "modus": modus or konf.get("rolle", {}).get("modus", "")}
        _bereich_konf_schreiben(slug, konf)
        _rolle_schreiben(slug, text)
        eingespielt = _rolle_einspielen(slug, erzwingen=True)
        if modus in rolle.MODI and API_SCHLUESSEL:
            try:
                _api("POST", "/api/v1/workspace/%s/update" % slug, {"chatMode": modus}, timeout=30)
                _MODUS_JE_BEREICH[slug] = (modus, time.time())
            except Exception as e:
                print("[Rolle] Modus '%s' fuer '%s' nicht gesetzt: %s" % (modus, slug, str(e)[:80]), file=sys.stderr, flush=True)
        # 2) DANN: das Modell den Regelteil formulieren lassen und nachziehen
        geglaettet = False
        if glaetten and ROLLE_GLAETTEN:
            try:
                antwort = self._modell_fragen(rolle.glaett_auftrag(fach, nutzer, besonderes), zeitgrenze=120,
                                              heilen=False)
                if rolle.geglaettet_brauchbar(antwort, fach, nutzer):
                    text = rolle.vorlage_mit_glaettung(fach, nutzer, besonderes, antwort, slug=name)
                    _rolle_schreiben(slug, text)
                    eingespielt = _rolle_einspielen(slug, erzwingen=True) or eingespielt
                    geglaettet = True
            except Exception as e:
                print("[Rolle] Glaetten nicht moeglich (%s) - Vorlage bleibt" % str(e)[:80], file=sys.stderr, flush=True)
        return text, eingespielt, geglaettet

    def _rolle_route(self):
        """POST /rolle  {slug, fach, nutzer, besonderes, modus} - vom Formular
        'Neuer Arbeitsbereich' (Skript in der Oberflaeche). Nur Einsichtsrecht."""
        if not darf_sehen(self.headers):
            print("[Rolle] /rolle abgewiesen: nicht angemeldet", file=sys.stderr, flush=True)
            self._json({"ok": False, "fehler": "Nicht angemeldet. Bitte neu anmelden und noch einmal versuchen."}, code=401)
            return
        konto = pruefprotokoll.pseudonym(pruefprotokoll.konto_aus(self.headers))
        if not _darf_rolle_setzen(self.headers):
            print("[Rolle] /rolle abgewiesen: Konto %s ohne Einsichtsrecht (Authorization %s)" % (
                konto, "vorhanden" if self.headers.get("Authorization") else "FEHLT"), file=sys.stderr, flush=True)
            self._json({"ok": False, "fehler": "Die Rolle eines Arbeitsbereichs setzen nur Betreiber oder Admin."}, code=403)
            return
        try:
            leib = json.loads(self._koerper() or b"{}") or {}
        except Exception:
            leib = {}
        slug = re.sub(r"[^A-Za-z0-9_-]", "", str(leib.get("slug") or ""))[:80]
        if not slug or not bereich_sichtbar("/api/workspace/%s" % slug, self.headers):
            self._json({"ok": False, "fehler": "Diesen Arbeitsbereich gibt es nicht, oder dein Konto sieht ihn nicht."}, code=404)
            return
        fach, nutzer, bes = (str(leib.get(k) or "").strip()[:300] for k in ("fach", "nutzer", "besonderes"))
        modus = str(leib.get("modus") or "").strip().lower() or None
        if not (fach or nutzer or bes):
            if modus in rolle.MODI:
                try:
                    _api("POST", "/api/v1/workspace/%s/update" % slug, {"chatMode": modus}, timeout=30)
                except Exception:
                    pass
            self._json({"ok": True, "rolle": "", "hinweis": "Keine Angaben gemacht – der Arbeitsbereich arbeitet ohne eigene Rolle."})
            return
        bereich_ordner_anlegen(slug)
        text, eingespielt, geglaettet = self._rolle_festlegen(slug, fach, nutzer, bes, modus=modus)
        print("[Rolle] '%s' per Formular gesetzt von %s (%s)" % (slug, konto, "geglaettet" if geglaettet else "Vorlage"),
              file=sys.stderr, flush=True)
        self._json({"ok": True, "rolle": text, "eingespielt": eingespielt, "geglaettet": geglaettet,
                    "datei": "dokumente/%s/%s" % (_ordnername(slug), rolle.DATEI)})

    def _rolle_antwort(self, frage):
        """Einrichtungsdialog fuer die Rolle des Bereichs - nur fuer Konten mit
        Einsichtsrecht (dieselbe Regel wie /kpi), weil die Rolle fuer ALLE im
        Bereich gilt. True = erledigt."""
        gespraech_k = GESPRAECHE.kennung(self.path, self.headers)
        offen = GESPRAECHE.notiz(gespraech_k, "rolle")
        wunsch = rolle.ist_wunsch(frage)
        if not wunsch and not offen:
            return False
        m = re.match(r"^/api/(?:v1/)?workspace/([^/]+)", self.path or "")
        slug = m.group(1) if m else None
        if not slug or not bereich_sichtbar(self.path, self.headers):
            return False
        konto = pruefprotokoll.pseudonym(pruefprotokoll.konto_aus(self.headers))
        if not _darf_rolle_setzen(self.headers):
            if wunsch:
                self._direkt_senden("meta", frage, "Die Rolle eines Arbeitsbereichs richten nur Betreiber oder Admin "
                                    "ein, weil sie für alle gilt, die hier fragen.")
                return True
            return False
        if wunsch and not offen:
            zustand, text, _ = rolle.schritt(None, "")
            vorhanden = _rolle_lesen(slug)
            if rolle.ist_eingerichtet(vorhanden):
                text = ("Für diesen Arbeitsbereich ist schon eine Rolle hinterlegt (`dokumente/%s/prompt.md`). "
                        "Ich frage die drei Punkte neu ab, danach ersetzt die neue Rolle die alte.\n\n"
                        % _ordnername(slug)) + text
            GESPRAECHE.notiz_setzen(gespraech_k, "rolle", zustand)
            self._direkt_senden("rolle", frage, text)
            return True
        zustand, text, fertig = rolle.schritt(offen, frage)
        if fertig is None:
            GESPRAECHE.notiz_setzen(gespraech_k, "rolle", zustand)
            self._direkt_senden("rolle", frage, text)
            return True
        GESPRAECHE.notiz_setzen(gespraech_k, "rolle", None)
        try:
            neu, eingespielt, _g = self._rolle_festlegen(slug, fertig.get("fach"), fertig.get("nutzer"), fertig.get("besonderes"))
        except Exception as e:
            print("[Rolle] nicht gespeichert: %s" % e, file=sys.stderr, flush=True)
            self._direkt_senden("rolle", frage, "Die Rolle ließ sich nicht speichern. Die Angaben sind "
                                "verworfen – sag noch einmal „Rolle einrichten“.")
            return True
        print("[Rolle] '%s' eingerichtet von %s" % (slug, konto), file=sys.stderr, flush=True)
        text = ("**Rolle gespeichert** in `dokumente/%s/prompt.md`. Sie gilt für alle Fragen in diesem "
                "Arbeitsbereich%s. Zum Ändern die Datei bearbeiten oder noch einmal "
                "„Rolle einrichten“ sagen.\n\n---\n\n%s" % (
                    _ordnername(slug), "" if eingespielt else ", vollständig wirksam spätestens in 5 Minuten", neu))
        self._direkt_senden("rolle", frage, text)
        return True

    _KATEGORIE_BEFEHL = re.compile(r"^\s*kategorie\s+(?:von|für|fuer)\s+(.+?)\s+(?:ist|=|:)\s+(.+?)\s*[.!]?\s*$", re.I)

    def _kategorie_antwort(self, frage):
        """'Kategorie von DVS 2290 Werkzeugliste ist Handbuch/Anleitung' - von Hand,
        bleibt gegen jede Neuberechnung bestehen. Nur Betreiber/Admin."""
        m = self._KATEGORIE_BEFEHL.match(frage or "")
        if not m:
            return False
        if not _darf_rolle_setzen(self.headers):
            self._direkt_senden("meta", frage, "Kategorien setzen nur Betreiber oder Admin.")
            return True
        namen = namen_der_anfrage(self.path, self.headers)
        dok, kand = assistent.dokument_gemeint(m.group(1), namen)
        slug = (re.match(r"^/api/(?:v1/)?workspace/([^/]+)", self.path or "") or [None, None])[1] \
            if re.match(r"^/api/(?:v1/)?workspace/([^/]+)", self.path or "") else None
        wurzel = os.path.join(EINGANG_ORDNER, _ordnername(slug)) if slug else None
        erlaubt = kategorie.namen(wurzel)
        ziel = next((k for k in erlaubt if k.lower() == m.group(2).strip().lower()), None)
        if not dok:
            self._direkt_senden("meta", frage, "Welches Dokument? %s" % (
                ("Mehrere passen: " + "; ".join(assistent._titel_saubern(k) for k in kand[:5])) if kand else "Schreib die Kennung wie in der Dokumentliste, z. B. „Kategorie von <Kennung> ist <Kategorie>“."))
            return True
        if not ziel:
            self._direkt_senden("meta", frage, "„%s“ ist keine Kategorie dieses Bereichs. Möglich: %s — die Liste steht in `dokumente/%s/kategorien.txt`."
                                % (m.group(2).strip(), ", ".join(erlaubt), _ordnername(slug) if slug else "<bereich>"))
            return True
        try:
            import bestand as _bst
            _bst.kategorie_setzen(assistent._titel_saubern(dok), ziel)
        except Exception as e:
            print("[Kategorie] nicht gespeichert: %s" % e, file=sys.stderr, flush=True)
            self._direkt_senden("meta", frage, "Die Kategorie ist nicht gespeichert. Versuch es bitte noch einmal.")
            return True
        print("[Kategorie] %s -> %s (von Hand)" % (dok, ziel), file=sys.stderr, flush=True)
        self._direkt_senden("meta", frage, "Gespeichert: **%s** ist ab jetzt **%s**. Von Hand gesetzt, das bleibt auch bei der automatischen Einordnung so." % (assistent._titel_saubern(dok), ziel), dok=dok)
        return True

    def _bestand_vorab(self, frage):
        if assistent.ist_beschwerde(frage):
            return False
        # "Welche Auftraege hatten wir fuer <Kunde>?" - nur mit einem Kunden-Titel im Bereich.
        if assistent.kunde_der_auftragsfrage(frage, namen_der_anfrage(self.path, self.headers)):
            return bool(self._bestandsauskunft(frage))
        k = GESPRAECHE.kennung(self.path, self.headers)
        fragen = [f for f, _a, _ant in GESPRAECHE.verlauf_kurz(k, 3) if f]
        vor = fragen[-1] if fragen else None
        if assistent.ist_bestand_kurzwunsch(frage) or (
                assistent.ist_ganze_liste(frage) and vor
                and (GESPRAECHE.letzte_art(k) == "bestand" or assistent.ist_bestandsfrage_unscharf(vor))):
            # Nach einer gefilterten Bestandsliste meint der kurze Wunsch diese Liste, sonst die Uebersicht.
            if vor and not assistent.will_ganzen_bestand(frage) \
                    and not assistent.ist_bestand_kurzwunsch(vor) and assistent.hat_bestandsfilter(vor) \
                    and (GESPRAECHE.letzte_art(k) == "bestand" or assistent.ist_bestandsfrage_unscharf(vor)):
                if self._bestandsauskunft(vor, vorher=fragen[-2] if len(fragen) > 1 else None):
                    return True
            return bool(self._bestandsauskunft(frage))
        _art_oder_kat = False
        try:
            import bestand as _bst, kategorie as _katm
            _art_oder_kat = bool(_bst.gefragte_art(frage)[0] or _katm.gefragte(frage)[0])
        except Exception:
            pass
        if GESPRAECHE.letzte_art(k) == "bestand" and assistent.ist_bestand_verfeinerung(frage) \
                and not assistent.ist_inhaltsfrage(frage) \
                and (_art_oder_kat or assistent.ist_themen_anschluss(frage)
                     or not assistent.dokument_gemeint(frage, namen_der_anfrage(self.path, self.headers))[0]):
            if self._bestandsauskunft(frage, vorher=GESPRAECHE.letzte_frage(k)):
                return True
        # Formwunsch ("als Katalogliste meinte ich", "als Tabelle"): die VORIGE
        # Frage noch einmal, diesmal ueber den Katalog.
        if assistent.ist_listenwunsch(frage):
            fragen = [f for f, _a, _ant in GESPRAECHE.verlauf_kurz(k, 3) if f]
            if fragen:
                vor = fragen[-2] if len(fragen) > 1 else None
                if self._bestandsauskunft(fragen[-1], vorher=vor):
                    return True
        thema = GESPRAECHE.notiz(k, "bestand_thema")
        if thema and assistent.ist_bestand_zweifel(frage):
            if not bereich_sichtbar(self.path, self.headers):
                self._bereich_abweisen()
                return True
            namen = namen_der_anfrage(self.path, self.headers)
            text = assistent.themen_gegenpruefung(thema, namen, bereich=True)
            rest = assistent.ohne_zweifel(frage)
            if rest and assistent.ist_bestandsfrage_unscharf(rest):
                liste = assistent.bestandsauskunft(rest, namen, bereich=True, zusatz=self._bestand_zusatz(namen))
                if liste:
                    text += "\n\n---\n\n" + liste
            self._direkt_senden("bestand", frage, text + _katalog_zeile())
            return True
        if not assistent.ist_bestandsfrage_unscharf(frage):
            return False
        # Nennt die Frage ein bestimmtes Dokument oder einen Verfasser und
        # verlangt keine Liste, ist es eine Frage AN das Dokument - Stufe 2.
        try:
            if assistent.dokument_gemeint(frage, namen_der_anfrage(self.path, self.headers))[0] \
                    and not assistent._LISTENFRAGE.match(frage or ""):
                return False
        except Exception:
            pass
        return bool(self._bestandsauskunft(frage))

    def _offene_frage(self, frage):
        """"mach weiter", "nochmal" nach einer ausgefallenen Antwort: die
        offene Frage dieses Fadens, sonst None."""
        if not assistent.ist_fortsetzung(frage):
            return None
        offen = GESPRAECHE.offene_frage(GESPRAECHE.kennung(self.path, self.headers))
        if offen:
            print("[Faden] Fortsetzung: offene Frage neu gestellt", file=sys.stderr, flush=True)
        return offen

    def _faden_raus(self, frage):
        """'Tu das Dokument raus' - Faden-Dokument vergessen; der Rest der Frage laeuft weiter."""
        if not assistent.ist_faden_raus(frage):
            return None
        k = GESPRAECHE.kennung(self.path, self.headers)
        alt = GESPRAECHE.letztes_dokument(k)
        GESPRAECHE.dokument_vergessen(k)
        return alt

    def _vergleich_vorab(self, frage):
        if not assistent._VERGLEICH.search(frage or ""):
            return False
        namen = namen_der_anfrage(self.path, self.headers)
        v = assistent.vergleichs_dokumente(frage, namen)
        if not v:
            return False
        a, b = v[0], v[1]
        aspekt = v[2] if len(v) > 2 else ""
        return bool(self._vergleich_antwort(frage, a, b, aspekt or ""))

    @staticmethod
    def _will_zusammenfassung(frage):
        return bool(assistent._ZUSAMMENFASSUNG.search(frage or "") or re.search(
            r"\b(?:komplett|vollst(?:ä|ae)ndig|ganz(?:es)?)\b.{0,40}\b(?:les|zusammenfass)|\bkernaussage|\bzusammenfass", frage or "", re.I))

    @staticmethod
    def _mehrfachauftrag(frage):
        f = (frage or "").lower()
        absichten = sum(1 for m in (r"zusammenfass|kernaussage|worum geht", r"bild|abbildung|grafik|diagramm", r"vergleich",
                                    r"wie viele|anzahl", r"liste|tabelle", r"zitat|beleg|fundstelle|auf seite") if re.search(m, f))
        return absichten >= 2 or bool(re.search(r"\b(?:und (?:dann|danach|anschließend|anschliessend|außerdem|zeig)|anschließend|anschliessend|danach)\b", f))

    def _fundstellen_vorab(self, frage):
        """'Wo steht das?' -> die Belege der letzten Antwort, ohne Modell."""
        if not assistent.ist_fundstellenfrage(frage):
            return False
        k = GESPRAECHE.kennung(self.path, self.headers)
        _letzte = GESPRAECHE.letzte_antwort(k)
        st = assistent.bestaetigte_fundstellen(_letzte)
        if st:
            zeilen = ["Die letzte Antwort stützt sich auf diese Stellen:", ""]
            # Hoechstens 12 Stellen (wie bisher) - eine laengere Liste liest im Chat niemand.
            for kz, seite, link in st[:12]:
                zeilen.append("- [%sS. %d](%s)" % (("%s, " % kz) if kz else "", seite, link))
            zeilen.append("")
            zeilen.append("Klick auf eine Stelle öffnet die Seite im Original.")
            text = "\n".join(zeilen)
            _leg = "\n".join(z for z in (_letzte or "").split("\n") if z.startswith("[ki4ki-kurz-"))
            text = fadenfrage.legende_anhaengen(text, _leg)
        else:
            text = ("Die letzte Antwort hat keine bestätigte Fundstelle. "
                    "Stell die Fachfrage noch einmal, dann suche ich die Stellen.")
        self._direkt_senden("meta", frage, text)
        return True

    def _dokument_rueckfrage(self, frage):
        namen = namen_der_anfrage(self.path, self.headers)
        kz, kand = assistent.kennung_kandidaten(frage, namen)
        if not kz:
            kz, kand = assistent.ausgabe_fehlt(frage, namen)
        if not kz or len(kand) < 2 or len(kand) > 6:
            return False
        if assistent.ist_bestandsfrage_unscharf(frage) and not assistent.ist_inhaltsfrage(frage):
            return False                  # Listenfrage: die zeigt ohnehin alle
        if assistent.dokument_gemeint(frage, namen)[0] or assistent.nur_kopien(frage, kand):
            return False
        zeilen = ["Zu **%s** liegen hier %d Dokumente – welches meinst du?" % (kz, len(kand)), ""]
        for i, n in enumerate(sorted(kand)):
            zeilen.append("%d. %s" % (i + 1, assistent.dokument_zeile(n)))
        zeilen.append("")
        zeilen.append("Nenn die Nummer oder den Verfasser, dann lese ich dort nach.")
        GESPRAECHE.notiz_setzen(GESPRAECHE.kennung(self.path, self.headers), "rueckfrage",
                                {"frage": frage, "kandidaten": sorted(kand)})
        self._direkt_senden("rueckfrage", frage, "\n".join(zeilen))
        return True

    def _rueckfrage_wahl(self, frage):
        """Antwort auf die Dokument-Rueckfrage ("2", "die zweite", "DVS 2290 Werkzeugliste"):
        Dokument setzen und die urspruengliche Frage dort beantworten."""
        k = GESPRAECHE.kennung(self.path, self.headers)
        offen = GESPRAECHE.notiz(k, "rueckfrage")
        if not isinstance(offen, dict) or not offen.get("kandidaten"):
            return False
        f = (frage or "").strip().lower()
        kand = offen["kandidaten"]
        wahl = None
        m = re.match(r"^\s*(?:die\s+|das\s+|nummer\s+|nr\.?\s*)?(\d{1,2})\b\.?\s*$", f)
        if m and 1 <= int(m.group(1)) <= len(kand):
            wahl = kand[int(m.group(1)) - 1]
        else:
            worte = {"erste": 1, "ersten": 1, "zweite": 2, "zweiten": 2, "dritte": 3, "dritten": 3, "vierte": 4, "vierten": 4,
                     "fünfte": 5, "fuenfte": 5, "sechste": 6}
            for w, i in worte.items():
                if re.search(r"\b" + w + r"\b", f) and i <= len(kand):
                    wahl = kand[i - 1]
                    break
            if not wahl and len(f) <= 80:
                treffer = [n for n in kand if assistent._flach(assistent._titel_saubern(n)) in assistent._flach(f)
                           or assistent._flach(f) in assistent._flach(assistent._titel_saubern(n))]
                if len(treffer) == 1:
                    wahl = treffer[0]
            if not wahl and len(f) <= 80:
                # Die Rueckfrage bietet den Verfasser an - er muss also auch greifen.
                try:
                    import bestand as _bst
                    # Nur ganze Namenswoerter zaehlen, akademische Titel nicht.
                    _ww = {assistent._flach(w) for w in re.findall(r"\w+", f)}
                    treffer = [n for n in kand if any(
                        len(w) >= 4 and assistent._flach(w) in _ww
                        and assistent._flach(w) not in _AKADEMISCHE_TITEL
                        for w in re.findall(r"\w+", (_bst.angaben(n) or {}).get("verfasser") or ""))]
                except Exception:
                    traceback.print_exc(file=sys.stderr)
                    treffer = []
                if len(treffer) == 1:
                    wahl = treffer[0]
        if not wahl:
            return False
        GESPRAECHE.notiz_setzen(k, "rueckfrage", None)
        GESPRAECHE.merken(k, frage, "wahl", [{"title": wahl}])
        _titel = assistent._titel_saubern(wahl)
        urspruenglich = "%s (gemeint ist das Dokument %s)" % ((offen.get("frage") or frage).rstrip(" ?"), _titel)
        print("[Rueckfrage] Wahl -> %s" % _titel, file=sys.stderr, flush=True)
        if gespraechsmodus.AN and self._gespraech_antwort(urspruenglich):
            return True
        return bool(self._faden_antwort(urspruenglich, wahl))

    def _fakten_vorab(self, frage):
        if frist.AN and gespraechsmodus.AN:
            try:
                with pdfstelle.lesegrenze(lambda: 0.0):
                    return self._fakten_vorab_innen(frage)
            except pdfstelle.Zeitablauf:
                return False
        return self._fakten_vorab_innen(frage)

    def _fakten_vorab_innen(self, frage):
        k = GESPRAECHE.kennung(self.path, self.headers)
        if not assistent.dokument_fakten_frage(frage):
            if GESPRAECHE.letzte_art(k) == "fakten" and re.match(r"^\s*(?:und|aber|auch)\b", frage or "", re.I) \
                    and len((frage or "").split()) <= 8:
                namen = namen_der_anfrage(self.path, self.headers)
                dok = assistent.dokument_gemeint(frage, namen)[0]
                vor = GESPRAECHE.letzte_frage(k)
                if dok and vor and assistent.dokument_fakten_frage(vor) and self._dok_im_bereich(dok):
                    return bool(self._fakten_antwort(vor, dok))
            return False
        if self._mehrfachauftrag(frage):
            return False
        namen = namen_der_anfrage(self.path, self.headers)
        dok = assistent.dokument_gemeint(frage, namen)[0] or GESPRAECHE.letztes_dokument(GESPRAECHE.kennung(self.path, self.headers))
        if not dok or not self._dok_im_bereich(dok):
            return False
        return bool(self._fakten_antwort(frage, dok))

    def _dok_im_bereich(self, dok):
        if not dok:
            return False
        def _f(x):
            return _flach_stamm(re.sub(r"\.(md|pdf|docx?|xlsx?)$", "", str(x or ""), flags=re.I).strip().lower())
        ziel = _f(dok)
        return any(_f(n) == ziel for n in namen_der_anfrage(self.path, self.headers))

    def _bild_vorab(self, frage):
        """'Zeig mir Bild 2.1' mit Faden-Dokument -> direkt das Bild (kein Modell)."""
        if frist.AN and gespraechsmodus.AN:
            try:
                with pdfstelle.lesegrenze(lambda: 0.0):
                    return self._bild_vorab_innen(frage)
            except pdfstelle.Zeitablauf:
                return False
        return self._bild_vorab_innen(frage)

    def _bild_vorab_innen(self, frage):
        m = re.match(r"^\s*(?:ok\s+|okay\s+|dann\s+|ja\s+|gut\s+)*zeig\w*\s+(?:mir\s+)?(?:mal\s+|bitte\s+)*(?:das\s+|die\s+)?(?:bild|abbildung|abb\.?|grafik|diagramm)\s*(\d{1,2}[.\-]\d{1,3})\b",
                     frage or "", re.I)
        if not m and len((frage or "").split()) <= 8:
            # "Danke und jetzt Bild 1.1?" / "und 4.4?" nach einem Bild
            m = re.search(r"\b(?:bild|abbildung|abb\.?|grafik|diagramm)\s*(\d{1,2}[.\-]\d{1,3})\b", frage or "", re.I)
            _k = GESPRAECHE.kennung(self.path, self.headers)
            if not m and (GESPRAECHE.letzte_art(_k) == "bild"
                          or "| Bild | Seite |" in GESPRAECHE.letzte_antwort(_k)
                          or "Welche Abbildung" in GESPRAECHE.letzte_antwort(_k)):
                m = re.search(r"(?<![\d.])(\d{1,2}[.\-]\d{1,3})(?![\d.])", frage or "")
        if not m:
            return False
        k = GESPRAECHE.kennung(self.path, self.headers)
        dok = GESPRAECHE.letztes_dokument(k)
        if not dok or not self._dok_im_bereich(dok):
            return False
        nummer = m.group(1).replace("-", ".")
        liste = self._abbildungen_liste(dok)
        for n, s, u in liste:
            if n == nummer:
                text = self._bild_block(dok, n, s, u) + "\n\n*Klick auf Bild oder Seite öffnet das Original.*"
                self._direkt_senden("bild", frage, text, dok=dok)
                return True
        if liste:
            self._direkt_senden("bild", frage, "Bild %s gibt es in %s nicht. Vorhanden: %s%s" % (
                nummer, assistent._titel_saubern(dok), ", ".join(n for n, _, _ in liste[:30]),
                " …" if len(liste) > 30 else ""), dok=dok)
            return True
        return False

    def _json_ueber_gespraech(self, frage):
        if not bereich_sichtbar(self.path, self.headers):
            self._bereich_abweisen()
            return True
        self._sammeln = []
        self._abweisung_gesendet = False
        try:
            # Belegt: der Wartetext ist schon gesammelt, kein Weg laeuft.
            belegt = getroffen = not self._sperre_nehmen(frage)
            for hook in (self._rueckfrage_wahl, self._rolle_antwort, self._kategorie_antwort, self._leerer_bereich, self._fundstellen_vorab, self._pruefung_antwort,
                         self._vergleich_vorab, self._bild_vorab, self._fakten_vorab, self._dokument_rueckfrage, self._bestand_vorab,
                         (self._gespraech_antwort if gespraechsmodus.AN else None)):
                if getroffen:
                    break
                if hook is None:
                    continue
                try:
                    if hook(frage):
                        getroffen = True
                        break
                except Exception:
                    traceback.print_exc(file=sys.stderr)
                self._takt(hook.__name__.lstrip("_"))
            if not getroffen:
                return False
            if self._abweisung_gesendet:
                return True       # die Absage ist schon raus - keine zweite Antwort
            stuecke = self._sammeln
        finally:
            self._sammeln = None
        text = "".join(str(s.get("textResponse") or "") for s in stuecke
                       if isinstance(s, dict) and s.get("type") in ("textResponseChunk", "textResponse"))
        quellen = []
        for s in stuecke:
            for q in (s.get("sources") or []) if isinstance(s, dict) else []:
                if q not in quellen:
                    quellen.append(q)
        antwort = {"id": "gespraech", "type": "textResponse", "textResponse": text,
                   "sources": quellen, "close": True, "error": None}
        if belegt:
            antwort["busy"] = True       # maschinenlesbar: die Frage wurde nicht bearbeitet, Status bleibt 200
        daten = json.dumps(antwort, ensure_ascii=False).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(daten)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(daten)
        except (BrokenPipeError, ConnectionError, OSError):
            pass
        return True

    def _leerer_bereich(self, frage):
        """Bereich ohne Dokumente: kein Stufe-1/2-Durchlauf."""
        m = re.match(r"^/api/(?:v1/)?workspace/([^/]+)", self.path or "")
        if not m:
            return False
        slug = m.group(1)
        namen = titel_im_bereich(self.path, self.headers)
        if namen == [] and zugang_grund(self.path, self.headers) == "anmeldung":
            self._bereich_abweisen()
            return True
        if namen is None or namen:
            return False                  # unbekannt oder gefuellt: normaler Weg
        if _bereich_modus(slug) != "chat":
            self._direkt_senden("meta", frage,
                "Dieser Bereich enthält noch keine Dokumente. Dateien über den Hochladen-Button "
                "oder nach `dokumente/%s/input/` legen — die Aufnahme startet von selbst. "
                "Soll der Bereich ohne Dokumente nur mit dem Sprachmodell antworten, in den "
                "Chat-Einstellungen den Modus auf „Chat“ stellen." % _ordnername(slug))
            return True
        rollen_text = ""
        try:
            rollen_text = rolle.fuer_prompt(_rolle_lesen(slug)) or ""
        except Exception:
            pass
        auftrag = ("Du bist der Assistent des Bereichs „%s“. In diesem Bereich liegen keine Dokumente. "
                   "Antworte aus deinem Allgemeinwissen: auf Deutsch, knapp, sachlich, ohne Quellen oder "
                   "Fundstellen zu erfinden.%s\n\nFrage: %s"
                   % (slug, ("\n\nRolle dieses Bereichs:\n" + rollen_text) if rollen_text.strip() else "", frage))
        text = self._modell_fragen(auftrag, zeitgrenze=300, modell=modell_fuer_bereich(slug))
        if not text:
            return False
        text = "**%s**\n\n%s" % (fusszeile.ALLGEMEIN_KOPF, text.strip())
        self._direkt_senden("allgemein", frage, text)
        return True

    def _direkt_senden(self, art, frage, text, merk_art=None, dok=None, pruefungen=None):
        """Eine fertige Antwort senden, festhalten, merken. Wirft nie."""
        gespraech = GESPRAECHE.kennung(self.path, self.headers)
        if art == "pruefung" and dok and pruefungen is None:
            pruefungen = [{"urteil": "woertlich"}]        # Frage/Loesung woertlich aus dem Katalog
        self._festhalten(art, frage, text, quellen=[{"title": dok}] if dok else None, pruefungen=pruefungen)
        GESPRAECHE.merken(gespraech, frage, merk_art or art,
                          [{"title": dok}] if dok else [])
        self._sende_strom([
            {"uuid": _neue_marke(art), "type": "textResponseChunk",
             "textResponse": text, "sources": [], "close": False, "error": False},
        ], quellen=[_quelle_objekt(assistent._titel_saubern(dok))] if dok else [])

    def _vergleich_antwort(self, frage, dok_a, dok_b, aspekt):
        """Zwei Dokumente nebeneinander - Tabelle, jede Zelle mit Seite."""
        ka, kb = _pdf_schluessel(dok_a), _pdf_schluessel(dok_b)
        if not ka or not kb:
            return False
        if not (dokument_erlaubt(ka, self.headers) and dokument_erlaubt(kb, self.headers)):
            return False
        try:
            ka, sa = _sprungquelle(ka)
            kb, sb = _sprungquelle(kb)
        except Exception:
            return False
        if not ka or not kb or not sa or not sb:
            return False
        modus = "widerspruch" if assistent.ist_widerspruchsfrage(frage) else "vergleich"
        such = aspekt or ""
        na, _ = fadenfrage.seiten_waehlen(such, sa, hoechstens=4) if such else ([], [])
        nb, _ = fadenfrage.seiten_waehlen(such, sb, hoechstens=4) if such else ([], [])
        if not na:
            na = fadenfrage.uebersichtsseiten(sa)
        if not nb:
            nb = fadenfrage.uebersichtsseiten(sb)
        ta, tb = assistent._titel_saubern(dok_a), assistent._titel_saubern(dok_b)
        begonnen = time.time()
        self._strom_beginnen()
        stand = "vergleich-%d" % id(self)
        self._stand(stand, "Vergleiche *%s* (S. %s) mit *%s* (S. %s) – das dauert länger als eine gewöhnliche Frage …"
                    % (ta, ", ".join(map(str, na)), tb, ", ".join(map(str, nb))))
        try:
            roh = self._modell_fragen(
                fadenfrage.vergleichs_auftrag(frage, such, (ta, ta, na, sa), (tb, tb, nb, sb), modus=modus,
                                              vermerke={ta: _modell_vermerke(dok_a).strip(),
                                                        tb: _modell_vermerke(dok_b).strip()},
                                              regel_zusatz=gespraechsmodus.REGEL_VERMERKE_KURZ),
                zeitgrenze=600, denken=True)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            roh = ""
        self._stand_weg(stand)
        if not (roh or "").strip():
            # Ohne Antwort weder Fuss noch Weiter-Zeile.
            text = ("Der Vergleich ist nicht zustande gekommen, das Sprachmodell hat nicht geantwortet. "
                    "Stell die Frage bitte noch einmal.")
            ok = nein = 0
        else:
            _doks = {ta: (ka, sa), tb: (kb, sb)}
            text, _zahl = vergleich_belege_pruefen(gespraechsmodus.vermerke_entfernen(roh.strip()), _doks,
                                                   aufloesen=False)     # Vorfinal i
            _zitat_schlicht = []

            def _zitat_ungeprueft(kennung, seite):
                _zitat_schlicht.append(kennung)
                return _ungeprueft_klammer(kennung, seite)
            text, ok, nein = fadenfrage.verlinken_mehrfach(text, _doks, schlicht=_zitat_ungeprueft)
            if _zitat_schlicht:
                _zahl = dict(_zahl, ungeprueft=_zahl.get("ungeprueft", 0) + len(_zitat_schlicht))
            text = _ungeprueft_aufloesen(text)
            _tabelle = bool(re.search(r"^\s*\|.+\|\s*$", text, re.M))
            _zeile = _vergleich_fuss(_zahl, ok, nein, text)
            if _zeile:
                text += "\n\n*%s*" % _zeile
            text += "%s*Weiter: „Vergleiche die Methodik von %s und %s“%s*" % (
                "\n" if _zeile else "\n\n", ta, tb, " · „Exportiere das als CSV“" if _tabelle else "")
        text += _modell_zeile(self._modell_name_hier(), time.time() - begonnen)
        gespraech = GESPRAECHE.kennung(self.path, self.headers)
        self._festhalten("vergleich", frage, text)
        GESPRAECHE.merken(gespraech, frage, "vergleich", [{"title": dok_a}, {"title": dok_b}])
        _m = _neue_marke("vergleich")
        self._strom_stueck({"uuid": _m, "type": "textResponseChunk",
                            "textResponse": text, "sources": [], "close": True, "error": False})
        self._strom_stueck(self._abschluss_stueck(_m))
        self._strom_schliessen()
        print("[Vergleich] %s vs %s (%s), %d ok / %d nicht" % (dok_a, dok_b, modus, ok, nein),
              file=sys.stderr, flush=True)
        return True

    def _abkuerzung_antwort(self, frage, kurz, dok):
        schluessel = _pdf_schluessel(dok)
        if not schluessel or not dokument_erlaubt(schluessel, self.headers):
            return False
        try:
            seiten = _seitentexte_pdf(schluessel) or []
        except Exception:
            seiten = []
        if not seiten:
            return False
        titel = assistent._titel_saubern(dok)
        treffer = assistent.abkuerzung_aufloesen(kurz, seiten)
        dq = quote(str(schluessel), safe="")
        if treffer:
            zeilen = []
            gesehen = set()
            for s, lang, roh in treffer:
                if lang.lower() in gesehen:
                    continue
                gesehen.add(lang.lower())
                zeilen.append("- **%s** = %s — [S. %d](/stelle?dok=%s&seite=%d&zitat=%s)"
                              % (kurz, lang, s, dq, s, quote(roh[:200], safe="")))
            text = "So wird **%s** in **%s** eingeführt:\n\n%s" % (kurz, titel, "\n".join(zeilen))
            if len(gesehen) > 1:
                text += "\n\n*%s löst %s an verschiedenen Stellen unterschiedlich auf.*" % (titel, kurz)
        else:
            text = ("In **%s** finde ich keine Stelle, an der **%s** ausgeschrieben wird. "
                    "Vielleicht steht es im Abkürzungsverzeichnis („Zeig mir das Abkürzungsverzeichnis“), "
                    "oder es ist ein Fachbegriff („Was ist %s?“)."
                    % (titel, kurz, kurz))
        text += "\n\n📇 *Direkt aus dem Dokumenttext — ohne Sprachmodell.*"
        self._direkt_senden("abkuerzung", frage, text, merk_art="normal", dok=dok)
        print("[Abkuerzung] %s in %s: %d" % (kurz, dok, len(treffer)), file=sys.stderr, flush=True)
        return True

    def _export_antwort(self, frage, dok):
        was = assistent.export_frage(frage)
        gespraech = GESPRAECHE.kennung(self.path, self.headers)
        namen = namen_der_anfrage(self.path, self.headers)
        if was == "bibtex":
            ziel = [dok] if (dok and re.search(r"\b(?:diese|dieses|das|die|der)\s+(?:arbeit|dokument|dissertation)\b", frage, re.I)) else namen
            inhalt = assistent.bibtex_eintraege(ziel)
            if not inhalt:
                return False
            text = ("BibTeX für %d Dokument%s – markieren, kopieren und in Zotero, Citavi oder LaTeX einfügen:"
                    "\n\n```bibtex\n%s\n```" % (len(ziel), "" if len(ziel) == 1 else "e", inhalt))
        else:
            letzte = GESPRAECHE.letzte_antwort(gespraech)
            csv = assistent.tabelle_zu_csv(letzte)
            if csv:
                text = "Die letzte Tabelle als CSV (Semikolon-getrennt, Excel-tauglich):\n\n```csv\n%s\n```" % csv
            else:
                try:
                    import bestand as _b
                    zeilen = ["Kennung;Verfasser;Jahr;Titel"]
                    for n in sorted(namen):
                        ang = _b.angaben(n) or {}
                        zeilen.append(";".join('"%s"' % str(x).replace('"', '""') for x in
                                               (assistent._titel_saubern(n), ang.get("verfasser") or "", ang.get("jahr") or "", ang.get("titel") or "")))
                    text = ("Die letzte Antwort enthält keine Tabelle. Hier die Dokumentliste dieses "
                            "Arbeitsbereichs als CSV:\n\n```csv\n%s\n```" % "\n".join(zeilen))
                except Exception:
                    return False
        text += "\n\n📇 *Direkt zusammengestellt — ohne Sprachmodell. Datei-Download gibt es im Chat nicht; Text kopieren.*"
        self._direkt_senden("export", frage, text, merk_art="normal", dok=dok)
        print("[Export] %s" % was, file=sys.stderr, flush=True)
        return True

    def _fakten_zaehlen(self, dok, was):
        """(Seiten, Anzahl/Wert, Zusatz) fuer ein Dokument - oder None."""
        schluessel = _pdf_schluessel(dok)
        if not schluessel or not dokument_erlaubt(schluessel, self.headers):
            return None
        try:
            seiten = _seitentexte_pdf(schluessel) or []
        except pdfstelle.Zeitablauf:
            raise          # sonst "seiten: 0" als Tatsache (Spec 1.3)
        except Exception:
            seiten = []
        if was == "seiten":
            return len(seiten)
        if was == "abbildungen":
            return len(self._abbildungen_liste(dok))
        if was == "tabellen":
            muster = r"(?m)^\s*(?:Tabelle|Tab\.?|Table)\s*(\d{1,2}[.\-]\d{1,3})\b"
            nummern = set()
            for s in seiten:
                for m in re.finditer(muster, s or "", re.I):
                    nummern.add(m.group(1).replace("-", "."))
            return len(nummern)
        try:
            import bestand as _b
            ang = _b.angaben(dok) or {}
        except Exception:
            ang = {}
        return ang.get(was) or ""

    def _fakten_antwort(self, frage, dok):
        """Seiten, Abbildungen, Tabellen, Verfasser, Jahr, Titel - gezaehlt
        aus dem PDF-Text und dem Katalog, ohne Modell. dok=None: Tabelle
        ueber alle Dokumente des Bereichs (allgemeine Funktion, kein
        Sonderfall fuer ein bestimmtes Dokument)."""
        was = assistent.dokument_fakten_frage(frage)
        if not was:
            return False
        if dok:
            dok = assistent._titel_saubern(dok)      # Faden merkt "DS-25-001.md" - der Schluessel ist ohne Endung
        if dok is None:
            namen = namen_der_anfrage(self.path, self.headers)
            if not namen:
                return False
            spalte = {"seiten": "Seiten", "abbildungen": "Abbildungen (mit Unterschrift)",
                      "tabellen": "Tabellen", "verfasser": "Verfasser", "jahr": "Jahr",
                      "titel": "Titel"}[was]
            zeilen = []
            for n in sorted(namen)[:40]:
                w = self._fakten_zaehlen(n, was)
                zeilen.append("| %s | %s |" % (assistent._titel_saubern(n),
                                              "–" if w in (None, "") else w))
            text = ("**%s je Dokument**\n\n| Kennung | %s |\n|---|---|\n%s"
                    % (spalte, spalte, "\n".join(zeilen)))
            text += ("\n\n*%sDirekt aus PDF und Dokumentangaben – ohne Sprachmodell. Ein bestimmtes "
                     "Dokument: Kennung oder Verfasser nennen.*"
                     % (("Die ersten 40 von %d Dokumenten. " % len(namen)) if len(namen) > 40 else ""))
            gespraech = GESPRAECHE.kennung(self.path, self.headers)
            self._festhalten("fakten", frage, text)
            GESPRAECHE.merken(gespraech, frage, "bestand", [])
            self._sende_strom([
                {"uuid": _neue_marke("fakten"), "type": "textResponseChunk",
                 "textResponse": text, "sources": [], "close": False, "error": False},
                {"uuid": _neue_marke("fakten"), "type": "textResponseChunk",
                 "textResponse": "", "sources": [], "close": True, "error": False},
            ])
            print("[Fakten] %s fuer %d Dokumente" % (was, len(namen)), file=sys.stderr, flush=True)
            return True
        schluessel = _pdf_schluessel(dok)
        if not schluessel:
            print("[Fakten] kein PDF-Schluessel fuer %r" % dok, file=sys.stderr, flush=True)
            return False
        if not (dokument_erlaubt(schluessel, self.headers) or self._dok_im_bereich(dok)):
            print("[Fakten] %r nicht erlaubt" % dok, file=sys.stderr, flush=True)
            return False
        try:
            seiten = _seitentexte_pdf(schluessel) or []
        except Exception:
            seiten = []
        if not seiten:
            print("[Fakten] keine Seiten fuer %r" % dok, file=sys.stderr, flush=True)
            return False
        try:
            import bestand as _b
            ang = _b.angaben(dok) or {}
        except Exception:
            ang = {}
        titel = assistent._titel_saubern(dok)
        kopf = "**%s**" % assistent.dokument_zeile(dok)
        if was == "seiten":
            _n = 0
            try:
                _n = int(_seitenzahl_schnell(PDFS.get(schluessel) or "") or 0)
            except Exception:
                _n = 0
            text = "%s hat **%d Seiten** (gezählt im PDF)." % (kopf, _n or len(seiten))
        elif was in ("abbildungen", "tabellen"):
            wort = "Abbildung" if was == "abbildungen" else "Tabelle"
            muster = (r"(?m)^\s*(?:Bild|Abbildung|Abb\.?|Figure|Fig\.?)\s*(\d{1,2}[.\-]\d{1,3})\b"
                      if was == "abbildungen" else
                      r"(?m)^\s*(?:Tabelle|Tab\.?|Table)\s*(\d{1,2}[.\-]\d{1,3})\b")
            nummern = {}
            if was == "abbildungen":
                for n_, s_, _u in self._abbildungen_liste(dok):
                    nummern.setdefault(n_, s_)
            else:
                for i, s in enumerate(seiten, 1):
                    for m in re.finditer(muster, s or "", re.I):
                        nummern.setdefault(m.group(1).replace("-", "."), i)
            if nummern:
                sortiert = sorted(nummern.items(), key=lambda kv: [int(x) for x in kv[0].split(".")])
                erste, letzte = sortiert[0], sortiert[-1]
                if len(nummern) == 1:
                    text = ("%s enthält **eine nummerierte %s** (%s %s auf S. %d)."
                            % (kopf, wort, wort, erste[0], erste[1]))
                else:
                    text = ("%s enthält **%d nummerierte %sen** (%s %s auf S. %d bis %s %s auf S. %d)."
                            % (kopf, len(nummern), wort, wort, erste[0], erste[1], wort, letzte[0], letzte[1]))
                if was == "abbildungen":
                    text += " „Zeig mir Bild %s“ holt eine davon." % erste[0]
                text += "\n\n*Gezählt aus dem PDF-Text, %sen ohne Nummer fehlen.*" % wort
            else:
                # Der Satz sagt schon, was gezaehlt wurde - kein zweiter Hinweis.
                text = "%s: keine nummerierte %s im PDF-Text gefunden." % (kopf, wort)
        else:
            # verfasser, jahr oder titel. Nur die Kennung davor - die Dokumentzeile enthielte die Angabe schon.
            # Ohne hinterlegten Titel kein Dateiname als Ersatz.
            text = ("**%s** – %s: **%s**." % (titel, {"verfasser": "Verfasser", "jahr": "Jahr"}.get(was, "Titel"),
                                              ang.get(was if was in ("verfasser", "jahr") else "titel")
                                              or "nicht hinterlegt"))
        text += "\n\n*Direkt aus PDF und Dokumentangaben – ohne Sprachmodell.*"
        gespraech = GESPRAECHE.kennung(self.path, self.headers)
        self._festhalten("fakten", frage, text)
        GESPRAECHE.merken(gespraech, frage, "normal", [{"title": dok}])
        self._sende_strom([
            {"uuid": _neue_marke("fakten"), "type": "textResponseChunk",
             "textResponse": text, "sources": [], "close": False, "error": False},
            {"uuid": _neue_marke("fakten"), "type": "textResponseChunk",
             "textResponse": "", "sources": [], "close": True, "error": False},
        ])
        print("[Fakten] %s zu %r" % (was, dok), file=sys.stderr, flush=True)
        return True

    def _faden_antwort(self, frage, dok, vorspann=""):
        """Eine Frage NUR aus dem Faden-Dokument beantworten (fadenfrage.py).
        True = beantwortet (auch "steht nicht drin"). False = normaler Weg."""
        if not self._dok_im_bereich(dok):
            return False               # Faden-Dokument aus einem anderen Bereich
        schluessel = _pdf_schluessel(dok)
        if not schluessel or not dokument_erlaubt(schluessel, self.headers):
            return False
        try:
            seiten = _seitentexte_pdf(schluessel) or []
        except Exception:
            seiten = []
        if not seiten:
            return False
        gespraech = GESPRAECHE.kennung(self.path, self.headers)
        titel = assistent._titel_saubern(dok)
        begonnen = time.time()
        nummern, terme = fadenfrage.seiten_waehlen(frage, seiten)
        if not nummern:
            text = vorspann + fadenfrage.nichts_gefunden(titel, terme, frage)
            self._festhalten("faden", frage, text)
            GESPRAECHE.merken(gespraech, frage, "normal", [{"title": dok}])
            self._sende_strom([
                {"uuid": _neue_marke("faden"), "type": "textResponseChunk",
                 "textResponse": text, "sources": [], "close": False,
                 "error": False},
                {"uuid": _neue_marke("faden"), "type": "textResponseChunk",
                 "textResponse": "", "sources": [], "close": True,
                 "error": False},
            ])
            print("[Faden] nichts in %r" % dok,
                  file=sys.stderr, flush=True)
            return True
        self._strom_beginnen()
        stand = "faden-%d" % id(self)
        self._stand(stand, "Lese in *%s* die Seiten %s …"
                    % (titel, ", ".join(str(n) for n in nummern)))
        try:
            _modus = "kennwerte" if assistent.ist_kennwertfrage(frage) else "frage"
            roh = self._modell_fragen(
                fadenfrage.auftrag(frage, titel, nummern, seiten, modus=_modus, vermerke=_modell_vermerke(dok).strip(),
                                   regel_zusatz=gespraechsmodus.REGEL_VERMERKE_KURZ),
                zeitgrenze=300, denken=(_modus == "kennwerte"))
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            roh = ""
        self._stand_weg(stand)
        _fehlt = not (roh or "").strip()
        if _fehlt:
            text = vorspann + ("Die Antwort aus **%s** ist nicht zustande "
                               "gekommen, das Sprachmodell hat nicht geantwortet. "
                               "Stell die Frage bitte noch einmal." % titel)
            ok = nein = 0
        else:
            text, ok, nein = fadenfrage.verlinken(gespraechsmodus.vermerke_entfernen(roh.strip()), schluessel,
                                                  seiten, nummern)
            text = vorspann + text
        _schritte = len(GESPRAECHE.verlauf_kurz(gespraech, 10))
        # Unter einer Fehlermeldung keine Zeile - es gibt keine Antwort.
        if not _fehlt:
            _seiten_ohne = len(re.findall(r"\[S\. \d{1,4}\]\(/stelle\?(?![^)\s]*&zitat=)[^)\s]*\)", text))
            _seiten_ohne += len(re.findall(r"(?<!\[)\(\s*S\.?\s*\d{1,4}\s*\)", text))
            _zeile = fusszeile.belegzeile(ok, ok + nein + _seiten_ohne, ungeprueft=_seiten_ohne,
                                          fehlanzeige=gespraechsmodus.enthaelt_fehlanzeige(text))
            if _zeile:
                text += "\n\n*%s*" % _zeile
            if _schritte < 2:
                text += ("\n" if _zeile else "\n\n") + assistent.naechste_schritte("faden", dok)
        self._festhalten("faden", frage, text)
        GESPRAECHE.merken(gespraech, frage, "normal", [{"title": dok}])
        self._strom_stueck(
            {"uuid": _neue_marke("faden"), "type": "textResponseChunk",
             "textResponse": text, "sources": [], "close": True,
             "error": False})
        self._strom_schliessen()
        print("[Faden] aus %r, Seiten %s, Zitate %d ok / %d nicht"
              % (dok, nummern, ok, nein), file=sys.stderr, flush=True)
        return True

    def _bildmodell_beschreibung(self, dok, nummer, seite):
        """Die gerahmte Beschreibung des Bildmodells zu Abbildung `nummer` auf
        Seite `seite` (fadenfrage.bildbeschreibung_zu) - oder None. Wirft nie."""
        try:
            s = bestandsschluessel(dok)
            d = BESTAND.hol(s) if (s and BESTAND is not None) else None
            text = getattr(d, "text_mit_beschreibungen", "") if d else ""
            return fadenfrage.bildbeschreibung_zu(text, nummer, seite)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return None

    def _bildmodell_seiten(self, dok):
        """{seite: [(bild, beschreibung)]} aus den Rahmen im Bestandstext. Wirft nie."""
        try:
            s = bestandsschluessel(dok)
            d = BESTAND.hol(s) if (s and BESTAND is not None) else None
            return fadenfrage.bildbeschreibungen_je_seite(getattr(d, "text_mit_beschreibungen", "") if d else "")
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return {}

    def _vorige_zeigeseite(self, gespraech_k, namen, frage):
        vorher = GESPRAECHE.verlauf_kurz(gespraech_k, 1)
        text = vorher[-1][2] if vorher else ""
        if not text or assistent._GEKUERZT.search(text):
            return None
        thema = gespraechsmodus.zeige_inhaltswoerter(frage)
        seiten = []
        for zeile in text.split("\n"):
            for satz in gespraechsmodus._saetze(zeile):
                g = fadenfrage.gefaltet(satz)
                if not all(fadenfrage.anzahl(g, w) for w in thema):
                    continue
                for name, s in gespraechsmodus.zitierte_seiten(satz):
                    dok = _dok_aufloesen(name, namen)
                    ziel = (dok, s) if dok and self._dok_im_bereich(dok) else (name, None)   # unbekannt zaehlt mit
                    if ziel not in seiten:
                        seiten.append(ziel)
        if len(seiten) == 1:
            return seiten[0] if seiten[0][1] else None
        if not seiten or any(s is None for _d, s in seiten) or not _DIAGRAMMWORT.search(frage or ""):
            return None
        mit = [(d, s) for d, s in seiten
               if any(_DIAGRAMMWORT.search(b or "") for _n, b in self._bildmodell_seiten(d).get(s, []))]
        return mit[0] if len(mit) == 1 else None

    def _bilder_ohne_unterschrift(self, dok, liste, je=None):
        """[(seite, anzahl)] - gerahmte Bilder auf Seiten ohne nummerierte
        Abbildung. Seiten mit Bildunterschrift stehen schon in der Liste."""
        je = self._bildmodell_seiten(dok) if je is None else je
        mit = {s for _n, s, _u in liste or []}
        return [(s, len(b)) for s, b in sorted(je.items()) if s not in mit]

    def _aus_bildbeschreibung(self, dok, seite, satz, zustand):
        """Deckt sich die Aussage mit der Bildbeschreibung, die dieser Zug zu Seite `seite` von `dok` geliefert hat?"""
        geliefert = {(assistent._titel_saubern(d), s_) for d, s_ in zustand.get("bildmodell") or []}
        if (assistent._titel_saubern(dok), seite) not in geliefert:
            return False
        return fadenfrage.aus_bildbeschreibung(satz, [b for _n, b in self._bildmodell_seiten(dok).get(seite, [])])

    def _bildfrage_zu(self, dok, frage):
        if fadenfrage.ist_bildfrage(frage):
            return True
        if not fadenfrage.ist_bildfrage(frage, praesentation=True):
            return False
        try:
            return bool(self._bilder_ohne_unterschrift(dok, self._abbildungen_liste(dok)))
        except Exception:
            return False

    def _bildmodell_block(self, dok, seiten, zustand, je=None):
        """Die Beschreibungen des Bildmodells zu `seiten` fuers Werkzeugergebnis -
        markiert, begrenzt, Gekuerztes benannt. "" ohne Beschreibung. Was
        geliefert wurde, steht in zustand["bildmodell"] (Hinweis in der Antwort)."""
        je = self._bildmodell_seiten(dok) if je is None else je
        eintraege = [(s, n, b) for s in sorted(set(seiten or [])) for n, b in je.get(s, [])]
        if not eintraege:
            return ""
        zeilen, laenge, geliefert = [], 0, []
        for s, n, b in eintraege:
            if len(zeilen) >= BILDMODELL_HOECHSTENS:
                break
            if len(b) > BILDMODELL_JE_BILD:
                b = b[:BILDMODELL_JE_BILD].rsplit(" ", 1)[0] + " … (gekuerzt)"
            z = "Seite %d, %s: %s" % (s, ("Bild %s" % n) if n else gespraechsmodus.BILD_OHNE_UNTERSCHRIFT, b)
            if zeilen and laenge + len(z) > BILDMODELL_ZEICHEN:
                break
            zeilen.append(z)
            laenge += len(z)
            zustand.setdefault("bildmodell_texte", []).append(b)
            if not n:
                zustand["bildmodell_ohne_unterschrift"] = True
            if (dok, s) not in geliefert:
                geliefert.append((dok, s))
        rest = eintraege[len(zeilen):]
        if rest:
            rest_seiten = {s for s, _n, _b in rest}
            n_seiten = len(rest_seiten)
            zeilen.append("(gekuerzt: %d weitere Beschreibung%s auf %d Seite%s (Seite%s %s) nicht mitgeliefert - "
                          "deren Inhalt nicht raten; seite_zeigen mit der Seitenzahl liefert die Beschreibungen "
                          "dieser Seite.)"
                          % (len(rest), "" if len(rest) == 1 else "en", n_seiten, "" if n_seiten == 1 else "n",
                             "" if n_seiten == 1 else "n", _seitenbereiche(rest_seiten)))
        vermerkt = zustand.setdefault("bildmodell", [])
        vermerkt.extend(x for x in geliefert if x not in vermerkt)
        return "\n\n%s\n%s\n%s" % (BILDMODELL_ANFANG, "\n\n".join(zeilen), BILDMODELL_ENDE)

    def _bild_beschreiben(self, unterschrift, seitentext):
        """Zwei, drei Saetze zur Abbildung - nur aus dem Seitentext. Wirft nie."""
        auftrag = (
            "Unten steht der Text einer Seite aus einem Fachdokument, darauf "
            "die Bildunterschrift „%s“. Beschreibe in zwei bis drei Sätzen, "
            "was diese Abbildung laut Unterschrift und Seitentext zeigt. Nur "
            "aus dem Text, nichts erfinden, keine Einleitung, keine "
            "Quellenangaben.\n\n%s" % ((unterschrift or "")[:200], seitentext[:3000]))
        try:
            # heilen=False: das Tor unten verwirft ab 1200 Zeichen -
            #   ein angehaengter Satz kippt eine knappe Beschreibung
            #   ueber die Grenze und sie verschwindet still.
            roh = self._modell_fragen(auftrag, zeitgrenze=120, heilen=False)
        except Exception:
            return ""
        roh = (roh or "").strip()
        return roh if 20 < len(roh) < 1200 else ""

    def _e2b_antwort(self, frage):
        """B: Einfache 'Was ist X?'-Frage vom kleinen Modell (E2B) GROUNDED
        aus den woertlichen Fundstellen beantworten. True, wenn beantwortet.
        Bei JEDEM Zweifel (kein Zugang, keine distinkte Fundstelle, leere oder
        unsichere Antwort) -> False: dann laeuft die Frage den normalen Weg
        ueber das grosse Modell. Abschaltbar: KI4KI_E2B_ANTWORT=0."""
        if not E2B_ANTWORT or not _ist_definitionsfrage(frage):
            return False
        pruef = bereichs_pruefer(self.path, self.headers)
        if pruef is None:
            return False
        try:
            BESTAND.aktualisiere()
            zusatz = wortsuche.zusatz_zur_frage(BESTAND, frage, erlaubt=pruef)
        except Exception:
            return False
        if not zusatz:
            return False   # keine distinkte Quelle -> grosses Modell
        auftrag = (
            "Du bist ein Nachschlagewerk. Beantworte die Frage KURZ (2-3 "
            "Saetze) und AUSSCHLIESSLICH aus den folgenden Fundstellen. Steht "
            "die Antwort nicht darin, antworte nur mit dem Wort NICHTS. "
            "Erfinde nichts und nenne bei jeder Aussage das Dokument in "
            "Klammern.\n\nFrage: %s\n\n%s" % (frage, zusatz))
        seit = time.time()
        try:
            # heilen=False: der Fail-safe unten ist "len(roh) < 25 ->
            #   zurueck ans grosse Modell". Geheilt waere ein
            #   abgerissener Stummel 75 Zeichen lang, kaeme durch das
            #   Tor und landete als fertige Antwort beim Nutzer.
            roh = self._modell_fragen(auftrag, zeitgrenze=120,
                                      modell=assistent.NETZ_MODELL,
                                      heilen=False)
        except Exception:
            return False
        roh = (roh or "").strip()
        if len(roh) < 25 or re.search(r"\bNICHTS\b", roh):
            return False   # Fail-safe -> grosses Modell
        namen = list(dict.fromkeys(re.findall(r"\[([^\],]+)", zusatz)))
        quellstaemme = {(t[:-3] if t.endswith(".md") else t) for t in namen}
        try:
            with PRUEFSPERRE:
                geprueft, pruefungen = veredeln.veredele(
                    roh, _pruefnamen(namen), BESTAND, belege_unten=True)
            geprueft = mit_verweisen(geprueft, pruefungen, quellstaemme, pruef)
            geprueft = marken_verlinken(geprueft, pruefungen)
            schnitt = geprueft.find("**Belege**")
            kopf = geprueft[:schnitt] if schnitt > 0 else geprueft
            rest = geprueft[schnitt:] if schnitt > 0 else ""
            kopf, wieviele = nennungen_verlinken(kopf, quellstaemme)
            geprueft = kopf + rest
            if wieviele:
                geprueft += "\n\n" + nennungshinweis(wieviele)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            geprueft = pruefung_ausgefallen(roh)
        geprueft += ("\n\n---\n*Kurzantwort von "
                     "**%s** \u00b7 %s\u00a0s*"
                     % (assistent.NETZ_MODELL, ("%.1f" % (time.time() - seit)).replace(".", ",")))
        self._festhalten("e2b", frage, geprueft)
        self._sende_strom([
            {"uuid": _neue_marke("e2b"), "type": "textResponseChunk",
             "textResponse": geprueft, "sources": [],
             "close": False, "error": False},
            {"uuid": _neue_marke("e2b"), "type": "textResponseChunk",
             "textResponse": "", "sources": [],
             "close": True, "error": False},
        ])
        print("[E2B] Definitionsfrage grounded beantwortet",
              file=sys.stderr, flush=True)
        return True

    def _bestandsauskunft(self, frage, vorher=None):
        """Auskunft ueber den eigenen Bestand, ohne Suche und ohne Modell.

        "Welche Dokumente habt ihr?" ist fuer jeden neuen Nutzer die
        allererste Frage - und die einzige, die die Anlage bisher gar
        nicht beantworten konnte: Sie kennt den Inhalt einzelner
        Textstellen, aber nicht ihren eigenen Bestand.

        Rueckgabe True, wenn beantwortet. Bei False laeuft die Frage den
        gewoehnlichen Weg weiter - besser eine langsame Antwort als gar
        keine.
        """
        # KI4KI-TOR: Ohne Zugang zu diesem Bereich wird nichts
        # beantwortet - auch nicht "hilfsweise" aus dem Gesamtbestand.
        # Wortgleich mit AnythingLLM, damit der Unterschied nicht verraet,
        # dass der Bereich existiert.
        if not bereich_sichtbar(self.path, self.headers):
            self._bereich_abweisen()
            return True

        titel = titel_im_bereich(self.path, self.headers)
        bereich = True
        if titel is None:
            # Ohne Auskunft von AnythingLLM auf den Gesamtbestand
            # zurueckfallen - aber A2: nur auf den ERLAUBTEN Teil, sonst
            # zaehlt die Anlage fremde Titel auf.
            BESTAND.aktualisiere()
            titel = nur_erlaubte(BESTAND.titel(), self.headers)
            bereich = False
        self._takt("bestand_titel")
        zusatz = self._bestand_zusatz(titel)
        self._takt("bestand_zusatz")
        text = assistent.bestandsauskunft(frage, titel,
                                          bereich=bereich or None,
                                          vorher=vorher, zusatz=zusatz)
        self._takt("bestand_tabelle")
        if not text:
            return False
        try:                                   # Thema merken - fuer "nur den einen wirklich?"
            _k = GESPRAECHE.kennung(self.path, self.headers)
            _st = assistent._stichwort_aus(frage) or (assistent._stichwort_aus(vorher) if isinstance(vorher, str) else None)
            GESPRAECHE.notiz_setzen(_k, "bestand_thema", _st or "")
            GESPRAECHE.merken(_k, frage, "bestand", [], antwort=text)   # merken kuerzt
        except Exception:
            pass
        self._festhalten("bestand", frage, text)
        if not bereich:
            text += ("\n\n*Die Dokumentliste dieses Arbeitsbereichs war nicht abrufbar. "
                     "Hier stehen alle Dokumente, auf die dein Konto Zugriff hat.*")
        text += _katalog_zeile()
        self._sende_strom([
            {"uuid": _neue_marke("bestand"), "type": "textResponseChunk",
             "textResponse": text, "sources": [],
             "close": False, "error": False},
            {"uuid": _neue_marke("bestand"), "type": "textResponseChunk",
             "textResponse": "", "sources": [],
             "close": True, "error": False},
        ])
        self._takt("bestand_senden")
        _bm = messung.Messung(eingang=getattr(self, "_eingang", None))
        print("[Assistent] Bestandsauskunft: %d Titel, %d ms" % (len(titel), _bm.seit_eingang_ms()),
              file=sys.stderr, flush=True)
        if getattr(self, "_messung", None) is None:      # im Gespraechszug misst die Huelle
            try:
                _bm.setze(weg="bestand", ms_gesamt=_bm.seit_eingang_ms(),
                          vorlauf_teile=dict(getattr(self, "_teile", None) or {}))
                _bm.schreiben()
            except Exception as _me:
                print("[Messung] %s" % type(_me).__name__, file=sys.stderr, flush=True)
        return True

    _sammeln = None      # Liste -> Sammelmodus (JSON-Weg): Stuecke werden gepuffert
    _json_weg = False    # True im JSON-Weg (/api/v1/.../chat) - siehe _sperre_nehmen
    _vektor_wunsch = None  # ki4ki_vektor dieser Anfrage (nur /api/v1 mit Anlagen-Schluessel), sonst None
    _angekommen = None   # Eingang der Chatanfrage (Wanduhr): so steht eine spaete Antwort unter ihrer Frage
    _anfrage = None      # Kennung der Chatanfrage: zwei Nachtraege derselben Anfrage bleiben unterscheidbar
    _messung = None
    _bestand_teile = None
    _frist = None        # frist.Frist waehrend eines Gespraechszugs (Spec 1.3)
    _schreibsperre = None  # threading.Lock je Chat-Anfrage (do_POST)
    _leitung_weg = False   # Schreiben an den Aufrufer ist gescheitert (Spec 1.3)
    _letzter_stand = None  # letzte Statusmeldung (das Lebenszeichen haengt daran an)
    _CHAT_ZAEHLER = [0]

    def _abschluss_stueck(self, uuid, quellen=None, nutzung=None, ms=None):
        Griff._CHAT_ZAEHLER[0] += 1
        cid = -(2000000 + (int(time.time()) % 100000000) * 10 + (Griff._CHAT_ZAEHLER[0] % 10))
        metr = {}
        if nutzung and (nutzung.get("antwort") or nutzung.get("prompt")):
            dauer_s = max(0.001, (ms or nutzung.get("dauer_ms") or 0) / 1000.0)
            metr = {"prompt_tokens": int(nutzung.get("prompt") or 0), "completion_tokens": int(nutzung.get("antwort") or 0),
                    "total_tokens": int(nutzung.get("prompt") or 0) + int(nutzung.get("antwort") or 0),
                    "outputTps": round(int(nutzung.get("antwort") or 0) / dauer_s, 1), "duration": round(dauer_s, 2)}
        elif ms:
            metr = {"duration": round(ms / 1000.0, 2)}
        return {"uuid": uuid, "type": "finalizeResponseStream", "textResponse": "", "close": True, "error": False,
                "chatId": cid, "sources": quellen or [], "metrics": metr}

    def _faden_taufen(self, frage):
        m = re.match(r"^/api/(?:v1/)?workspace/([^/]+)/thread/([^/]+)/", self.path or "")
        if not m or not API_SCHLUESSEL or not (frage or "").strip():
            return
        k = GESPRAECHE.kennung(self.path, self.headers)
        e = GESPRAECHE._hol(k) if hasattr(GESPRAECHE, "_hol") else None
        if e and e.get("schritte"):
            return                       # nicht der erste Zug
        slug, faden = m.group(1), m.group(2)
        name = re.sub(r"\s+", " ", frage).strip()[:48]

        def lauf():
            try:
                _api("POST", "/api/v1/workspace/%s/thread/%s/update" % (slug, faden),
                     {"name": name}, timeout=10)
            except Exception:
                pass
        threading.Thread(target=lauf, daemon=True).start()

    def _quellen_fuer_oberflaeche(self, zustand):
        """Die beruehrten Seiten als Quellen fuer die Quellenleiste der Oberflaeche."""
        aus = []
        for dok in zustand.get("dokumente") or []:
            titel = assistent._titel_saubern(dok)
            seiten = (zustand.get("seiten") or {}).get(dok) or []
            if seiten:
                _sch, texte = _seitentexte_von(dok)
                for n in seiten[:4]:
                    t = (texte[n - 1] if 0 < n <= len(texte) else "") or ""
                    aus.append(_quelle_objekt(titel, re.sub(r"\s+", " ", t)[:600], seite=n))
            else:
                aus.append(_quelle_objekt(titel))
        return aus[:12]

    def _strom_beginnen(self):
        """Antwort in Stuecken senden (chunked).

        Ohne bestimmbare Laenge bricht der Browser unter HTTP/1.1 ab -
        deshalb die Stueckelung. Nur so kann waehrend der Arbeit schon
        etwas ankommen: Der Nutzer soll sehen, WORAN gerade gearbeitet
        wird, statt eine Minute lang drei Punkte anzustarren.
        """
        if self._sammeln is not None:
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self._strom_offen = True

    def _deckblatt_gesehen(self, marke):
        z = getattr(self, "_deckblatt_antwort", None)
        if z is None or z[0] != marke:
            z = (marke, set())
            self._deckblatt_antwort = z
        return z[1]

    def _strom_stueck(self, nachricht):
        if isinstance(nachricht, dict) and nachricht.get("type") in ("textResponseChunk", "textResponse"):
            nachricht = deckblatt_ausgabe(nachricht, self._deckblatt_gesehen(nachricht.get("uuid")))
        if self._sammeln is not None:
            self._sammeln.append(nachricht)
            return
        if not QUELLENLEISTE and isinstance(nachricht, dict) and nachricht.get("sources") \
                and _fuer_oberflaeche(getattr(self, "path", "")):
            nachricht = dict(nachricht, sources=[])
        roh = b"data: " + json.dumps(nachricht, ensure_ascii=False).encode() + b"\n\n"
        # Unter einer Schreibsperre (Spec 1.3): Lebenszeichen kommen aus dem
        #   Handler-Faden, Meldungen aus dem Arbeitsfaden - zwei gleichzeitige
        #   Schreibvorgaenge koennten sich mitten im Stueck ins Wort fallen.
        sp = getattr(self, "_schreibsperre", None)
        if sp is None:
            self.wfile.write(b"%x\r\n" % len(roh) + roh + b"\r\n")
            self.wfile.flush()
            return
        with sp:
            self.wfile.write(b"%x\r\n" % len(roh) + roh + b"\r\n")
            self.wfile.flush()

    def _strom_schliessen(self):
        if self._sammeln is not None:
            return
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()
        self._strom_offen = False

    def _stand(self, uuid, text, lebenszeichen=False):
        """Zwischenstand anzeigen.

        AnythingLLM kennt dafuer eine eigene Nachrichtenart: statusResponse.
        Bei gleicher Kennung ersetzt die neue Meldung die vorige, und
        removeStatusResponse raeumt sie am Ende weg. Der Umweg ueber einen
        <think>-Block war falsch - davon stellte die Oberflaeche nur das
        erste Stueck dar und schrieb den Rest roh in die Antwort.
        """
        if not lebenszeichen:
            self._letzter_stand = text
        if getattr(self, "_leitung_weg", False):
            return
        try:
            self._strom_stueck({"uuid": uuid, "type": "statusResponse",
                                "textResponse": text, "sources": [],
                                "close": True, "error": None, "animate": True})
        except (BrokenPipeError, ConnectionError, OSError):
            self._leitung_weg = True

    def _stand_weg(self, uuid):
        if getattr(self, "_leitung_weg", False):
            return
        try:
            self._strom_stueck({"uuid": uuid, "type": "removeStatusResponse",
                                "content": "", "sources": [],
                                "close": True, "error": None})
        except (BrokenPipeError, ConnectionError, OSError):
            self._leitung_weg = True

    def _sende_strom(self, nachrichten, quellen=None, nutzung=None, ms=None):
        """SSE-Antwort ueber den chunked-Weg - GENAU wie die normalen
        Antworten (Bestandsauskunft, Zusammenfassung), damit der Sende-Knopf
        sauber zurueckspringt und die Formatierung greift. Der fruehere
        Content-Length-Weg liess das Frontend die Antwort nie als "fertig"
        erkennen: der Knopf blieb auf "Stop".
        """
        marke = _neue_marke("ki4ki")
        _hinw = _netz_hinweis_zeile()
        _letzter = None
        for n in nachrichten:
            if isinstance(n, dict) and n.get("type") in (
                    "textResponseChunk", "textResponse"):
                n["uuid"] = marke
                _letzter = n
                if _hinw and n.get("textResponse"):
                    n["textResponse"] = n["textResponse"] + _hinw
                    _hinw = ""
        if quellen and _letzter is not None and not _letzter.get("sources"):
            _letzter["sources"] = quellen
        self._strom_beginnen()
        for n in nachrichten:
            self._strom_stueck(n)
        # Das Frontend beendet das Laden (Sende-Knopf) NUR bei
        # finalizeResponseStream mit passender uuid - NICHT bei
        # close=True eines textResponseChunk. Ohne dies haengt der Knopf
        # auf "Stop".
        self._strom_stueck(self._abschluss_stueck(marke, quellen, nutzung, ms))
        self._strom_schliessen()

    # ------------------------------------------------------------ Einstiege
    # ------------------------------------------------- Fundstellen-Ansicht
    def _stelle(self, felder):
        """Die PDF-Seite als Bild, das belegte Zitat gelb hinterlegt."""
        dok = (felder.get("dok") or [""])[0]
        stamm = dok[:-4] if dok.endswith(".pdf") else dok
        try:
            seite = int((felder.get("seite") or ["1"])[0])
        except ValueError:
            seite = 1
        zitat = (felder.get("zitat") or [""])[0]
        _geschrieben = stamm
        stamm = _stelle_schluessel(stamm)
        if not stamm:
            _beleg_tor("/stelle", "nicht im PDF-Index", _geschrieben)
            self._sende_html("<p>Dieses Dokument ist nicht verfügbar – es wurde entfernt, "
                             "oder dein Konto hat keinen Zugriff.</p>", 404)
            return
        # KI4KI-TOR-STELLE: siehe _pdf. Die Fundstellenseite zeigt das
        # Zitat im Klartext und verlinkt das Seitenbild.
        if not dokument_erlaubt(stamm, self.headers):
            _beleg_tor("/stelle", "kein Recht", _geschrieben)
            self._sende_html("<p>Dieses Dokument ist nicht verfügbar – es wurde entfernt, "
                             "oder dein Konto hat keinen Zugriff.</p>", 404)
            return
        gesamt = pdfstelle.seitenzahl(stamm) or seite
        seite = max(1, min(seite, gesamt))
        bild = "/seitenbild?dok=%s&seite=%d%s" % (
            quote(stamm), seite, "&zitat=" + quote(zitat[:400]) if zitat else "")
        vor = seite - 1 if seite > 1 else None
        zurueck = seite + 1 if seite < gesamt else None

        def blaettern(ziel, text):
            if not ziel:
                return '<span class="aus">%s</span>' % text
            return ('<a href="/stelle?dok=%s&seite=%d%s">%s</a>'
                    % (quote(stamm), ziel,
                       "&zitat=" + quote(zitat[:400]) if zitat else "", text))

        # Beim Blaettern steht die belegte Stelle nicht mehr auf der Seite.
        # Das muss dabeistehen, sonst sieht die fehlende Markierung nach
        # einem Defekt aus.
        hinweis = ""
        if zitat:
            rechtecke, _ = pdfstelle.kaesten(stamm, seite, zitat)
            if rechtecke:
                hinweis = ('<p class="lage">Die belegte Stelle ist gelb '
                           'hinterlegt.</p>')
            elif not pdfstelle.hat_textlayer(stamm):
                hinweis = ('<p class="lage">Gescannte Seite – die Stelle '
                           'lässt sich nicht markieren.</p>')
            else:
                belegseite, _ = pdfstelle.finde_seite(stamm, zitat)
                if belegseite and belegseite == seite:
                    hinweis = ('<p class="lage">Die Stelle steht auf dieser Seite, '
                               'lässt sich aber nicht markieren.</p>')
                else:
                    text = ("Die belegte Stelle steht auf Seite %d." % belegseite if belegseite
                            else "Die belegte Stelle ist auf dieser Seite nicht zu finden.")
                    if belegseite:
                        text += (' <a href="/stelle?dok=%s&seite=%d&zitat=%s">'
                                 'Zur Seite %d</a>' % (
                                     quote(stamm), belegseite, quote(zitat[:400]), belegseite))
                    hinweis = '<p class="lage weg">⚠ %s</p>' % text

        try:
            titel = _anzeigename(stamm) or stamm
        except Exception:
            titel = stamm
        self._sende_html(STELLE.format(
            dok=html.escape(stamm), titel=html.escape(titel), seite=seite, gesamt=gesamt, bild=bild,
            zurueck=blaettern(vor, "← vorherige Seite"),
            vor=blaettern(zurueck, "nächste Seite →"),
            pdf="/pdf/%s#page=%d" % (quote(stamm), seite),
            hinweis=hinweis))

    def _abbildung(self, felder):
        """Die freigestellte Abbildung einer Seite als PNG.

        Rechte wie beim Seitenbild: Ein Bild aus einem Dokument ist
          dasselbe wie das Dokument.
        """
        stamm = (felder.get("dok") or [""])[0]
        _geschrieben = stamm
        stamm = _pdf_schluessel(stamm)
        if not stamm:
            _beleg_tor("/abbildung", "nicht im PDF-Index", _geschrieben)
            self._fehler(404, "unbekanntes Dokument")
            return
        # dokument_erlaubt ist eine Funktion des MODULS mit zwei
        #   Argumenten, keine Methode. Der erste Einbau schrieb
        #   self.dokument_erlaubt(stamm) - die Route stuerzte bei JEDEM
        #   Aufruf ab, und im Chat blieb das Bild leer. Genauso wie
        #   _seitenbild es macht:
        if not dokument_erlaubt(stamm, self.headers):
            _beleg_tor("/abbildung", "kein Recht", stamm)
            self._fehler(404, "unbekanntes Dokument")
            return
        try:
            seite = int((felder.get("seite") or ["1"])[0])
        except ValueError:
            seite = 1
        pfad = PDFS.get(stamm)
        try:
            import abbildung
            daten, was = abbildung.freistellen(pfad, seite)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            daten, was = None, "Fehler beim Freistellen"
        if not daten:
            print("[Abbildung] %s S.%d: %s" % (stamm, seite, was),
                  file=sys.stderr, flush=True)
            self._fehler(404, str(was))
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(daten)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(daten)

    def _seitenbild(self, felder):
        dok = (felder.get("dok") or [""])[0]
        stamm = dok[:-4] if dok.endswith(".pdf") else dok
        try:
            seite = int((felder.get("seite") or ["1"])[0])
        except ValueError:
            seite = 1
        zitat = (felder.get("zitat") or [""])[0] or None
        _geschrieben = stamm
        stamm = _pdf_schluessel(stamm)
        if not stamm:
            _beleg_tor("/seitenbild", "nicht im PDF-Index", _geschrieben)
            self._fehler(404, "unbekanntes Dokument")
            return
        # KI4KI-TOR-DATEI: Angemeldet zu sein genuegt nicht - das
        # Dokument muss in einem Bereich dieser Anmeldung liegen.
        # Mit 404 abweisen, nicht mit 403: ein 403 verraet, dass es
        # das Dokument gibt.
        if not dokument_erlaubt(stamm, self.headers):
            _beleg_tor("/seitenbild", "kein Recht", stamm)
            self._fehler(404, "unbekanntes Dokument")
            return
        try:
            daten = pdfstelle.seitenbild(stamm, seite, zitat)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            self._fehler(500, "Diese Seite lässt sich nicht anzeigen.")
            return
        if not daten:
            self._fehler(404, "Diese Seite lässt sich nicht anzeigen.")
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(daten)))
        self.send_header("Cache-Control", "public, max-age=3600")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(daten)

    def _sende_html(self, inhalt, code=200):
        roh = inhalt.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(roh)))
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(roh)

    def _thread_benennen(self, ws, th, frage):
        """Einen frischen Thread aus der ersten Frage benennen - nur wenn er
        bei AnythingLLM noch KEINEN Verlauf hat (also mit einer direkten
        Antwort begann). Ueber AnythingLLMs eigene Schnittstelle, KEIN
        DB-Schreiben, kein Ueberschreiben bestehender Namen. Wirft nie."""
        try:
            kopf = {k: self.headers.get(k) for k in ("Authorization", "Cookie")
                    if self.headers.get(k)}
            threading.Thread(target=_thread_benennen_lauf, args=(ws, th, frage, kopf),
                             daemon=True).start()
        except Exception:
            pass

    def _verlauf(self):
        """Verlauf laden und die gemerkten gepruefton Fassungen einsetzen."""
        req = urllib.request.Request(ZIEL + self.path, method="GET")
        for k, v in self.headers.items():
            # If-None-Match/If-Modified-Since NICHT weiterreichen.
            #   Sonst antwortet AnythingLLM mit 304 (sein eigener, bei reinen
            #   Direkt-Antwort-Threads leerer Body) und die eingeblendeten
            #   Antworten kaemen nie an (ETag/304-Falle).
            if k.lower() not in ("host", "content-length", "connection",
                                 "accept-encoding",
                                 "if-none-match", "if-modified-since"):
                req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                kopf = dict(r.headers)
                roh = r.read()
                code = r.status
        except urllib.error.HTTPError as e:
            daten = e.read()
            self.send_response(e.code)
            self.send_header("Content-Type",
                             e.headers.get("Content-Type", "application/json"))
            self.send_header("Content-Length", str(len(daten)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(daten)
            return
        except Exception as e:
            self._oberflaeche_fehler(e)
            return

        try:
            daten = json.loads(roh)
            n = verlauf_veredeln(daten)
            if n:
                print("[Verlauf] %d Antworten aus dem Gedaechtnis ersetzt" % n,
                      file=sys.stderr, flush=True)
                roh = json.dumps(daten, ensure_ascii=False).encode()
            try:
                _gesp = nachtrag_fuer_anfrage(self.path, self.headers)     # I-3: nur das eigene
                if _gesp and isinstance(daten, dict) and isinstance(daten.get("history"), list):
                    daten["history"], _z = _nachtrag_einblenden(daten["history"], _gesp)
                    if _z:
                        print("[Verlauf] %d direkte Antworten eingeblendet" % _z,
                              file=sys.stderr, flush=True)
                        roh = json.dumps(daten, ensure_ascii=False).encode()
                _arb = _arbeitet_alle().get(GESPRAECHE.kennung(self.path, self.headers))
                if _arb and time.time() - (_arb.get("wann") or 0) < SPERRE_DAUER \
                        and isinstance(daten, dict) \
                        and isinstance(daten.get("history"), list):
                    _platzhalter_einsetzen(daten["history"], _arb.get("frage") or "",
                                           int(_arb.get("wann") or 0), _arb.get("angekommen"))
                    roh = json.dumps(daten, ensure_ascii=False).encode()
            except Exception:
                traceback.print_exc(file=sys.stderr)
            if _deckblatt_namen() and isinstance(daten, dict):
                _vorher = json.dumps(daten, ensure_ascii=False)
                _nachher = json.dumps(verlauf_deckblatt(daten), ensure_ascii=False)
                if _nachher != _vorher:
                    roh = _nachher.encode()
        except Exception:
            pass          # kein JSON oder unerwarteter Aufbau: unveraendert

        self.send_response(code)
        if code == 200:
            _marke = ""
            try:
                _marke = marke_ausstellen(self.headers)
            except Exception:
                traceback.print_exc(file=sys.stderr)
            if _marke:
                self.send_header("Set-Cookie",
                                 "ki4ki_zugang=%s; Path=/; Max-Age=%d; "
                                 "HttpOnly; SameSite=Lax"
                                 % (_marke, ZUGANG_DAUER))
        # ETag/Cache nicht durchreichen. Der Browser wuerde sonst
        #   den injizierten Verlauf unter AnythingLLMs (leerem) ETag cachen
        #   und beim naechsten Mal 304 revalidieren -> wieder leer.
        self.send_header("Cache-Control", "no-store")
        for k, v in kopf.items():
            if k.lower() not in ("transfer-encoding", "connection",
                                 "content-length", "etag", "cache-control",
                                 "last-modified", "expires"):
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(roh)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(roh)

    def do_GET(self):
        _konto_merken(self.headers)
        _anmeldung_merken(self.headers)    # S2: Anmeldung zur Marke frisch halten (nur Speicher)
        pfad = self.path.split("?")[0].split("#")[0]
        felder = parse_qs(urlparse(self.path).query)
        if VERLAUF.match(pfad):
            self._verlauf()
            return
        if pfad == "/protokoll" or pfad.startswith("/protokoll/"):
            self._protokoll(pfad, felder)
            return
        if pfad in ("/rueckmeldungen", "/kpi", "/selbstcheck"):
            self._kennzahlen_seite(pfad, felder)
            return
        if pfad == "/rolle":
            # Die gespeicherten Angaben eines Bereichs (fuer die Felder in den Einstellungen)
            slug = re.sub(r"[^A-Za-z0-9_-]", "", (felder.get("slug") or [""])[0])[:80]
            if not slug or not darf_sehen(self.headers) or not bereich_sichtbar("/api/workspace/%s" % slug, self.headers):
                self._json({"ok": False}, code=404)
                return
            r = (_bereich_konf(slug).get("rolle") or {})
            self._json({"ok": True, "slug": slug, "fach": r.get("fach", ""), "nutzer": r.get("nutzer", ""),
                        "besonderes": r.get("besonderes", ""), "modus": r.get("modus", ""),
                        "eingerichtet": rolle.ist_eingerichtet(_rolle_lesen(slug)), "darf": _darf_rolle_setzen(self.headers)})
            return
        if pfad == "/ki4ki/laeuft":
            self._laeuft(felder)
            return
        if pfad in ("/stelle", "/seitenbild", "/abbildung") or pfad.startswith("/pdf/"):
            # Diese Routen beantwortet der Proxy selbst - AnythingLLM sieht sie
            # nie und kann sie deshalb auch nicht schuetzen.
            if not darf_sehen(self.headers):
                _abmeldung = ("Du bist nicht angemeldet. Melde dich im Chat an und "
                              "öffne den Link dann noch einmal.")
                # Die Bilder bleiben JSON, Fundstelle und Originaldatei oeffnen sich als Seite.
                if pfad in ("/seitenbild", "/abbildung"):
                    self._fehler(401, _abmeldung)
                else:
                    self._sende_html("<p>%s</p>" % _abmeldung, 401)
                return
        if pfad == "/stelle":
            self._stelle(felder)
            return
        if pfad == "/abbildung":
            self._abbildung(felder)
            return
        if pfad == "/seitenbild":
            self._seitenbild(felder)
            return
        if pfad.startswith("/pdf/"):
            self._pdf(unquote(pfad[5:]))
            return
        if pfad == "/pruef-strom-test":
            # Prueft die Stueckelung des Datenstroms, ohne das Modell zu
            # bemuehen. Ein kaputter Strom faellt sonst erst beim Nutzer auf.
            self._strom_beginnen()
            self._stand("test", "Durchsuche 715 Dokumente …")
            self._stand("test", "4 Textstellen in 2 Dokumenten gefunden, die Antwort wird formuliert …")
            self._stand_weg("test")
            self._strom_stueck({"uuid": _neue_marke("test"), "type": "textResponseChunk",
                                "textResponse": "Fertig.", "sources": [],
                                "close": False, "error": False})
            self._strom_stueck({"uuid": _neue_marke("test"), "type": "textResponseChunk",
                                "textResponse": "", "sources": [],
                                "close": True, "error": False})
            self._strom_schliessen()
            return
        if pfad == "/pruef-status":
            # Live zaehlen, nicht den Startzustand: Auf einer frischen
            # Anlage waren beide Zahlen sonst so lange 0, bis jemand den
            # Proxy neu startete - und die 0 sah aus wie ein Defekt.
            try:
                BESTAND.aktualisiere()
            except Exception:
                pass
            _pdfs_erneuern_wenn_faellig()
            if time.time() - GPU_STAND.get("wann", 0) > 300:
                try:
                    _gpu_pruefen()
                except Exception:
                    pass
            _voll = anmeldung_bestaetigt(self.headers)
            daten = json.dumps({"bestand": len(BESTAND.titel()),
                                "verwaiste_bereiche": list(VERWAISTE_BEREICHE) if _voll else len(VERWAISTE_BEREICHE),
                                # "pdfs" zaehlt SCHLUESSEL, nicht Dokumente -
                                # und seit der Uebergangsstuetze zwei je Datei
                                # (Schluessel und nackter Name). Die ehrliche
                                # Zahl ist "dokumente": ein Abdruck je Dokument,
                                # auch bei gleichnamigen Dateien.
                                "pdfs": len(PDFS),
                                "dokumente": len(PDFS_ABDRUCK),
                                # Solange nur_altweg > 0 ist, wird die
                                # Uebergangsstuetze gebraucht. Steht sie auf 0
                                # und altweg_aktiv weiter auf true, ist der
                                # Rueckbau faellig (-1 = Bestand nicht lesbar).
                                "nur_altweg": nur_ueber_altweg(),
                                "altweg_aktiv": altweg_aktiv(),
                                "altweg_belege": _ALTWEG_BELEG[0],
                                "gpu": {"modelle": GPU_STAND.get("modelle") if _voll else len(GPU_STAND.get("modelle") or []),
                                        "warnung": GPU_STAND.get("warnung")}},
                               ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(daten)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(daten)
            return
        self._weiterleiten("GET")

    def _laeuft(self, felder):
        """Laeuft in diesem Gespraech noch eine Frage? Fuer die Oberflaeche, die sich nach einer im
        Hintergrund fertigen Antwort neu laedt. Zugang wie bereich_sichtbar; liest nur die Sperre."""
        slug = re.sub(r"[^A-Za-z0-9_-]", "", (felder.get("bereich") or [""])[0])[:80]
        faden = re.sub(r"[^A-Za-z0-9_-]", "", (felder.get("faden") or [""])[0])[:80]
        weg = "/api/workspace/%s" % slug + ("/thread/%s" % faden if faden else "")
        frisch = {"Cache-Control": "no-store"}      # ein alter Stand loeste ein falsches Neuladen aus
        if not slug or not bereich_sichtbar(weg, self.headers):
            self._json({"laeuft": False}, code=404, kopf=frisch)
            return
        lauf = _arbeitet_alle().get(GESPRAECHE.kennung(weg, self.headers)) or {}
        self._json({"laeuft": bool(lauf) and time.time() - (lauf.get("wann") or 0) < SPERRE_DAUER}, kopf=frisch)

    # ------------------------------------------------------- Hochladen-Knopf
    def _upload(self, bereich):
        """Datei aus der Oberflaeche in den Eingangsordner legen."""
        if not angemeldet(self.headers):
            self._json({"success": False,
                        "error": "Du bist nicht mehr angemeldet. Melde dich neu an "
                                 "und lade die Datei noch einmal hoch."}, code=401)
            return
        # KI4KI-TOR-UPLOAD: Angemeldet zu sein genuegt NICHT. Ohne diese
        # Pruefung konnte ein Konto in jeden beliebigen Arbeitsbereich
        # hochladen - auch in einen, den es nicht einmal oeffnen darf.
        # Lesen konnte es dort nichts, aber Dokumente EINSCHLEUSEN. In
        # einer Anlage, die jede Aussage belegt, heisst das: Belege
        # faelschen. Vom Wegabgleich gefunden.
        # Wortgleiche Antwort wie AnythingLLM, damit der Unterschied nicht
        # verraet, dass der Bereich existiert.
        if not bereich_sichtbar("/api/workspace/%s" % bereich, self.headers):
            self._json({"error": "Workspace does not exist."}, code=404)
            return
        # KI4KI-TOR-UPLOAD-ROLLE: dieselbe Grenze wie in AnythingLLM.
        _darf, _grund = _darf_pflegen(self.headers)
        if not _darf:
            if _grund == "rolle":
                _text = ("Zum Hochladen braucht es die Rolle **Administrator** "
                         "oder **Manager**. Dieses Konto hat sie nicht — ein "
                         "Administrator vergibt sie unter Einstellungen → "
                         "Benutzer.")
            else:
                _text = ("Deine Berechtigung lässt sich gerade nicht prüfen. "
                         "Versuch es in einer Minute noch einmal; klappt es "
                         "dann nicht, sag dem Betreiber Bescheid.")
            self._json({"success": False, "error": _text}, code=403)
            print("[Upload] abgelehnt (%s): Konto ohne Pflegerecht in %r"
                  % (_grund, bereich), file=sys.stderr, flush=True)
            return
        try:
            laenge = int(self.headers.get("Content-Length") or 0)
            if laenge > HOECHSTGROESSE:
                # Aufgerundet, sonst stuende "zu groß (100 MB, erlaubt sind 100 MB)" da.
                self._json({"success": False,
                            "error": "Die Datei ist zu groß (%d MB, erlaubt sind %.0f MB). "
                                     "Größere Dateien bitte per SFTP nach dokumente/%s/input/ legen."
                                     % (-(-laenge // 1048576),
                                        HOECHSTGROESSE / 1048576.0, _ordnername(bereich))},
                           code=413)
                return
            roh = self.rfile.read(laenge) if laenge else b""
            art = self.headers.get("Content-Type") or ""
            dateien = _dateien_aus_formular(roh, art)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            self._json({"success": False,
                        "error": "Die Datei konnte nicht gelesen werden. "
                                 "Lade sie bitte noch einmal hoch."})
            return

        if not dateien:
            self._json({"success": False,
                        "error": "Es ist keine Datei angekommen. Wähl die Datei bitte noch einmal aus."})
            return

        # In input/, nicht daneben: Jeder Arbeitsbereich hat
        # vier Unterordner, und abgeholt wird nur aus input/.
        ziel = os.path.join(EINGANG_ORDNER, _ordnername(bereich), "input")
        try:
            # Die ganze Struktur, nicht nur input/: Ein Arbeitsbereich, der
            # zum ersten Mal etwas bekommt, richtet sich damit selbst ein.
            # Sonst muesste fuer jeden neuen Partner jemand auf dem Server
            # Ordner anlegen - genau der Handgriff, den das Paket vermeiden
            # soll.
            wurzel = os.path.dirname(ziel)
            for unter in ("input", "parkplatz", "archiv", "aussortiert", "loeschen"):
                os.makedirs(os.path.join(wurzel, unter), exist_ok=True)
            # bereich.json anlegen, falls sie fehlt. Ohne sie bricht die
            #   Aufnahme im Node "Bereichskarte bauen" ab ("Keine bereich.json
            #   gefunden") - auf einer FRISCHEN Anlage legt sie sonst niemand
            #   an, und der erste Durchgang scheitert. Sie verknuepft den
            #   Ordner <slug> mit dem AnythingLLM-Ablageordner; fuer einen neu
            #   angelegten Bereich ist beides der slug.
            _konf = os.path.join(wurzel, "bereich.json")
            if not os.path.exists(_konf):
                _slug = _ordnername(bereich)
                with open(_konf, "w", encoding="utf-8") as fh:
                    json.dump({"bereich": _slug, "ablage": _slug}, fh,
                              ensure_ascii=False)
            # Der Proxy laeuft als root, n8n als node (1000). Frisch
            # angelegte Ordner gehoeren sonst root - dann kann n8n hier
            # keine Datei nach archiv/ verschieben, und die Aufnahme eines
            # NEU angelegten Bereichs scheitert still. Also den Ordner
            # gleich an node uebergeben. Nur-lesbar? Dann sind wir nicht
            # root (Entwicklung); der Rechte-Vorlauf beim Start faengt es.
            # Gruppe = die des Server-Nutzers (KI4KI_GID aus der .env), Modus
            # 2775 mit setgid: n8n (1000) verschiebt, der Mensch legt per
            # SFTP Dateien ab. Mit 1000:1000/755 war ihm sein eigener
            # Dokumentordner verschlossen ("Uebertragung konnte nicht
            # gestartet werden").
            try:
                _gid = int(os.environ.get("KI4KI_GID") or 1000)
            except ValueError:
                _gid = 1000
            try:
                for _p in [wurzel] + [os.path.join(wurzel, u) for u in
                                      ("input", "parkplatz", "archiv", "aussortiert", "loeschen")]:
                    os.chown(_p, 1000, _gid)
                    os.chmod(_p, 0o2775)
                os.chown(_konf, 1000, _gid)
                os.chmod(_konf, 0o664)
            except (PermissionError, OSError):
                pass
        except Exception as e:
            print("[Hochladen] nicht ablegbar: %s" % e, file=sys.stderr, flush=True)
            self._json({"success": False,
                        "error": "Die Datei ließ sich nicht ablegen. Das liegt am "
                                 "Server – sag bitte dem Betreiber Bescheid."})
            return

        # Schon im Bestand? Dann sofort sagen, statt stumm abzulegen.
        # Beispiel: DS-00-000.pdf wurde hochgeladen, lag aber bereits
        # byteweise identisch im Bestand. Die Kette wies es korrekt ab, aber
        # in der Oberflaeche stand nichts und die Datei blieb im Eingang
        # liegen. Die Abweisung war richtig, das Schweigen war der Fehler.
        #
        # Faellt die Pruefung aus, wird NICHT blockiert: Eine Stoerung im
        #   Bestand darf das Hochladen nicht verhindern. Dann geht es wie
        #   bisher weiter - die Kette faengt die Dublette ohnehin ab.
        # NUR IM EIGENEN BEREICH VERGLEICHEN.
        #   Die erste Fassung nahm BESTAND.titel() - das sind alle 1253
        #   Titel ueber alle Ablagen hinweg, und ein Dokument traegt keine
        #   Herkunft. Gemessen: Ein Dokument aus einem Bereich haette
        #   den Upload in jeden anderen Bereich abgewiesen, auch in einen
        #   leeren. Fuers Partnerpaket waere das ein Auslieferungshindernis
        #   - und die Meldung haette die Existenz eines fremden Dokuments
        #   verraten, das der Nutzer gar nicht sehen darf.
        #
        #   Welcher Ablageordner zu diesem Bereich gehoert, steht in
        #   bereich.json ("ablage") - dieselbe Quelle, aus der auch die
        #   Aufnahmekette ihr Ziel nimmt (Bereich -> zugehoeriger Ablageordner).
        bekannt = {}
        try:
            ablage = _ordnername(bereich)
            konf = os.path.join(wurzel, "bereich.json")
            if os.path.exists(konf):
                with open(konf, encoding="utf-8") as fh:
                    ablage = (json.load(fh).get("ablage") or ablage)
            ordner = os.path.join(BESTAND_ORDNER, ablage)
            for eintrag in os.listdir(ordner):
                if not eintrag.endswith(".json"):
                    continue
                # <titel>.md-<kennung>.json  ->  <titel>
                roh = eintrag.split(".md-")[0]
                schluessel = pdfstelle._wie_anythingllm(roh)
                if schluessel:
                    bekannt.setdefault(schluessel, roh)
        except Exception:
            # Kein Ablageordner (neuer Bereich) oder nicht lesbar: dann wird
            # nicht geprueft und normal abgelegt. Die Aufnahmekette faengt
            # eine Dublette ohnehin ab - eine Stoerung darf das Hochladen
            # nicht verhindern.
            bekannt = {}

        namen = []
        doppelt = []
        neue_fassung = []
        in_arbeit = []
        geaendert = []
        for name, inhalt in dateien:
            # Name saeubern, BEVOR irgendetwas damit passiert. Der Name
            #   taucht spaeter an sechs Stellen auf - Platte, Docling,
            #   Markdown, Arbeitsbereich, Belegadresse, Wortverzeichnis -
            #   und jede geht anders mit ihm um. Was hier durchrutscht,
            #   muss spaeter an sechs Stellen ausgebuegelt werden.
            sicher, was = namen_pruefen.saeubern(
                os.path.basename(name).replace("\\", "_"))
            if was:
                geaendert.append((os.path.basename(name), sicher, was))
                print("[Upload] Name gesaeubert: %r -> %r (%s)"
                      % (os.path.basename(name), sicher, ", ".join(was)),
                      file=sys.stderr, flush=True)
            if not sicher:
                continue
            schon = bekannt.get(
                pdfstelle._wie_anythingllm(os.path.splitext(sicher)[0]))
            if schon:
                # Gleicher Name, aber anderer Inhalt: Das ist eine neue Fassung,
                # keine Dublette. Der Knopf ersetzt nichts - der Nutzer muss
                # wissen, wie er sie einspielt, sonst haelt er seine Korrektur
                # fuer angekommen.
                if _fassung_vergleichen(wurzel, sicher, inhalt) == "anders":
                    neue_fassung.append((sicher, schon))
                else:
                    doppelt.append((sicher, schon))
                continue
            # INHALTS-DUBLETTE, byteweise. Genau so entstanden auf einer
            #   frischen Anlage drei Fassungen desselben Dokuments
            #   (Original, "-1", "-2"): Waehrend die erste noch aufbereitet
            #   wurde, kam derselbe Klick noch zweimal - der Namensvergleich
            #   oben griff nicht (noch nichts im Bestand), und die
            #   Umbenennung machte aus jeder Kopie ein "neues" Dokument.
            gleich = _inhaltsgleich(wurzel, inhalt)
            if gleich:
                unter, vorhanden = gleich
                if unter == "archiv":
                    doppelt.append((sicher, vorhanden))
                else:
                    in_arbeit.append((sicher, vorhanden))
                print("[Upload] Inhalts-Dublette: %s = %s/%s"
                      % (sicher, unter, vorhanden),
                      file=sys.stderr, flush=True)
                continue
            # nicht ueberschreiben: sonst ist eine gleichnamige aeltere Fassung
            # weg, bevor jemand sie vermisst
            stamm, endung = os.path.splitext(sicher)
            kandidat, n = sicher, 1
            while os.path.exists(os.path.join(ziel, kandidat)):
                kandidat = "%s-%d%s" % (stamm, n, endung)
                n += 1
            with open(os.path.join(ziel, kandidat), "wb") as fh:
                fh.write(inhalt)
            namen.append(kandidat)
            print("[Upload] %s -> %s" % (kandidat, ziel),
                  file=sys.stderr, flush=True)

        # Bescheid sagen, dass etwas angekommen ist.
        #
        # Der Umweg ueber eine Datei ist Absicht und keine Bequemlichkeit:
        # Der Proxy laeuft als uid 1001 und koennte den Zyklus, der
        # Docker-Container steuert, gar nicht selbst starten.
        if namen:
            grund = "Upload: %s" % ", ".join(namen[:3])
            ok, meldung = anstoss_ablegen(grund)
            print("[Upload] Anstoss: %s" % meldung,
                  file=sys.stderr, flush=True)
            # Und, falls eingestellt, n8n direkt anrufen - im Partner-Paket
            # gibt es keinen Waechter, der die Datei je lesen wuerde.
            if AUFNAHME_HAKEN:
                ok2, meldung2 = aufnahme_anstossen(grund)
                print("[Upload] Aufnahme: %s" % meldung2,
                      file=sys.stderr, flush=True)

        # Alles waren Dubletten: nichts abgelegt - und das wird gesagt.
        if (doppelt or neue_fassung or in_arbeit) and not namen:
            # Das Ergebnis zuerst, die Begruendungen danach.
            saetze = ["Nichts hochgeladen."]
            if len(doppelt) == 1:
                saetze.append(
                    "\u201e%s\u201c liegt bereits in diesem Arbeitsbereich "
                    "(als \u201e%s\u201c)."
                    % (doppelt[0][0],
                       assistent._titel_saubern(doppelt[0][1])))
            elif doppelt:
                saetze.append(
                    "Diese %d Dateien liegen bereits in diesem Arbeitsbereich: "
                    "%s." % (len(doppelt),
                             ", ".join(d[0] for d in doppelt[:8])))
            # Gleicher Name, anderer Inhalt = eine neue Fassung. Hier NICHT bei
            # "liegt bereits vor" stehen bleiben: Der Nutzer hat gerade eine
            # Korrektur hochgeladen und muss erfahren, dass sie verworfen wurde
            # UND wie er sie einspielt. Beide Wege nennen, der zweite braucht
            # keinen Handgriff in der Oberflaeche.
            if neue_fassung:
                if len(neue_fassung) == 1:
                    saetze.append(
                        "\u201e%s\u201c liegt schon in diesem Arbeitsbereich, "
                        "aber mit anderem Inhalt. Der Hochladen-Button ersetzt "
                        "keine vorhandene Fassung."
                        % neue_fassung[0][0])
                else:
                    saetze.append(
                        "Diese %d Dateien liegen schon in diesem Arbeitsbereich, "
                        "aber mit anderem Inhalt: %s. Der Hochladen-Button ersetzt "
                        "keine vorhandene Fassung."
                        % (len(neue_fassung),
                           ", ".join(d[0] for d in neue_fassung[:8])))
                saetze.append(
                    "Zwei Wege: Entweder die alte Fassung unter Zahnrad \u2192 "
                    "Dokumente l\u00f6schen und danach erneut hochladen \u2014 oder "
                    "die Datei per SFTP nach dokumente/%s/input/ legen; dort "
                    "erkennt die Anlage die neue Fassung und ersetzt die alte "
                    "von selbst." % _ordnername(bereich))
            if len(in_arbeit) == 1:
                saetze.append(
                    "\u201e%s\u201c wurde bereits hochgeladen und wird gerade "
                    "aufbereitet \u2014 es erscheint von selbst, bitte nicht "
                    "erneut hochladen." % in_arbeit[0][0])
            elif in_arbeit:
                saetze.append(
                    "Diese %d Dateien wurden bereits hochgeladen und werden "
                    "gerade aufbereitet: %s \u2014 bitte nicht erneut "
                    "hochladen." % (len(in_arbeit),
                                    ", ".join(d[0] for d in in_arbeit[:8])))
            text = " ".join(saetze)
            print("[Upload] abgewiesen (%s): %s"
                  % ("neue Fassung" if neue_fassung else "Dublette",
                     ", ".join(d[0] for d in
                               (doppelt + neue_fassung + in_arbeit)[:8])),
                  file=sys.stderr, flush=True)
            # 409, NICHT 200. Die Oberflaeche entscheidet am HTTP-Status,
            #   nicht am Inhalt. Mit 200 sieht der Nutzer ein gruenes Haken und liest den Text
            #   NIE. Genau so passiert: Die Abweisung griff, die
            #   Meldung ging raus - und der Nutzer sah ein Haken.
            # 200/Erfolg statt 409: sonst roter Fehler-Chip. Der Hinweis
            # (liegt bereits, nichts hochgeladen) kommt als Karten-Text ueber
            # ki4ki_hinweis; ki4ki_dublette steuert die Farbe. Nichts abgelegt.
            self._json({"success": True, "error": None, "documents": [],
                        "ki4ki_hinweis": text, "ki4ki_dublette": True},
                       code=200)
            return

        # Die Oberflaeche kennt nur zwei Zustaende:
        # Gruenes Haken OHNE Text (2xx) - oder roter Kasten MIT Text (4xx/5xx).
        # Ein drittes
        # "laeuft gerade" gibt es nicht.
        #
        # 425 statt 200: 202 waere semantisch richtig, ist aber 2xx und
        #   damit fuer die Oberflaeche "fertig". Diese Route benutzt NUR die
        #   Oberflaeche - im Quelltext der Anwendung nachgesehen.
        teile = []
        for name in namen:
            seiten = 0
            if name.lower().endswith(".pdf"):
                try:
                    seiten = _pdf_seiten(os.path.join(ziel, name))
                except Exception:
                    traceback.print_exc(file=sys.stderr)
            # Wenn der Name gesaeubert wurde, MUSS es dastehen. Ein
            #   Werkzeug, das im Stillen umbenennt, ist schlimmer als
            #   eines, das es gar nicht tut - der Mensch sucht sonst nach
            #   einem Namen, den es nicht mehr gibt.
            hinweis = next((w for a, s, w in geaendert if s == name), None)
            teile.append("%s%s%s" % (
                name, " (%d Seiten)" % seiten if seiten else "",
                " \u2013 Name bereinigt: %s" % ", ".join(hinweis) if hinweis else ""))
            print("[Upload] %s: %s Seiten" % (name, seiten),
                  file=sys.stderr, flush=True)

        # Die Oberflaeche kennt nur zwei Zustaende:
        # Gruenes Haken OHNE Text (2xx) - oder roter Kasten MIT Text (4xx/5xx).
        # Ein drittes
        # "laeuft gerade" gibt es nicht. Deshalb 425 statt 200: Ein gruenes
        # Haken behauptet "fertig", und genau das ist der Irrtum, den die
        # Meldung ausraeumen soll.
        self._json({"success": True, "error": None, "documents": [], "ki4ki_hinweis":
                    # Kurz halten. Die alte Fassung war 330 Zeichen lang
                    #   und erklaerte in fuenf Nebensaetzen, warum der Weg
                    #   so gewollt ist - das interessiert beim Hochladen
                    #   niemanden. Es bleibt, was der Mensch WISSEN MUSS.
                    ("\u2713 %s wurde angenommen und wird jetzt aufbereitet "
                     "(Seiten, Formeln, Abbildungen). Es erscheint "
                     "danach von selbst hier \u2013 bitte nicht erneut "
                     "hochladen." if len(teile) == 1 else
                     "\u2713 %s wurden angenommen und werden jetzt aufbereitet "
                     "(Seiten, Formeln, Abbildungen). Sie erscheinen "
                     "danach von selbst hier \u2013 bitte nicht erneut "
                     "hochladen.")
                    % ", ".join(teile)
                    # Gemischter Fall: manches angenommen, manches Dublette.
                    # Ohne diesen Satz verschwaenden die uebergangenen
                    # Dateien wortlos - der Mensch wartet dann auf ein
                    # Dokument, das nie kommt.
                    + ("" if not (doppelt or in_arbeit) else
                       " \u00dcbergangen, weil schon vorhanden oder in "
                       "Aufbereitung: %s."
                       % ", ".join(d[0] for d in (doppelt + in_arbeit)[:8]))},
                   code=200)

    def _bereich_neu(self):
        """Neuen Bereich anlegen lassen und ihn danach absichern.

        KI4KI-BEREICH-HEILEN. Das Anlegen wird unveraendert an AnythingLLM
        weitergereicht und die Antwort 1:1 zurueckgegeben - die Oberflaeche
        merkt nichts. ERST danach bekommt der frische Bereich die
        gepruef-ten Werte. Scheitert das, bleibt der Bereich eben blank;
        das Anlegen selbst ist nie gefaehrdet.
        """
        koerper = self._koerper()
        req = urllib.request.Request(ZIEL + self.path, data=koerper,
                                     method="POST")
        for k, v in self.headers.items():
            if k.lower() not in ("host", "content-length", "connection",
                                 "accept-encoding"):
                req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                status = r.status
                daten = r.read()
                kopf = [(k, v) for k, v in r.headers.items()
                        if k.lower() not in ("transfer-encoding",
                                             "connection", "content-length")]
        except urllib.error.HTTPError as e:
            status = e.code
            daten = e.read()
            kopf = [(k, v) for k, v in e.headers.items()
                    if k.lower() not in ("transfer-encoding",
                                         "connection", "content-length")]
        except Exception as e:
            self._oberflaeche_fehler(e)
            return
        self.send_response(status)
        for k, v in kopf:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(daten)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(daten)
        except Exception:
            pass
        # Antwort ist raus, Oberflaeche zufrieden - JETZT absichern.
        try:
            if status in (200, 201):
                w = (json.loads(daten or b"{}") or {}).get("workspace") or {}
                w = w[0] if isinstance(w, list) else w
                bereich_setzen((w or {}).get("slug"))
                bereich_ordner_anlegen((w or {}).get("slug"))
                # Ohne Ablage scheitert die Aufnahme dieses Bereichs
                # vollstaendig - nicht erst beim Abgleich in fuenf Minuten.
                ablage_sicherstellen((w or {}).get("slug"))
        except Exception:
            traceback.print_exc(file=sys.stderr)

    def _parse_mitschnitt(self, slug):
        """AnythingLLMs /parse normal durchreichen UND den Text der
        angehaengten Datei fuer die naechste Chat-Frage merken (Weg A)."""
        if not bereich_sichtbar("/api/workspace/%s" % slug, self.headers):
            self._bereich_abweisen()
            return
        laenge = int(self.headers.get("Content-Length") or 0)
        roh = self.rfile.read(laenge) if laenge else b""
        # ZUERST merken (vor der Antwort), damit die sofort folgende Chat-Frage
        # den Text garantiert schon vorfindet - kein Wettlauf.
        try:
            dateien = [(os.path.basename(n), b) for n, b in
                       _dateien_aus_formular(
                           roh, self.headers.get("Content-Type") or "")]
            if dateien:
                _schluessel = (slug, pruefprotokoll.pseudonym(
                    konto_aus_anfrage(self.headers)))
                _eintrag = anhang.merken(
                    _ANHANG, _schluessel, dateien, _tika_text,
                    haltbar=_ANHANG_HALTBAR, grenze=_ANHANG_MAX)
                if _eintrag:
                    print("[Anhang] %d Datei(en) angenommen fuer %s - jetzt "
                          "%d Dokument(e), %d Zeichen"
                          % (len(dateien), slug,
                             len(_eintrag["dokumente"]), _eintrag["roh_len"]),
                          file=sys.stderr, flush=True)
        except Exception:
            traceback.print_exc(file=sys.stderr)
        req = urllib.request.Request(ZIEL + self.path, data=roh, method="POST")
        for k, v in self.headers.items():
            if k.lower() not in ("host", "content-length", "connection",
                                 "accept-encoding"):
                req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                status = r.status
                daten = r.read()
                kopf = [(k, v) for k, v in r.headers.items()
                        if k.lower() not in ("transfer-encoding",
                                             "connection", "content-length")]
        except urllib.error.HTTPError as e:
            status = e.code
            daten = e.read()
            kopf = [(k, v) for k, v in e.headers.items()
                    if k.lower() not in ("transfer-encoding",
                                         "connection", "content-length")]
        except Exception as e:
            self._oberflaeche_fehler(e)
            return
        self.send_response(status)
        for k, v in kopf:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(daten)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(daten)
        except Exception:
            pass

    def _anhang_antwort(self, frage):
        """Weg A: Wurde gerade eine Datei an den Chat angehaengt, antworte
        direkt aus ihrem Text - kein Agent, keine Suche, keine Belege.
        True, wenn beantwortet."""
        m = re.match(r"^/api/(?:v1/)?workspace/([^/]+)", self.path or "")
        if not m:
            return False
        # je Bereich UND Konto - sonst beantwortet A's Anhang 20 Minuten lang B's Fragen
        eintrag = _ANHANG.get((m.group(1), pruefprotokoll.pseudonym(konto_aus_anfrage(self.headers))))
        if not eintrag or time.time() - eintrag["wann"] > _ANHANG_HALTBAR:
            return False
        if not bereich_sichtbar(self.path, self.headers):
            self._bereich_abweisen()
            return True
        if not (frage or "").strip():
            return False
        text = eintrag["text"]
        name = eintrag["name"]
        seit = time.time()
        eintrag["wann"] = seit   # solange gefragt wird, bleibt das Dokument aktiv
        # Das GANZE Dokument lesen UND die ECHTE Aufgabe erfuellen (nicht nur
        # zusammenfassen). Der Inhalt darf aufbereitet/gegliedert werden.
        _regel = ("Stuetze dich AUSSCHLIESSLICH auf das Dokument und erfinde "
                  "keine Inhalte. Du DARFST den vorhandenen Inhalt aber frei "
                  "aufbereiten, gliedern und in die gewuenschte Form bringen "
                  "(z.B. Praesentations-Gliederung, Stichpunkte, Tabelle).")
        try:
            st = mehrstufig.stuecke(text)
        except Exception:
            st = [text] if text else []
        if not st:
            return False
        try:
            if len(st) == 1:
                roh = (self._modell_fragen(
                    "%s\n\nAUFGABE: %s\n\nDOKUMENT (%s):\n%s"
                    % (_regel, frage, name, text)) or "").strip()
            else:
                _teile = []
                for _i, _s in enumerate(st, 1):
                    # heilen=False: dieser Teil wird nicht gezeigt,
                    #   sondern in den Zusammenfuehrungs-Auftrag
                    #   gesteckt - dort waere die Meldung nur Rauschen.
                    _t = self._modell_fragen(
                        mehrstufig.teil_auftrag(_s, name, _i, len(st)),
                        heilen=False)
                    _teile.append((_t or "").strip() or "[Teil nicht lesbar]")
                _zus = "\n\n".join("--- Teil %d ---\n%s" % (_i, _t)
                                    for _i, _t in enumerate(_teile, 1))
                roh = (self._modell_fragen(
                    "Unten stehen Zusammenfassungen ALLER %d Teile des Dokuments "
                    "(es wurde vollstaendig gelesen). %s\n\nAUFGABE: %s\n\n%s"
                    % (len(st), _regel, frage, _zus)) or "").strip()
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return False
        if not roh:
            return False
        _gelesen = ("Ganz gelesen."
                    if eintrag.get("roh_len", 0) <= len(text)
                    else "Nur der Anfang gelesen: die ersten %s von %s Zeichen, das Dokument ist sehr lang."
                         % ("{:,}".format(len(text)).replace(",", "."),
                            "{:,}".format(eintrag.get("roh_len", 0)).replace(",", ".")))
        roh = "*%s*\n\n%s" % (_gelesen, roh)
        roh += "\n\n---\n" + anhang.fusszeile(eintrag)
        self._festhalten("anhang", frage, roh)
        self._sende_strom([
            {"uuid": _neue_marke("anhang"), "type": "textResponseChunk",
             "textResponse": roh, "sources": [], "close": False,
             "error": False},
            {"uuid": _neue_marke("anhang"), "type": "textResponseChunk",
             "textResponse": "", "sources": [], "close": True,
             "error": False},
        ])
        print("[Anhang] direkt beantwortet aus '%s'" % eintrag["name"],
              file=sys.stderr, flush=True)
        return True

    def _meta_antwort(self, frage):
        """KI4KI-META: Begruessung/Selbstauskunft beantworten. True=erledigt."""
        f = (frage or "").strip()
        if not META_ANTWORT or not f:
            return False
        if _kann_frage(f):
            text = META_TEXT_KANN
        elif _META_GRUSS.match(f):
            text = _meta_gruss_text(f)
        else:
            return False
        self._festhalten("meta", frage, text)
        self._sende_strom([
            {"uuid": _neue_marke("meta"), "type": "textResponseChunk",
             "textResponse": text, "sources": [], "close": False,
             "error": False},
            {"uuid": _neue_marke("meta"), "type": "textResponseChunk",
             "textResponse": "", "sources": [], "close": True, "error": False},
        ])
        print("[Meta] Konversation beantwortet",
              file=sys.stderr, flush=True)
        return True

    def do_POST(self):
        _konto_merken(self.headers)
        _anmeldung_merken(self.headers)    # S2: Anmeldung zur Marke frisch halten (nur Speicher)
        pfad = self.path.split("?")[0]
        if ANSTOSS.match(pfad):
            # KI4KI-ANSTOSS-ROUTE: n8n stoesst die Verarbeitung an. Nur mit
            # Anmeldung - sonst koennte jeder im Netz Rechenlast ausloesen.
            if not angemeldet(self.headers):
                self._json({"ok": False, "fehler": "Nicht angemeldet."},
                           code=401)
                return
            try:
                laenge = int(self.headers.get("Content-Length") or 0)
                roh = self.rfile.read(laenge) if laenge else b""
                grund = (json.loads(roh or b"{}") or {}).get("grund") or ""
            except Exception:
                grund = ""
            ok, meldung = anstoss_ablegen(grund)
            print("[Anstoss] %s (%s)" % (meldung, grund[:60]),
                  file=sys.stderr, flush=True)
            self._json({"ok": ok, "meldung": meldung}, code=200 if ok else 500)
            return

        if pfad == "/rolle":
            self._rolle_route()
            return

        _wu = re.match(r"^/api/workspace/([^/]+)/update/?$", pfad)
        if _wu:
            # Einstellungen aus der Oberflaeche gespeichert: weiterreichen, dann
            # den Rollen-Abschnitt des Prompts in prompt.md uebernehmen.
            try:
                laenge = int(self.headers.get("Content-Length") or 0)
                koerper = self.rfile.read(laenge) if laenge else b""
            except Exception:
                koerper = b""
            self._letzter_status = 0
            self._weiterleiten("POST", koerper)
            if not (200 <= int(getattr(self, "_letzter_status", 0) or 0) < 300):
                return           # AnythingLLM hat abgelehnt (401/403) - nichts uebernehmen
            try:
                leib = json.loads(koerper or b"{}") or {}
                if isinstance(leib.get("openAiPrompt"), str):
                    _rolle_aus_oberflaeche(_wu.group(1), leib["openAiPrompt"])
                if leib.get("chatMode") in rolle.MODI:
                    konf = _bereich_konf(_wu.group(1))
                    konf.setdefault("rolle", {})["modus"] = leib["chatMode"]
                    _bereich_konf_schreiben(_wu.group(1), konf)
                    _MODUS_JE_BEREICH[_wu.group(1)] = (leib["chatMode"], time.time())
            except Exception:
                traceback.print_exc(file=sys.stderr)
            return

        # K2 (Leitfaden S. 123, 128): Daumen hoch/runter der Oberflaeche
        #   laeuft hier durch - mitschreiben, dann weiterreichen.
        _fb = FEEDBACK.match(pfad)
        if _fb:
            try:
                laenge = int(self.headers.get("Content-Length") or 0)
                koerper = self.rfile.read(laenge) if laenge else b""
            except Exception:
                koerper = b""
            try:
                _leib = json.loads(koerper or b"{}") or {}
                wert = _leib.get("feedback")
                _kommentar = str(_leib.get("kommentar") or "").strip()[:600]
                bewertung = ("hilfreich" if wert in (1, True, "1", "true") else
                             "nicht hilfreich" if wert in (-1, False, "-1", "false", 0, "0") else
                             "zurueckgenommen")
                letzte = None
                try:
                    for e in reversed(pruefprotokoll.alle_eintraege()):
                        if e.get("art") == "frage" and e.get("bereich") == _fb.group(1) and \
                                e.get("konto") == pruefprotokoll.pseudonym(pruefprotokoll.konto_aus(self.headers)):
                            letzte = e
                            break
                except Exception:
                    letzte = None
                pruefprotokoll.schreibe(
                    art="rueckmeldung",
                    konto=pruefprotokoll.pseudonym(pruefprotokoll.konto_aus(self.headers)),
                    bereich=_fb.group(1), chat_id=_fb.group(2), bewertung=bewertung,
                    text=_kommentar or None,
                    faden=(letzte or {}).get("faden"),
                    frage_original=(letzte or {}).get("frage_original"),
                    antwort=_antwort_auszug((letzte or {}).get("antwort"), 500) or None,
                    regel=(letzte or {}).get("regel"),
                    fundstellen=(letzte or {}).get("fundstellen"))
                print("[Rueckmeldung] %s in %s (Chat %s)" % (bewertung, _fb.group(1), _fb.group(2)),
                      file=sys.stderr, flush=True)
            except Exception:
                traceback.print_exc(file=sys.stderr)
            if _fb.group(2).startswith("-"):
                # Antwort der Anlage (nicht in AnythingLLMs Datenbank): Daumen ist notiert,
                # AnythingLLM kennt die Kennung nicht - selbst bestaetigen.
                self._json({"success": True, "error": None})
                return
            self._weiterleiten("POST", koerper)
            return

        if CHAT.match(pfad):
            chat_gemeldet()
            self._besitzt_sperre = None
            self._json_weg = False
            self._vektor_wunsch = None
            self._eingang = time.monotonic()
            self._angekommen = time.time()
            self._anfrage = os.urandom(6).hex()
            self._werkzeugaufrufe = []       # die Verbindung bleibt offen, das Griff-Objekt auch
            self._schreibsperre = threading.Lock()
            self._leitung_weg = False
            _chat_zaehlen(+1)        # jede Chatanfrage, auch ohne Sperre (Spec 1.3)
            try:
                self._chat()
            finally:
                try:
                    self._sperre_loesen()
                finally:
                    _chat_zaehlen(-1)
            return
        if CHAT_JSON.match(pfad):
            chat_gemeldet()
            self._besitzt_sperre = None
            self._json_weg = True
            self._vektor_wunsch = None
            self._eingang = time.monotonic()
            self._angekommen = time.time()
            self._anfrage = os.urandom(6).hex()
            self._werkzeugaufrufe = []       # die Verbindung bleibt offen, das Griff-Objekt auch
            self._schreibsperre = threading.Lock()
            self._leitung_weg = False
            _chat_zaehlen(+1)        # jede Chatanfrage, auch ohne Sperre (Spec 1.3)
            try:
                self._chat_json()
            finally:
                try:
                    self._sperre_loesen()
                finally:
                    _chat_zaehlen(-1)
            return
        mp = PARSE.match(pfad)
        if mp:
            self._parse_mitschnitt(mp.group(1))
            return
        m = UPLOAD.match(pfad)
        if m:
            self._upload(m.group(1))
            return
        if ERSTELLEN.match(pfad) and BEREICH_HEILEN and API_SCHLUESSEL:
            self._bereich_neu()
            return
        self._weiterleiten("POST")

    def do_PUT(self):
        self._weiterleiten("PUT")

    def do_DELETE(self):
        # KI4KI-LOESCHEN aus der Oberflaeche: Der Papierkorb im Dokumente-
        # Dialog loescht in AnythingLLM die Textfassung - die eigenen Spuren
        # (Archiv-PDF, Katalog, Vormerkliste, Vorrat) zieht die Anlage danach
        # selbst nach. Kein zweiter Handgriff mehr.
        if LOESCH_WACHE and _LOESCH_UI.match(self.path or ""):
            if not angemeldet(self.headers):
                self._fehler(401, "Nicht angemeldet.")
                return
            koerper = self._koerper()
            try:
                names = (json.loads(koerper or b"{}") or {}).get("names") or []
            except Exception:
                names = []
            wurzel = os.path.realpath(BESTAND_ORDNER)
            vorher = []
            for n in names:
                p = os.path.realpath(os.path.join(BESTAND_ORDNER, str(n)))
                if p.startswith(wurzel + os.sep) and os.path.exists(p):
                    vorher.append(n)
            self._weiterleiten("DELETE", koerper=koerper)
            try:
                _nach_ui_loeschung(vorher)
            except Exception:
                traceback.print_exc(file=sys.stderr)
            return
        # Einzelnen Faden loeschen: erst AnythingLLM, dann unsere Haelfte.
        _fl = FADEN_LOESCHEN.match((self.path or "").split("?")[0])
        if _fl:
            self._weiterleiten("DELETE")
            try:
                _weg = _nachtrag_vergessen(["%s|%s" % (_fl.group(1), _faden_teil(_fl.group(2)))])
                if _weg:
                    print("[Nachtrag] Faden geloescht: %d eigene Antworten verworfen"
                          % _weg, file=sys.stderr, flush=True)
            except Exception:
                traceback.print_exc(file=sys.stderr)
            return
        # Mehrere Faeden auf einmal (Oberflaeche: Auswahl loeschen).
        _fm = FAEDEN_LOESCHEN.match((self.path or "").split("?")[0])
        if _fm:
            koerper = self._koerper()
            try:
                _slugs = (json.loads(koerper or b"{}") or {}).get("slugs") or []
            except Exception:
                _slugs = []
            self._weiterleiten("DELETE", koerper=koerper)
            try:
                _weg = _nachtrag_vergessen(
                    ["%s|%s" % (_fm.group(1), _faden_teil(str(s))) for s in _slugs])
                if _weg:
                    print("[Nachtrag] %d Faeden geloescht: %d eigene Antworten verworfen"
                          % (len(_slugs), _weg), file=sys.stderr, flush=True)
            except Exception:
                traceback.print_exc(file=sys.stderr)
            return
        _wl = BEREICH_LOESCHEN.match((self.path or "").split("?")[0])
        if _wl:
            self._weiterleiten("DELETE")
            try:
                _weg = _nachtrag_bereich_vergessen(_wl.group(1))
                if _weg:
                    print("[Nachtrag] Bereich geloescht: %d eigene Antworten verworfen"
                          % _weg, file=sys.stderr, flush=True)
                # Kurz warten, bis AnythingLLM den Bereich wirklich entfernt hat,
                # dann den Ordner pruefen - leer weg, sonst melden.
                threading.Timer(3.0, bereich_ordner_aufraeumen, args=(_wl.group(1),)).start()
                _BEREICHE_ABGLEICH[0] = 0.0
            except Exception:
                traceback.print_exc(file=sys.stderr)
            return
        self._weiterleiten("DELETE")

    def do_PATCH(self):
        self._weiterleiten("PATCH")

    def do_OPTIONS(self):
        self._weiterleiten("OPTIONS")



def _mitlesen(roh, hoechstens=320):
    """Der entstehende Text, gekuerzt fuer die Statuszeile.

    KI4KI-MITLESEN-FN. Gezeigt wird das ENDE des Textes: Dort schreibt das
    Modell gerade, und dort will man hinsehen. Vorne steht eine Andeutung,
    dass es weitergeht.

    Absaetze werden zu Leerzeichen - eine Statuszeile ist einzeilig, und
    Umbrueche wuerden sie zerreissen.
    """
    t = " ".join((roh or "").split())
    # Der Text ist noch ungeprueft - das steht davor.
    vor = "Entwurf, wird noch geprüft: "
    if len(t) <= hoechstens:
        return vor + t
    return vor + "… " + t[-hoechstens:]

def bilanzzeile(pruefungen, rohtext=""):
    """Bilanz plus Erklaerung, was die Woerter bedeuten.

    Ohne Erklaerung liest sich "nur teilweise belegt" wie eine Aussage
    ueber die FORSCHUNG. Gemeint ist die Pruefung dieser Anlage.

    rohtext dient nur dazu, den Agentenmodus zu erkennen: Dort fehlen
    Belege nicht, weil nichts zu finden waere, sondern weil gar nicht
    gesucht wurde.
    """
    z = veredeln.bilanz(pruefungen)
    if not sum(z.values()):
        # HIER geht es raus, wenn es GAR KEINE Zitatpruefungen gab -
        #   und das ist der haeufige Fall. Die Abbildungen muessen also
        #   auch auf DIESEM Weg angehaengt werden, nicht nur unten.
        if AGENT_MARKER in (rohtext or ""):
            return _mit_abbildungen(HINWEIS_AGENT, pruefungen, rohtext)
        return _mit_abbildungen(HINWEIS_OHNE, pruefungen, rohtext)
    # Auf einen Satz gekuerzt. Vorher stand hier
    #   "2 woertlich im Original gefunden · 1 ohne Fundstelle" - das liest
    #   sich wie ein Widerspruch, wenn man nicht weiss, dass es um zwei
    #   VERSCHIEDENE Zitate geht: Wie kann etwas gefunden sein, aber ohne
    #   Fundstelle? Verwirrend.
    gesamt = sum(z.values())
    gefunden = z["woertlich"] + z["geglaettet"]
    zeilen = ["---", "",
              "**Belegprüfung:** %d von %d Zitat%s im Original "
              "wiedergefunden." % (gefunden, gesamt,
                                   "en" if gesamt != 1 else ""),
              ""]
    # Nur wenn etwas nicht stimmt, und dann konkret.
    offen = z["teilweise"] + z["ungedeckt"] + z["zu_kurz"]
    if offen:
        zeilen += ["*⚠ %d Zitat%s nicht oder nur teilweise im Original gefunden. "
                   "Die Aussage kann trotzdem stimmen.*"
                   % (offen, "e" if offen != 1 else ""), ""]

    return _mit_abbildungen("\n".join(zeilen) + "\n" + HINWEIS,
                            pruefungen, rohtext)


def _seiten_aus_text(text):
    """(Dokument, Seite) aus den Quellenangaben im Antworttext.

    Die ZITAT-PRUEFUNGEN sind oft LEER - dann hat das Modell zwar
      Quellen genannt, aber nichts woertlich zitiert. Die Seiten stehen
      trotzdem im Text: "(DS-00-000, S. 52)". Das ist ohnehin die
      richtige Quelle: genau die Seiten, auf die die Antwort verweist.
    """
    raus = []
    for m in re.finditer(r"\*?([A-Za-z0-9][\w.\- ]{2,40}?)\*?,\s*S\.\s*(\d{1,4})",
                         text or ""):
        name, seite = m.group(1).strip(), m.group(2)
        try:
            raus.append((name, int(seite)))
        except ValueError:
            pass
    return raus


def _mit_abbildungen(text, pruefungen, rohtext):
    """Abbildungen anhaengen - EINE Stelle fuer ALLE Ausgaenge.

    Vorher haing das an einem der beiden Ausgaenge von bilanzzeile().
      Der andere - der ohne Zitatpruefungen, also der haeufige - lief
      daran vorbei. Eine Ergaenzung an EINEM Weg ist keine Ergaenzung.
    """
    zusatz = _abbildungen_zeigen(pruefungen, rohtext)
    return text + ("\n".join(zusatz) if zusatz else "")


# Nur Saetze mit VERNEINUNG ("kann keine", "nicht moeglich"): "Das Diagramm
# kann die Verteilung zeigen" ist eine Sachaussage und bleibt stehen.
_LEUGNUNG = re.compile(
    r"[^.\n]*\b(?:ich|es|mir)\b[^.\n]*\b(?:kann|können|ist|sind)\b[^.\n]*"
    r"\b(?:keine?|kein|nicht)\b[^.\n]*"
    r"\b(?:Bild(?:er)?|Grafik(?:en)?|Diagramm(?:e)?|Abbildung(?:en)?)\b"
    r"[^.\n]*\.\s*", re.I)


def ohne_bildleugnung(text, hat_bilder):
    """Saetze wie "Ich kann keine Bilder anzeigen" streichen - wenn die
    Anlage gerade Bilder anhaengt. Sonst steht die Leugnung direkt ueber
    dem Bild, und der Leser haelt die Anlage fuer kaputt."""
    if not hat_bilder:
        return text
    return _LEUGNUNG.sub("", text or "")


def _abbildungen_zeigen(pruefungen, rohtext="", hoechstens=2):
    """Abbildungen der belegten Seiten als Markdown-Bilder.

    Es wird nur die ADRESSE eingesetzt, nichts erzeugt. Freistellen
      kostet ein bis drei Sekunden je Seite; zwei Bilder wuerden jede
      Antwort entsprechend verzoegern. Das Bild holt der Browser,
      waehrend der Mensch schon liest.

    Hoechstens zwei. Bei sechs Fundstellen waeren es sechs Vollbilder,
      und die Antwort selbst waere nicht mehr zu finden.
    """
    from urllib.parse import quote
    # AUSDRUECKLICHER BILDWUNSCH ("zeig mir ein Diagramm", "Bild 2.1"):
    #   Dann reichen die belegten Seiten nicht - die Suche liefert zu so
    #   einer Frage Vorwort und Inhaltsverzeichnis, und dort gibt es keine
    #   Bilder. Stattdessen die Seiten mit Bildunterschriften im Dokument
    #   suchen (bei einer Nummer genau diese), und bis zu drei zeigen.
    anfrage = getattr(_ANFRAGE, "frage", "") or ""
    bildwunsch = bool(_BILDWUNSCH.search(anfrage))
    if bildwunsch:
        hoechstens = max(hoechstens, 3)
    gesehen, raus, titel_reihe = set(), [], []
    kandidaten = []
    for p in pruefungen or []:
        if p.get("urteil") == "zu_kurz":
            continue
        seiten = p.get("seiten") or []
        s = seiten[0] if isinstance(seiten, (list, tuple)) and seiten else seiten
        if p.get("doku") and s:
            kandidaten.append((p["doku"], s))
    kandidaten += _seiten_aus_text(rohtext)
    if bildwunsch:
        try:
            kandidaten = _abbildungs_seiten(
                anfrage, kandidaten,
                getattr(_ANFRAGE, "namen", None) or []) + kandidaten
        except Exception:
            traceback.print_exc(file=sys.stderr)
    for doku, seite in kandidaten:
        # Frueher nur zu GEPRUEFTEN Zitaten. Zu streng: Eine Antwort
        #   ohne woertliche Zitate ("Diese Antwort
        #   enthaelt keine Zitate") - also kam auch kein Bild, obwohl die
        #   genannten Seiten Abbildungen tragen. Wenn eine Seite genannt
        #   ist und dort eine Abbildung steht, gehoert sie gezeigt; ob das
        #   Zitat geprueft ist, sagt der Text daneben ohnehin.
        try:
            seite = int(seite)
        except (TypeError, ValueError):
            continue
        if not doku or seite < 1:
            continue
        schluessel = (doku, seite)
        if schluessel in gesehen:
            continue
        gesehen.add(schluessel)
        # NUR wenn es dort wirklich eine Abbildung gibt. Sonst liefert
        #   die Route 404 und im Chat steht ein KAPUTTES Bildsymbol -
        #   schlimmer als gar kein Bild. Die Pruefung ist billig (0,04-0,6 s,
        #   ohne Rendern); das teure Rendern macht weiter der Browser.
        try:
            import abbildung
            pfad = PDFS.get(_pdf_schluessel(doku) or "")
            if not pfad or not abbildung.hat_abbildung(pfad, seite):
                continue
        except Exception:
            continue
        # KLICKBAR: Das Bild in einen Link auf die Quellseite
        #   wickeln - auch die Bilder sollen verlinkt sein.
        _dq = quote(str(doku), safe="")
        _titel = assistent._titel_saubern(doku)
        if _titel not in titel_reihe:
            titel_reihe.append(_titel)
        raus.append("[![Abbildung aus %s, Seite %d]"
                    "(/abbildung?dok=%s&seite=%d)](/stelle?dok=%s&seite=%d)"
                    % (_titel, seite, _dq, seite, _dq, seite))
        if len(raus) >= hoechstens:
            break
    if not raus:
        return []
    _aus = (", ".join(titel_reihe[:-1]) + " und " + titel_reihe[-1]) if len(titel_reihe) > 1 else titel_reihe[0]
    kopf = ("*Abbildungen aus %s:*" % _aus if bildwunsch
            else "*Abbildungen von den belegten Seiten:*")
    return ["", kopf, ""] + raus + [""]


# Schreibvarianten tolerieren: Gemessen "Zeig mir das erste Diagram" (ein m)
#   fiel durch und landete in der Bestandsliste.
_BILDWORT = (r"(?:bild(?:er)?|abbildung(?:en)?|abb\.?|diagram\w*|gra(?:f|ph)ik\w*|"
             r"schaubild\w*|figur\w*|figure|fig\.|skizze\w*|zeichnung\w*)")
_BILDWUNSCH = re.compile(r"\b(?:zeig\w*|" + _BILDWORT + r")\b", re.I)
_BILDNUMMER = re.compile(
    r"\b(?:bild|abbildung|abb\.?|figure|fig\.?)\s*(\d{1,2}(?:[.\-]\d{1,3})?)", re.I)
_BILDUNTERSCHRIFT = re.compile(
    r"^\s*(?:Bild|Abbildung|Abb\.|Figure|Fig\.)\s*\d{1,2}(?:[.\-]\d{1,3})?\b",
    re.I | re.M)


# Ausdruecklicher Wunsch, ein Bild zu SEHEN - nicht eine Sachfrage, in der
# ein Diagramm vorkommt ("Welche Mischertypen zeigt das Diagramm?" bleibt
# eine Fachfrage). Deshalb am Satzanfang verankert; eine genannte Bildnummer
# zaehlt immer.
_BILD_ZEIGEN = re.compile(
    r"^\s*(?:"
    r"welche\s+(?:bilder|abbildungen|diagramme|grafiken|graphiken|schaubilder|skizzen)\b|"
    r"(?:zeig\w*\b|kannst\s+du\b|könntest\s+du\b|koenntest\s+du\b|"
    r"gibt\s+es\b|hast\s+du\b|habt\s+ihr\b|"
    r"ich\s+(?:möchte|moechte|will|würde\s+gern\w*|wuerde\s+gern\w*)\b)"
    r"[^?]*?\b" + _BILDWORT + r")", re.I)


_BILDWOERTER = ("bild", "bilder", "abbildung", "abbildungen", "diagramm",
                "diagramme", "grafik", "grafiken", "graphik", "schaubild",
                "skizze", "zeichnung", "figur", "figure", "chart", "picture",
                "image", "graph", "plot")
_ZEIGWOERTER = ("zeig", "zeige", "zeigen", "zeigst", "anzeigen", "sehen",
                "show", "display")
_FRAGEWOERTER = ("kannst", "könntest", "koenntest", "gibt", "gibts", "hast",
                 "habt", "can", "could")


def _unscharf(wort, liste, mindest=0.8, minlaenge=4):
    """Tippfehler-tolerant: 'diagrm', 'abbildng', 'zeg mir'."""
    import difflib
    w = wort.lower()
    if len(w) < minlaenge:
        return False
    return any(difflib.SequenceMatcher(None, w, z).ratio() >= mindest
               for z in liste)


def _ist_bildwunsch(frage):
    """Bildwunsch erkennen - in drei Stufen.

    1. Regel (klare Formen, genannte Bildnummer).
    2. Unscharf: Tippfehler und Fremdwoerter ('Zeig mir ein Diagrm',
       'show me a picture') - Wortvergleich, ohne Modell.
    3. Kleines Modell als Ja/Nein-Instanz, wenn ein Zeig-Verb da ist, aber
       kein Bildwort erkannt wurde - fuer alles, was Regeln nicht ahnen.
    Sachfragen, in denen ein Diagramm nur vorkommt ("Welche Typen zeigt
      das Diagramm?"), bleiben in allen drei Stufen Fachfragen.
    """
    f = frage or ""
    if _BILDNUMMER.search(f) or _BILD_ZEIGEN.search(f):
        return True
    woerter = re.findall(r"[A-Za-zÄÖÜäöüß]+", f)
    if not woerter:
        return False
    # Das Zeig- oder Frageverb muss VORN stehen (Befehl/Frage an die Anlage:
    # "Zeig mir ...", "Kanst du mir ..."). Ein "zeigt" mitten im Satz
    # ("Welche Typen zeigt das Diagramm?") ist eine Sachfrage. Tippfehler
    # sind in beiden Verben erlaubt.
    zeig_vorn = (_unscharf(woerter[0], _ZEIGWOERTER, 0.75, 3)
                 or _unscharf(woerter[0], _FRAGEWOERTER, 0.75, 3))
    bildwort = any(_unscharf(w, _BILDWOERTER) for w in woerter)
    if zeig_vorn and bildwort:
        return True
    if zeig_vorn and not bildwort:
        try:
            return bool(assistent.netz_bildwunsch(f))
        except Exception:
            return False
    return False


def _andere_abbildungsnummer(doku, gezeigt=()):
    """Eine Abbildungsnummer, die im Dokument wirklich als Unterschrift
    steht - moeglichst eine, die die Antwort noch nicht zeigt. Sonst None."""
    try:
        seiten = _seitentexte_pdf(_pdf_schluessel(doku)) or []
    except Exception:
        return None
    schon = " ".join(gezeigt or ())
    erste = None
    for seitentext in seiten:
        for m in re.finditer(r"(?m)^\s*(?:Bild|Abbildung|Abb\.?|Figure|Fig\.?)\s*"
                             r"(\d{1,2}(?:[.\-]\d{1,3})?)\b", seitentext or ""):
            nr = m.group(1)
            erste = erste or nr
            if not re.search(r"(?:Bild|Abbildung|Abb\.?|Figure|Fig\.?)\s*%s(?![\d.])"
                             % re.escape(nr), schon, re.I):
                return nr
    return erste


def _bildunterschrift(seitentext, nummer=None):
    """Die Bildunterschrift auf der Seite - zu einer Nummer oder die erste."""
    muster = (r"(?m)^\s*((?:Bild|Abbildung|Abb\.?|Figure|Fig\.?)\s*%s(?![\d.])[^\n]*)"
              % re.escape(nummer.replace("-", ".")) if nummer
              else r"(?m)^\s*((?:Bild|Abbildung|Abb\.?|Figure|Fig\.?)\s*\d{1,2}(?:[.\-]\d{1,3})?\b[^\n]*)")
    m = re.search(muster, seitentext or "", re.I)
    if not m:
        return ""
    zeile = re.sub(r"\s+", " ", m.group(1)).strip()
    # Umbrochene Unterschrift: die Folgezeile gehoert oft noch dazu.
    rest = (seitentext or "")[m.end():].split("\n", 2)
    if len(rest) > 1 and rest[1].strip() and not re.match(
            r"^\s*(?:Bild|Abbildung|Abb\.?|Figure|Fig\.?|\d)", rest[1]) \
            and not zeile.endswith((".", ":")) and len(zeile) < 90:
        zeile += " " + re.sub(r"\s+", " ", rest[1]).strip()
    return zeile[:300]


def _abbildungs_seiten(anfrage, kandidaten, namen):
    """Seiten mit Abbildungen fuer einen ausdruecklichen Bildwunsch.

    Reihenfolge der Dokumente: erst die aus Belegen/Nennungen, dann die
    Quellen der Suche. Bei "Bild 2.1" genau diese Unterschrift - und zwar
    am ZEILENANFANG (die Unterschrift steht bei der Abbildung; "siehe Bild
    2.1" im Fliesstext steht woanders). Ohne Nummer: alle Seiten mit einer
    Bildunterschrift. Nur EIN Dokument, sonst wird es ein Bilderbuch.
    """
    dokus = []
    for d, _ in kandidaten:
        if d and d not in dokus:
            dokus.append(d)
    for n in namen:
        s = n[:-3] if n.endswith(".md") else n
        if s not in dokus:
            dokus.append(s)
    gewuenscht = _BILDNUMMER.search(anfrage)
    for doku in dokus[:3]:
        schluessel = _pdf_schluessel(doku)
        if not schluessel:
            continue
        try:
            seiten = _seitentexte_pdf(schluessel) or []
        except Exception:
            continue
        if gewuenscht:
            nr = re.escape(gewuenscht.group(1).replace("-", "."))
            muster = re.compile(
                r"(?m)^\s*(?:Bild|Abbildung|Abb\.?|Figure|Fig\.?)\s*" + nr
                + r"(?![\d.])", re.I)
            lose = re.compile(
                r"\b(?:Bild|Abbildung|Abb\.?|Figure|Fig\.?)\s*" + nr
                + r"(?![\d.])", re.I)
            genau = [i for i, t in enumerate(seiten, 1) if muster.search(t or "")]
            treffer = genau or [i for i, t in enumerate(seiten, 1)
                                if lose.search(t or "")]
        else:
            treffer = [i for i, t in enumerate(seiten, 1)
                       if _BILDUNTERSCHRIFT.search(t or "")]
        if treffer:
            return [(schluessel, i) for i in treffer[:12]]
    return []


HINWEIS = ("\n*Klick auf eine Fundstelle zeigt die Stelle im Original. "
           "Antworten können Fehler enthalten.*\n")

# Kam gar kein Zitat in der Antwort vor, wurde auch nichts geprueft. Das muss
# dastehen, sonst verspricht die Anlage eine Sicherheit, die sie nicht hat.
HINWEIS_OHNE = ("\n*Kein wörtliches Zitat in dieser Antwort, deshalb nichts gegen "
                "das Original geprüft. Verlinkte Seitenangaben öffnen die Seite "
                "im Original. Antworten können Fehler enthalten.*\n")

# AnythingLLM kann in einen Agentenmodus wechseln. Dort wird nicht in den
# Dokumenten gesucht - es kommt also weder eine Antwort aus dem Bestand
# noch ein Beleg. Der Faden bleibt in diesem Zustand, bis jemand /exit
# tippt. Ohne diesen Hinweis sieht das aus wie eine Wissensluecke.
AGENT_MARKER = "Swapping over to agent chat"
HINWEIS_AGENT = (
    "\n> ⚠️ **Dieser Gesprächsfaden läuft im Agentenmodus.** In diesem Modus "
    "durchsucht die Anlage die Dokumente nicht — es gibt daher weder eine "
    "Antwort aus dem Bestand noch Belege.\n>\n"
    "> Zurück zur geprüften Antwort: **`/exit`** eingeben oder einen neuen "
    "Gesprächsfaden beginnen.\n")


def main():
    global BESTAND, ZIEL
    p = argparse.ArgumentParser(description="Belegpruefung vor AnythingLLM")
    p.add_argument("--port", type=int, default=3000)
    p.add_argument("--ziel", default=ZIEL)
    p.add_argument("--adresse", default="0.0.0.0")
    a = p.parse_args()
    ZIEL = a.ziel.rstrip("/")

    veredeln.SEITENPRUEFER = seite_pruefen
    print("gemerkte gepruefte Antworten: %d" % gedaechtnis_laden(), flush=True)
    print("lade Quellbestand ...", flush=True)
    _hier = os.path.dirname(os.path.abspath(__file__))
    for _name, _pfad in (("Gespraechs-Nachtraege", NACHTRAG_DATEI),
                         ("Beleg-Marken", ZUGANG_DATEI),
                         ("Dokumentzugaenge", _DOKZUGANG_DATEI),
                         ("Protokoll", pruefprotokoll.ORDNER),
                         ("Wortverzeichnis", os.environ.get("KI4KI_WORTVERZEICHNIS") or ""),
                         ("Zusammenfassungs-Speicher", getattr(mehrstufig, "SPEICHER", "")),
                         ("Faden-Gedaechtnis", getattr(assistent, "GEDAECHTNIS_DATEI", ""))):
        if _pfad and os.path.abspath(_pfad).startswith(_hier + os.sep):
            print("⚠ ZUSTAND IM CONTAINER: %s liegt unter %s - geht beim "
                  "naechsten Neubau verloren. Im Compose per Umgebungs-"
                  "variable ins Daten-Volume legen." % (_name, _pfad),
                  file=sys.stderr, flush=True)
    BESTAND = veredeln.Bestand()
    if LOESCH_WACHE and API_SCHLUESSEL:
        threading.Thread(target=_loesch_wache, daemon=True).start()
        print("Loesch-Wache: <bereich>/loeschen/ wird jede Minute geleert", flush=True)
    elif LOESCH_WACHE:
        print("Loesch-Wache AUS: kein KI4KI_API_KEY", flush=True)
    BESTAND._rohtext()
    print("  %d Dokumente, %d Quell-PDFs" % (len(BESTAND.titel()),
                                             pdfs_einlesen()), flush=True)
    # Beim Start festhalten, WIE protokolliert wird, und abgelaufene
    # Tagesdateien wegraeumen. Ohne den ersten Eintrag laesst sich spaeter
    # nicht unterscheiden, ob eine Luecke im Protokoll eine Luecke ist oder
    # eine abgeschaltete Aufzeichnung.
    try:
        pruefprotokoll.einstellungen_festhalten()
        weg = pruefprotokoll.aufraeumen()
        print("Protokoll: %s, %d Tage Aufbewahrung%s"
              % ("an" if pruefprotokoll.EINSTELLUNG["an"] else "AUS",
                 pruefprotokoll.EINSTELLUNG["tage"],
                 ", %d Tage abgelaufen entfernt" % len(weg) if weg else ""),
              flush=True)
    except Exception:
        traceback.print_exc(file=sys.stderr)

    _arbeitet_leeren()          # Sperren eines frueheren Laufs gelten nicht mehr
    _bestand_anbinden()         # Katalog-Hintergrund wartet auf laufende Fragen
    srv = ThreadingHTTPServer((a.adresse, a.port), Griff)
    print("Pruef-Proxy auf http://%s:%d  ->  %s" % (a.adresse, a.port, ZIEL),
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbeendet")


if __name__ == "__main__":
    main()
