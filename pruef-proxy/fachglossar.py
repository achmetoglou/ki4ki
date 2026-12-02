"""Fachglossar deutsch -> englisch fuer Kunststoff-Kennwerte und Pruefungen.

DER ANLASS (Pruef-Sets 11/2026): Deutsche Frage, englisches Datenblatt.
   seiten_lesen suchte "durchs, dielek, warmea, warmef" - im Datenblatt stehen
   "Dielectric Strength", "Dielectric Constant", "Coefficient of Linear Thermal
   Expansion", "Heat Deflection Temperature". 0 Treffer, Antwort "nicht gefunden".

Hier: eine feste, gepflegte Liste. Kein Modell, kein Netz, keine Uebersetzung
auf Verdacht - ein Wort ohne Eintrag bleibt deutsch. Die englischen Formen
kommen nur als WEITERE Formen zum deutschen Suchwort dazu ("zugfes|tensile
strength"), und nur bei Dokumenten, die laut Katalog englisch oder gemischt
sind (oder ohne Sprachangabe und mit englischem Text).

Schluessel: "=" vorn heisst nur das Wort selbst mit Beugung ("Härte", nicht
"Härter"); sonst trifft der Schluessel als Wortanfang ("Zugfestigkeitswerte")
und ab acht Zeichen auch als Grundwort ("Verarbeitungsschwindung"). Der
laengste passende Schluessel gewinnt ("Kriechstromfestigkeit" vor "Kriechen").
"""
import re
import unicodedata

# (deutsche Schluessel, englische Formen) - beide durch "|" getrennt.
EINTRAEGE = (
    # Mechanik, Zug/Biegung/Druck
    ("Zugfestigkeit|Höchstzugspannung", "tensile strength|ultimate tensile|tensile stress at max"),
    ("Bruchspannung|Reißfestigkeit", "stress at break|breaking stress|strength at break"),
    ("Streckspannung|Streckgrenze|Fließspannung", "yield stress|stress at yield|yield strength"),
    ("Streckdehnung", "strain at yield|elongation at yield|yield strain"),
    ("Bruchdehnung|Reißdehnung", "elongation at break|strain at break|ultimate elongation"),
    ("E-Modul|Zug-E-Modul|Zugmodul|Elastizitätsmodul", "tensile modulus|young s modulus|modulus of elasticity|elastic modulus"),
    ("Biegefestigkeit", "flexural strength|bending strength|flexural stress"),
    ("Biegemodul|Biege-E-Modul", "flexural modulus|bending modulus|modulus in flexure"),
    ("Druckfestigkeit", "compressive strength|compression strength"),
    ("Druckmodul|Druck-E-Modul", "compressive modulus|compression modulus"),
    ("Schubmodul", "shear modulus"),
    ("Scherfestigkeit|Schubfestigkeit", "shear strength"),
    ("Querkontraktionszahl|Poissonzahl", "poisson s ratio|poisson ratio"),
    ("Zugversuch|Zugprüfung|Zugpruefung", "tensile test|tensile properties"),
    ("Biegeversuch|Biegeprüfung|Biegepruefung", "flexural test|flexural properties|bending test"),
    ("Druckversuch", "compression test|compressive properties"),
    ("=Festigkeit", "strength"),
    ("=Steifigkeit", "stiffness"),
    ("=Dehnung", "strain|elongation"),
    ("=Spannung", "stress"),
    # Zaehigkeit, Schlag, Haerte
    ("Schlagzähigkeit|Schlagzaehigkeit|Schlagbiegefestigkeit", "impact strength|impact resistance|unnotched"),
    ("Kerbschlag|Kerbschlagzähigkeit|Kerbschlagzaehigkeit", "notched impact|notched charpy|notched izod|impact strength"),
    ("Schlagversuch|Schlagprüfung|Schlagpruefung", "impact test|impact properties"),
    ("Durchstoßversuch|Durchstoß", "puncture|multiaxial impact|dart impact"),
    ("Bruchzähigkeit|Bruchzaehigkeit", "fracture toughness"),
    ("=Zähigkeit|=Zaehigkeit", "toughness"),
    ("=Härte|=Haerte", "hardness"),
    ("Shorehärte|Shorehaerte", "shore hardness|shore a|shore d"),
    ("Kugeldruckhärte|Kugeldruckhaerte", "ball indentation hardness|ball indentation"),
    # Langzeit
    ("Kriechen|Kriechverhalten|Kriechmodul|Kriechversuch|Kriechdehnung|Kriechneigung", "creep"),
    ("Zeitstandfestigkeit|Zeitstand", "creep rupture|stress rupture|long term strength"),
    ("Ermüdung|Ermuedung|Dauerfestigkeit|Wechselfestigkeit|Dauerschwingfestigkeit", "fatigue|endurance limit"),
    ("Spannungsrissbeständigkeit|Spannungsrissbestaendigkeit|Spannungsrissbildung|Spannungsriss",
     "environmental stress cracking|stress cracking|stress crack| esc "),
    ("Wärmealterung|Waermealterung", "heat aging|heat ageing|thermal aging|thermal ageing"),
    ("Alterung", "aging|ageing"),
    ("Bewitterung|Witterungsbeständigkeit|Witterungsbestaendigkeit", "weathering|weather resistance"),
    ("UV-Beständigkeit|UV-Bestaendigkeit|UV-Stabilität", "uv resistance|uv stability"),
    ("Chemikalienbeständigkeit|Chemikalienbestaendigkeit|Medienbeständigkeit|Medienbestaendigkeit",
     "chemical resistance"),
    ("Hydrolysebeständigkeit|Hydrolysebestaendigkeit|Hydrolyse", "hydrolysis"),
    ("Abrieb|Verschleiß", "abrasion|wear"),
    ("Reibungskoeffizient|Reibwert|Reibungszahl|Reibung", "coefficient of friction|friction"),
    # Physik, Dichte, Schmelze
    ("Dichte", "density|specific gravity"),
    ("Rohdichte|Schüttdichte|Schuettdichte", "bulk density|apparent density"),
    ("Schmelzindex|Schmelzflussrate|Schmelze-Massefließrate|Massefließrate",
     "melt flow rate|melt flow index|melt mass flow rate| mfr | mfi "),
    ("Schmelzvolumenrate|Schmelze-Volumenfließrate|Volumenfließrate",
     "melt volume rate|melt volume flow rate| mvr "),
    ("Schmelzviskosität|Schmelzviskositaet", "melt viscosity"),
    ("Viskositätszahl|Viskositaetszahl", "viscosity number"),
    ("Viskosität|Viskositaet", "viscosity"),
    ("Rheologie", "rheology|rheological"),
    ("Molmasse|Molekulargewicht|Molmassenverteilung", "molecular weight|molar mass|molecular mass"),
    ("Wasseraufnahme", "water absorption"),
    ("Feuchteaufnahme|Feuchtigkeitsaufnahme", "moisture absorption"),
    ("Feuchtegehalt|Restfeuchte|Wassergehalt|Feuchtigkeitsgehalt", "moisture content|water content|residual moisture"),
    ("Schwindung|Formschwindung|Verarbeitungsschwindung", "shrinkage"),
    ("Nachschwindung", "post shrinkage|post mold shrinkage|post mould shrinkage"),
    ("Verzug", "warpage|warping"),
    ("Füllstoffgehalt|Fuellstoffgehalt", "filler content"),
    ("Glasfasergehalt|Fasergehalt", "glass fiber content|glass fibre content|fiber content|fibre content"),
    ("Aschegehalt|Glührückstand|Gluehrueckstand", "ash content"),
    # Thermik
    ("Wärmeformbeständigkeit|Waermeformbestaendigkeit|Formbeständigkeit|Formbestaendigkeit",
     "heat deflection temperature|heat distortion|deflection temperature| hdt | dtul "),
    ("Vicat|Erweichungstemperatur", "vicat softening|softening temperature| vst "),
    ("Wärmeausdehnung|Waermeausdehnung|Ausdehnungskoeffizient|Längenausdehnung|Laengenausdehnung|Ausdehnung",
     "thermal expansion|coefficient of linear| clte | cte "),
    ("Wärmeleitfähigkeit|Waermeleitfaehigkeit|Wärmeleitzahl", "thermal conductivity"),
    ("Temperaturleitfähigkeit|Temperaturleitfaehigkeit", "thermal diffusivity"),
    ("Wärmekapazität|Waermekapazitaet", "heat capacity|specific heat"),
    ("Wärmebeständigkeit|Waermebestaendigkeit|Temperaturbeständigkeit|Temperaturbestaendigkeit",
     "heat resistance|thermal stability|temperature resistance"),
    ("Dauergebrauchstemperatur|Gebrauchstemperatur|Dauertemperaturbeständigkeit",
     "continuous service temperature|continuous use temperature|service temperature|relative temperature index| rti "),
    ("Glasübergang|Glasuebergang|Glastemperatur", "glass transition"),
    ("Schmelztemperatur|Schmelzpunkt|Schmelzbereich", "melting temperature|melting point|melting range"),
    ("Schmelzenthalpie|Schmelzwärme", "enthalpy of fusion|heat of fusion|melting enthalpy"),
    ("Kristallisation", "crystallization|crystallisation"),
    ("Kristallinität|Kristallinitaet|Kristallisationsgrad", "crystallinity|degree of crystallization"),
    ("Oxidationsinduktionszeit", "oxidation induction time| oit "),
    ("=thermisch", "thermal"),
    ("Thermomechanische", "thermomechanical"),
    ("Thermogravimetrie", "thermogravimetric|thermogravimetry"),
    ("Differenzkalorimetrie|Dynamische Differenzkalorimetrie", "differential scanning calorimetry"),
    ("Speichermodul", "storage modulus"),
    ("Verlustmodul", "loss modulus"),
    ("Dämpfung|Daempfung", "damping"),
    # Elektrik
    ("Durchschlagfestigkeit|Durchschlagspannung", "dielectric strength|electric strength|breakdown strength|breakdown voltage"),
    ("Dielektrizitätszahl|Dielektrizitaetszahl|Dielektrizitätskonstante|Dielektrizitaetskonstante|Permittivitätszahl|"
     "Permittivitaetszahl|Permittivität|Permittivitaet", "dielectric constant|relative permittivity|permittivity"),
    ("Verlustfaktor|Verlustzahl", "dissipation factor|loss tangent|loss factor|tan delta"),
    ("Oberflächenwiderstand|Oberflaechenwiderstand", "surface resistivity|surface resistance"),
    ("Durchgangswiderstand", "volume resistivity|volume resistance"),
    ("Kriechstromfestigkeit", "comparative tracking index|tracking index|tracking resistance| cti | pti "),
    ("Lichtbogenfestigkeit", "arc resistance"),
    ("=elektrisch", "electrical"),
    # Brand
    ("Brennbarkeit|Brennverhalten|Entflammbarkeit|Brandverhalten|Brennbarkeitsklasse", "flammability|burning behav| ul 94"),
    ("Sauerstoffindex", "oxygen index| loi "),
    ("Glühdraht|Gluehdraht", "glow wire| gwfi | gwit "),
    # Optik, Oberflaeche
    ("Oberflächenrauheit|Oberflaechenrauheit|Rauheit|Rauigkeit", "roughness"),
    ("Glanz", "gloss"),
    ("Lichtdurchlässigkeit|Lichtdurchlaessigkeit|Lichttransmission", "light transmission|transmittance"),
    ("Trübung|Truebung", "haze"),
    ("Brechungsindex|Brechzahl", "refractive index"),
    # Verarbeitung
    ("Massetemperatur", "melt temperature"),
    ("Werkzeugtemperatur", "mold temperature|mould temperature"),
    ("Verarbeitungstemperatur", "processing temperature"),
    ("Trocknung|Vortrocknung|Trocknungstemperatur", "drying"),
    ("Einspritzdruck", "injection pressure"),
    ("Nachdruck", "holding pressure|hold pressure"),
    # Pruefung allgemein
    ("Prüfgeschwindigkeit|Pruefgeschwindigkeit", "test speed|testing speed|crosshead speed"),
    ("Probekörper|Probekoerper|Prüfkörper|Pruefkoerper", "specimen|test piece"),
    ("Konditionierung", "conditioning|conditioned"),
    ("Normalklima", "standard atmosphere"),
    ("Prüfnorm|Pruefnorm|Prüfmethode|Pruefmethode|Prüfverfahren|Pruefverfahren", "test method|standard"),
    ("Datenblatt", "data sheet|datasheet|technical data|product data"),
    ("Eigenschaft", "properties|property"),
)

ENDUNGEN = ("", "e", "n", "en", "s", "es", "er", "em")
GRUNDWORT_AB = 8


def _falte(s):
    """Wie wortsuche._falte: klein, Umlaut abgeschliffen, Zeichensetzung als Leerzeichen."""
    n = unicodedata.normalize("NFKD", s or "")
    n = "".join(c for c in n if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", n.replace("ß", "ss").lower()).strip()


def _form(f):
    """Gefaltete Suchform; Kuerzel (" hdt ") behalten ihren Wortrand."""
    roh = f
    f = _falte(f)
    if roh.startswith(" "):
        f = " " + f
    if roh.endswith(" "):
        f = f + " "
    return f


def _bauen():
    schluessel = []
    for i, (deutsch, englisch) in enumerate(EINTRAEGE):
        formen = tuple(dict.fromkeys(_form(f) for f in englisch.split("|") if f.strip()))
        for k in deutsch.split("|"):
            genau = k.startswith("=")
            kf = _falte(k.lstrip("=")).replace(" ", "")
            if kf:
                schluessel.append((kf, genau, formen))
    # Der laengste Schluessel zuerst.
    return sorted(schluessel, key=lambda s: -len(s[0]))


SCHLUESSEL = _bauen()


def _passt(w, k, genau):
    if genau:
        return w.startswith(k) and w[len(k):] in ENDUNGEN
    if w.startswith(k):
        return True
    return len(k) >= GRUNDWORT_AB and any(w.endswith(k + e) for e in ENDUNGEN)


def _formen_wort(w):
    for k, genau, formen in SCHLUESSEL:
        if _passt(w, k, genau):
            return formen
    return ()


def formen(wort):
    """Die englischen Suchformen zu einem deutschen Wort - leer ohne Eintrag.
    Ein Bindestrich-Wort gilt erst ganz ("Zug-E-Modul"), sonst je Teil."""
    w = _falte(wort).replace(" ", "")
    if not w:
        return []
    ganz = _formen_wort(w)
    if ganz:
        return list(ganz)
    aus = []
    for teil in re.split(r"[-‐‑]", wort or ""):
        t = _falte(teil).replace(" ", "")
        if len(t) >= 4:
            aus.extend(f for f in _formen_wort(t) if f not in aus)
    return aus


_EN = re.compile(r"\b(?:the|and|of|with|for|is|are|to|by|at|be|this|which)\b")
_DE = re.compile(r"\b(?:der|die|das|und|mit|fur|ist|sind|von|zu|bei|den|dem|des|wird|werden|nach|auf)\b")


def englisch(sprache, text=""):
    """Sucht das Dokument englisch mit? Laut Katalog englisch oder gemischt ("de, en",
    "German/English") - ja; eine andere Angabe - nein. Ohne Angabe entscheidet der Text:
    deutlich mehr englische als deutsche Funktionswoerter."""
    s = set(_falte(str(sprache or "")).split())
    if s & {"en", "eng", "english", "englisch"}:
        return True
    if s:
        return False
    t = _falte(text or "")[:20000]
    en, de = len(_EN.findall(t)), len(_DE.findall(t))
    return en >= 8 and en > 2 * de
