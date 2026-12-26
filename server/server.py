#!/usr/bin/env python3
"""Spurwerk-Server – speichert alle Strecken, legt sie mit Valhalla auf die Straße und zeigt sie im Browser.

Das iPhone lädt neue Strecken hoch (/api/hochladen) und holt fertige Linien ab (/api/abholen).
Der Abgleich läuft hier im Hintergrund, das iPhone muss dafür nicht offen sein.
"""
import bisect
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PORT = int(os.environ.get("PORT", "8088"))
DB = os.environ.get("SPURWERK_DB", "/data/spurwerk.sqlite")
VALHALLA = os.environ.get("VALHALLA", "http://192.168.1.43:8002").rstrip("/")
TOKEN = os.environ.get("SPURWERK_TOKEN", "")
HERE = os.path.dirname(os.path.abspath(__file__))
PROFIL = {"auto": "auto", "fuss": "pedestrian", "rad": "bicycle", "bus": "bus", "bahn": "bus"}
MINDEST = {"auto": 300, "fuss": 150, "rad": 200, "bus": 300, "bahn": 500}
# Bus und Bahn: der echte Linienverlauf kommt aus der Fahrplanauskunft (erst BVG, dann DB für ganz Deutschland)
OEPNV = [u.strip().rstrip("/") for u in os.environ.get(
    "OEPNV", "https://v6.bvg.transport.rest,https://v6.db.transport.rest").split(",") if u.strip()]
BAHN_PRODUKTE = {"subway", "suburban", "tram", "regional", "regionalExpress", "express", "national",
                 "nationalExpress", "ferry"}

_lokal = threading.local()


def db():
    c = getattr(_lokal, "c", None)
    if c is None:
        c = sqlite3.connect(DB, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        _lokal.c = c
    return c


def einrichten():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    db().executescript("""
        CREATE TABLE IF NOT EXISTS strecken(
            id TEXT PRIMARY KEY, art TEXT, start REAL, ende REAL, distanz REAL, quelle TEXT,
            status TEXT, fehler TEXT, punkte TEXT, spur TEXT, fein TEXT, grob TEXT,
            dichte REAL, geaendert REAL);
        CREATE TABLE IF NOT EXISTS luecke_geloescht(id TEXT PRIMARY KEY);
        CREATE INDEX IF NOT EXISTS i_start ON strecken(start);
        CREATE INDEX IF NOT EXISTS i_status ON strecken(status);
        CREATE INDEX IF NOT EXISTS i_geaendert ON strecken(geaendert);
    """)
    spalten = {r[1] for r in db().execute("PRAGMA table_info(strecken)")}
    if "ziel_lat" not in spalten:   # Endpunkt jeder Strecke – für Halte und Parkplätze
        db().execute("ALTER TABLE strecken ADD COLUMN ziel_lat REAL")
        db().execute("ALTER TABLE strecken ADD COLUMN ziel_lon REAL")
    if "start_lat" not in spalten:
        db().execute("ALTER TABLE strecken ADD COLUMN start_lat REAL")
        db().execute("ALTER TABLE strecken ADD COLUMN start_lon REAL")
        db().execute("UPDATE strecken SET ziel_lat=NULL")
    if "linie" not in spalten:   # Bus/Bahn: z. B. „U8 Hermannplatz → Alexanderplatz“
        db().execute("ALTER TABLE strecken ADD COLUMN linie TEXT")
    # Abgleich, der beim letzten Beenden mitten drin war, neu anstoßen
    db().execute("UPDATE strecken SET status='wartet' WHERE status='laeuft'")
    db().commit()


# ---------------------------------------------------------------- Geometrie

def abstand(a, b):
    """Meter zwischen zwei (lat, lon)."""
    dlat = (b[0] - a[0]) * 111320
    dlon = (b[1] - a[1]) * 111320 * math.cos(math.radians(a[0]))
    return math.hypot(dlat, dlon)


def vereinfachen(p, tol):
    """Douglas-Peucker in Metern, ohne Rekursion."""
    if len(p) < 3:
        return p
    kx = math.cos(math.radians(p[0][0])) * 111320
    xy = [(q[1] * kx, q[0] * 111320) for q in p]
    behalten = [False] * len(p)
    behalten[0] = behalten[-1] = True
    stapel = [(0, len(p) - 1)]
    tol2 = tol * tol
    while stapel:
        a, b = stapel.pop()
        if b <= a + 1:
            continue
        ax, ay = xy[a]
        bx, by = xy[b]
        dx, dy = bx - ax, by - ay
        l2 = max(dx * dx + dy * dy, 1e-9)
        best, bi = 0.0, a
        for i in range(a + 1, b):
            px, py = xy[i]
            t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
            qx, qy = ax + t * dx - px, ay + t * dy - py
            d = qx * qx + qy * qy
            if d > best:
                best, bi = d, i
        if best > tol2:
            behalten[bi] = True
            stapel += [(a, bi), (bi, b)]
    return [q for q, k in zip(p, behalten) if k]


def kodieren(p, faktor=1e5):
    out, plat, plon = [], 0, 0
    for lat, lon in p:
        la, lo = int(round(lat * faktor)), int(round(lon * faktor))
        for v in (la - plat, lo - plon):
            v = ~(v << 1) if v < 0 else v << 1
            while v >= 0x20:
                out.append(chr((0x20 | (v & 0x1F)) + 63))
                v >>= 5
            out.append(chr(v + 63))
        plat, plon = la, lo
    return "".join(out)


def dekodieren(s, faktor=1e6):
    i, lat, lon, out = 0, 0, 0, []
    while i < len(s):
        werte = []
        for _ in range(2):
            r = sh = 0
            while True:
                b = ord(s[i]) - 63
                i += 1
                r |= (b & 0x1F) << sh
                sh += 5
                if b < 0x20:
                    break
            werte.append(~(r >> 1) if r & 1 else r >> 1)
        lat += werte[0]
        lon += werte[1]
        out.append((lat / faktor, lon / faktor))
    return out


def mittlerer_abstand(p):
    if len(p) < 2:
        return 0
    return sum(abstand(p[i - 1], p[i]) for i in range(1, len(p))) / (len(p) - 1)


# ---------------------------------------------------------------- Valhalla

def valhalla(pfad, daten, timeout=120):
    req = urllib.request.Request(VALHALLA + pfad, data=json.dumps(daten).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            antwort = json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            fehler = json.loads(e.read()).get("error")
        except Exception:  # noqa: BLE001
            fehler = None
        raise RuntimeError(fehler or f"Valhalla meldet {e.code}") from None
    # Bei Aufzeichnungslücken liefert Valhalla die Strecke in mehreren Stücken: das erste unter
    # „trip“, die übrigen unter „alternates“. Alle Stücke in Fahrtreihenfolge zusammensetzen.
    stuecke = [antwort] + [a for a in antwort.get("alternates", []) if a.get("trip")]

    def reihenfolge(st):
        orte = st.get("trip", {}).get("locations", [])
        return min([o.get("original_index", 10**9) for o in orte] or [10**9])

    teile = []
    for st in sorted(stuecke, key=reihenfolge):
        linie = []
        for leg in st.get("trip", {}).get("legs", []):
            linie += dekodieren(leg.get("shape", ""))
        if linie:
            teile.append(linie)
    if not teile:
        raise RuntimeError("Keine Linie erhalten")
    return teile


def stuecke_verbinden(teile, art):
    """Setzt die Stücke zusammen; Lücken dazwischen werden über die Straße geroutet."""
    linie = list(teile[0])
    for naechstes in teile[1:]:
        a, b = linie[-1], naechstes[0]
        luft = abstand(a, b)
        if luft > 30:
            try:
                bruecke = valhalla("/route", {"locations": [{"lat": a[0], "lon": a[1]}, {"lat": b[0], "lon": b[1]}],
                                              "costing": PROFIL.get(art, "auto"), "directions_type": "none"})[0]
                # Nur übernehmen, wenn sie kein Umweg ist (Einbahnstraßen, Auffahrten …) – sonst gerade Linie
                if laenge(bruecke) <= 2 * luft + 50:
                    linie += bruecke[1:]
            except RuntimeError:
                pass  # dann eben gerade Verbindung
        linie += naechstes[1:] if linie and naechstes and linie[-1] == naechstes[0] else naechstes
    return linie


def ausduennen(punkte, mindest):
    """punkte: [[lat, lon, zeit], …]"""
    if not punkte:
        return []
    out = [punkte[0]]
    for p in punkte[1:]:
        if abstand(out[-1], p) >= mindest:
            out.append(p)
    if out[-1] is not punkte[-1]:
        out.append(punkte[-1])
    return out


def abgleichen(punkte, art):
    duenn = ausduennen(punkte, 15 if art == "auto" else 6)
    if len(duenn) < 2:
        raise RuntimeError("Zu wenige GPS-Punkte")
    luecke = mittlerer_abstand(duenn)
    sparsam = luecke > 150
    ergebnis, fehlgeschlagen, stuecke, start = [], 0, 0, 0
    while start < len(duenn) - 1:
        ende = min(start + 2000, len(duenn))
        teil = duenn[start:ende]
        stuecke += 1
        try:
            linie = valhalla("/trace_route", {
                "shape": [{"lat": p[0], "lon": p[1], "time": int(p[2])} for p in teil],
                "costing": PROFIL.get(art, "auto"), "shape_match": "map_snap",
                "use_timestamps": not sparsam, "directions_type": "none",
                "trace_options": {"search_radius": 60 if sparsam else (40 if art == "auto" else 25),
                                  "gps_accuracy": 30 if sparsam else 10,
                                  "breakage_distance": 10000 if sparsam else 3000,
                                  "interpolation_distance": 10}})
            linie = stuecke_verbinden(linie, art)
            # Abgleich hat große Teile verschluckt (z. B. Stunden ohne Punkte dazwischen)? → über die Straße routen
            luft = abstand(teil[0], teil[-1])
            # Bei lückenhaften Punkten (Google) auch prüfen, ob die Linie den Punkten wirklich folgt
            roh = laenge(teil) if sparsam else 0
            if (luft > 1000 and laenge(linie) < 0.6 * luft) or (roh > 3000 and laenge(linie) < 0.85 * roh):
                try:
                    linie = routen(teil, art)
                except RuntimeError:
                    pass
        except RuntimeError:
            linie = None
            if sparsam:
                try:
                    linie = routen(teil, art)
                except RuntimeError:
                    linie = None
            if linie is None:
                fehlgeschlagen += 1
                linie = [(p[0], p[1]) for p in teil]
        if ergebnis and linie:
            linie = linie[1:]
        ergebnis += linie
        start = ende - 1
    if fehlgeschlagen == stuecke:
        raise RuntimeError("Keine Straße gefunden")
    return ergebnis, luecke


def routen(teil, art, radius=50):
    """Weg zwischen lückenhaften Punkten über /route (max. 20 Punkte pro Anfrage)."""
    linie, start = [], 0
    while start < len(teil) - 1:
        ende = min(start + 20, len(teil))
        stueck = teil[start:ende]
        orte = [{"lat": p[0], "lon": p[1], "radius": radius,
                 "type": "break" if i in (0, len(stueck) - 1) else "through"} for i, p in enumerate(stueck)]
        l = valhalla("/route", {"locations": orte, "costing": PROFIL.get(art, "auto"), "directions_type": "none"}, 60)[0]
        if linie and l:
            l = l[1:]
        linie += l
        start = ende - 1
    return linie


def speichere_spur(sid, spur, dichte=None, linie=None):
    fein = kodieren(vereinfachen(spur, 4))
    grob = kodieren(vereinfachen(spur, 35))
    db().execute("UPDATE strecken SET status='fertig', fehler=NULL, spur=?, fein=?, grob=?, dichte=COALESCE(?, dichte), "
                 "linie=COALESCE(?, linie), geaendert=? WHERE id=?",
                 (kodieren(spur, 1e6), fein, grob, dichte, linie, time.time(), sid))
    db().commit()

# ---------------------------------------------------------------- Bus und Bahn (BVG / DB)

_letzte_anfrage = [0.0]
_anfrage_sperre = threading.Lock()


def fahrplan(basis, pfad, **param):
    """GET an die Fahrplanauskunft – höchstens etwa eine Anfrage pro Sekunde (BVG erlaubt 100/min)."""
    with _anfrage_sperre:
        warte = 0.8 - (time.time() - _letzte_anfrage[0])
        if warte > 0:
            time.sleep(warte)
        _letzte_anfrage[0] = time.time()
    teile = "&".join(f"{k}={urllib.request.quote(str(v))}" for k, v in param.items())
    req = urllib.request.Request(f"{basis}{pfad}?{teile}", headers={"User-Agent": "Spurwerk (privat)"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read())
    except Exception as e:  # noqa: BLE001 – Fahrplan ist ein Zusatz, nie ein Grund zum Abbruch
        raise RuntimeError(f"Fahrplan: {e}") from None


def iso(t):
    return datetime.utcfromtimestamp(t).strftime("%Y-%m-%dT%H:%M:%SZ")


def zeit_aus(text):
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() if text else None
    except ValueError:
        return None


def haltname(n):
    n = re.sub(r"\s*\[[^\]]*\]", "", (n or "").replace(" (Berlin)", ""))
    for vorne in ("S+U ", "U ", "S "):
        if n.startswith(vorne):
            n = n[len(vorne):]
    return n.strip()


def haltestellen(basis, p):
    liste = fahrplan(basis, "/locations/nearby", latitude=round(p[0], 6), longitude=round(p[1], 6),
                     results=4, distance=700, stops="true", poi="false", linesOfStops="false", language="de")
    return [h["id"] for h in liste if h.get("type") in ("stop", "station") and h.get("id")][:2]


def oepnv_suchen(punkte, art):
    """Sucht die tatsächlich gefahrene Verbindung (Start-/Endhalt + Uhrzeit) und gibt
    (Linienverlauf, Name) zurück – oder None. Liegt die Fahrt so weit zurück, dass der Fahrplan sie nicht
    mehr kennt, wird derselbe Wochentag zur selben Uhrzeit in den nächsten Tagen genommen (gleicher Linienweg)."""
    if len(punkte) < 2:
        return None
    a, b = punkte[0], punkte[-1]
    t0, t1 = a[2], b[2]
    if abstand(a, b) < 300 or t1 <= t0:
        return None
    jetzt = time.time()
    woche = 7 * 86400
    versuche = [(0, 30 * 60)]
    if t0 < jetzt + 86400:
        versuche.append((math.ceil((jetzt + 3600 - t0) / woche) * woche, 75 * 60))
    for basis in OEPNV:
        try:
            von, nach = haltestellen(basis, a), haltestellen(basis, b)
        except RuntimeError:
            continue
        if not von or not nach:
            continue
        for versatz, toleranz in versuche:
            if versatz == 0 and t0 < jetzt - 60 * 86400:
                continue   # so alte Fahrpläne kennt die Auskunft nicht mehr
            bester = None
            for v in von:
                for n in nach:
                    if v == n:
                        continue
                    param = dict(**{"from": v}, to=n, departure=iso(t0 + versatz - 20 * 60), results=6,
                                 polylines="true", stopovers="false", tickets="false", remarks="false",
                                 language="de", transfers=2)
                    if art == "bahn":
                        param["bus"] = "false"
                    try:
                        antwort = fahrplan(basis, "/journeys", **param)
                    except RuntimeError:
                        continue
                    for j in antwort.get("journeys", []):
                        fahrten = [l for l in j.get("legs", []) if not l.get("walking") and l.get("line")]
                        if not fahrten:
                            continue
                        produkte = {l["line"].get("product") for l in fahrten}
                        if art == "bus" and produkte != {"bus"}:
                            continue
                        if art == "bahn" and not produkte <= BAHN_PRODUKTE:
                            continue
                        ab = zeit_aus(fahrten[0].get("departure") or fahrten[0].get("plannedDeparture"))
                        an = zeit_aus(fahrten[-1].get("arrival") or fahrten[-1].get("plannedArrival"))
                        if ab is None or an is None:
                            continue
                        abweichung = max(abs(ab - versatz - t0), abs(an - versatz - t1))
                        if abweichung > toleranz:
                            continue
                        # Eine aufgezeichnete Strecke ist meist eine Fahrt ohne Umstieg:
                        # jeder Umstieg zählt wie 15 Minuten Zeitabweichung
                        abweichung += 900 * (len(fahrten) - 1)
                        linie = []
                        for l in fahrten:
                            for f in (l.get("polyline") or {}).get("features", []):
                                k = (f.get("geometry") or {}).get("coordinates")
                                if k and len(k) >= 2:
                                    q = (k[1], k[0])
                                    if not linie or linie[-1] != q:
                                        linie.append(q)
                        if len(linie) < 2 or abstand(linie[0], a) > 1200 or abstand(linie[-1], b) > 1200:
                            continue
                        namen = []
                        for l in fahrten:
                            nm = l["line"].get("name") or ""
                            if nm and nm not in namen:
                                namen.append(nm.replace("Bus ", "").replace("STR ", ""))
                        name = f"{' · '.join(namen)} {haltname(fahrten[0]['origin'].get('name'))} → " \
                               f"{haltname(fahrten[-1]['destination'].get('name'))}"
                        if bester is None or abweichung < bester[0]:
                            bester = (abweichung, linie, name.strip())
            if bester:
                return bester[1], bester[2]
    return None


def nachbarn_ergaenzen(sid, punkte):
    """U-Bahn & Co.: unter der Erde fehlt GPS, die Aufzeichnung beginnt oft erst ein paar Stationen später.
    Endet kurz davor (≤ 15 min, ≤ 3 km) eine andere Strecke, ist deren Ende der echte Einstieg – genauso
    beim Ausstieg mit dem Anfang der nächsten Strecke. Nur für die Fahrplansuche, die GPS-Punkte bleiben."""
    if len(punkte) < 1:
        return punkte
    erg = list(punkte)
    t0, t1 = punkte[0][2], punkte[-1][2]
    vor = db().execute("SELECT punkte FROM strecken WHERE id != ? AND ende BETWEEN ? AND ? ORDER BY ende DESC LIMIT 1",
                       (sid, t0 - 900, t0 + 60)).fetchone()
    if vor:
        p = (json.loads(vor["punkte"] or "[]") or [None])[-1]
        if p and abstand(p, punkte[0]) < 3000:
            erg.insert(0, [p[0], p[1], min(p[2], t0)])
    nach = db().execute("SELECT punkte FROM strecken WHERE id != ? AND start BETWEEN ? AND ? ORDER BY start LIMIT 1",
                        (sid, t1 - 60, t1 + 900)).fetchone()
    if nach:
        p = (json.loads(nach["punkte"] or "[]") or [None])[0]
        if p and abstand(p, punkte[-1]) < 3000:
            erg.append([p[0], p[1], max(p[2], t1)])
    return erg


def oepnv_abgleichen(punkte, art):
    """Bus/Bahn auf die Linie legen. Ohne Treffer: Bus über die Straße (Valhalla-Profil „bus“),
    Bahn als vereinfachte GPS-Linie (Schienen kennt Valhalla nicht)."""
    try:
        treffer = oepnv_suchen(punkte, art)
    except Exception:  # noqa: BLE001
        treffer = None
    if treffer:
        return treffer[0], mittlerer_abstand(punkte), treffer[1]
    if art == "bus":
        spur, dichte = abgleichen(punkte, "bus")
        return spur, dichte, None
    roh = [(p[0], p[1]) for p in punkte]
    if len(roh) < 2:
        raise RuntimeError("Zu wenige GPS-Punkte")
    return vereinfachen(roh, 15), mittlerer_abstand(punkte), None


_stand = {"laeuft": False, "fertig_seit_start": 0, "fehler": None}


def anfang_ergaenzen(z, punkte):
    """Die automatische Aufnahme startet erst, wenn das iPhone die Autofahrt sicher erkannt hat –
    die ersten paar hundert Meter fehlen dann. Stand das Auto vorher in der Nähe (Ende der letzten
    eigenen Autofahrt, höchstens 250 m entfernt), beginnt die Linie dort."""
    if z["art"] != "auto" or z["quelle"] != "app" or not punkte:
        return punkte
    v = db().execute("SELECT ende, punkte, quelle FROM strecken WHERE art='auto' AND start < ? "
                     "ORDER BY start DESC LIMIT 1", (z["start"],)).fetchone()
    if not v or v["quelle"] != "app":
        return punkte
    vorher = json.loads(v["punkte"] or "[]")
    if not vorher:
        return punkte
    ziel = vorher[-1]
    weg = abstand(ziel, punkte[0])
    pause = z["start"] - (v["ende"] or 0)
    # Nur kleine Lücken füllen: über mehrere hundert Meter gibt es zu viele mögliche Wege
    if 40 <= weg <= 250 and 120 <= pause <= 30 * 86400:
        return [[ziel[0], ziel[1], punkte[0][2] - max(30, weg / 8)]] + punkte
    return punkte


def laenge(linie):
    return sum(abstand(linie[i - 1], linie[i]) for i in range(1, len(linie)))


def korrigieren(daten):
    """Strecke von Hand korrigieren.
    - wo = "anfang"/"ende": fehlendes Stück aus angetippten Punkten ergänzen. Die Punkte werden wie eine
      Aufzeichnung auf die Straße gelegt (Map-Matching), so wählt Valhalla selbst die richtige Fahrbahn.
    - kuerzen = "vorne"/"hinten" mit zeit: alle Punkte vor bzw. nach diesem Zeitpunkt löschen.
    Mit "vorschau": true wird nur berechnet, sonst gespeichert und neu abgeglichen."""
    sid = str(daten.get("id", ""))
    z = db().execute("SELECT id, art, punkte FROM strecken WHERE id=?", (sid,)).fetchone()
    if not z:
        raise RuntimeError("Strecke ist auf dem NUC nicht bekannt")
    punkte = json.loads(z["punkte"] or "[]")

    def speichern(alle):
        if len(alle) < 2:
            raise RuntimeError("Danach wäre von der Strecke nichts mehr übrig")
        db().execute("UPDATE strecken SET punkte=?, start=?, ende=?, status='wartet', ziel_lat=NULL, ziel_lon=NULL, "
                     "start_lat=NULL, start_lon=NULL WHERE id=?", (json.dumps(alle), alle[0][2], alle[-1][2], sid))
        db().commit()

    if daten.get("kuerzen") in ("vorne", "hinten", "mitte"):
        zeit = float(daten.get("zeit", 0))
        bis = float(daten.get("bis", zeit))
        if daten["kuerzen"] == "vorne":
            behalten = lambda t: t >= zeit
        elif daten["kuerzen"] == "hinten":
            behalten = lambda t: t <= zeit
        else:
            von, bis = min(zeit, bis), max(zeit, bis)
            behalten = lambda t: t <= von or t >= bis
        alle = [q for q in punkte if behalten(q[2])]
        weg = [q for q in punkte if not behalten(q[2])]
        if not daten.get("vorschau"):
            speichern(alle)
        return {"form": [q[:2] for q in weg], "laenge": laenge(weg), "namen": [], "punkte": alle}

    if daten.get("neu") is not None:
        # Ganze Strecke neu eingezeichnet. Auto/Rad: Valhalla fährt die angetippten Punkte der Reihe nach ab.
        # Zu Fuß: genau wie gezeichnet – Wege zwischen Häusern fehlen oft in der Karte.
        tipps = [[float(q[0]), float(q[1])] for q in daten["neu"]][:80]
        if len(tipps) < 2:
            return {"form": tipps, "laenge": 0, "namen": []}
        form = tipps if z["art"] == "fuss" else routen(tipps, z["art"], 20)
        meter = laenge(form)
        if daten.get("vorschau"):
            return {"form": form, "laenge": meter, "namen": []}
        t0 = punkte[0][2] if punkte else time.time()
        t1 = punkte[-1][2] if len(punkte) > 1 else t0 + meter / 8
        alle, acc = [], 0.0
        for k, p in enumerate(form):
            if k:
                acc += abstand(form[k - 1], p)
            alle.append([p[0], p[1], t0 + (t1 - t0) * acc / max(meter, 1)])
        db().execute("UPDATE strecken SET punkte=?, start=?, ende=?, distanz=?, ziel_lat=NULL, ziel_lon=NULL, "
                     "start_lat=NULL, start_lon=NULL WHERE id=?", (json.dumps(alle), t0, t1, meter, sid))
        speichere_spur(sid, [(p[0], p[1]) for p in form])
        return {"form": form, "laenge": meter, "namen": [], "punkte": alle}

    wo = "ende" if daten.get("wo") == "ende" else "anfang"
    tipps = [[float(q[0]), float(q[1])] for q in daten.get("punkte", [])][:25]
    if not punkte or not tipps:
        return {"form": [], "laenge": 0, "namen": []}
    # Ein paar echte Aufzeichnungspunkte mitgeben, damit der Übergang natürlich wird
    anschluss = [q[:2] for q in (punkte[:6] if wo == "anfang" else punkte[-6:])]
    kette = tipps + anschluss if wo == "anfang" else anschluss + tipps
    anker = punkte[0][:2] if wo == "anfang" else punkte[-1][:2]
    req = urllib.request.Request(VALHALLA + "/trace_route", data=json.dumps(
        {"shape": [{"lat": a, "lon": b} for a, b in kette], "costing": PROFIL.get(z["art"], "auto"),
         "shape_match": "map_snap", "directions_type": "maneuvers", "language": "de-DE",
         "trace_options": {"search_radius": 50, "gps_accuracy": 25, "breakage_distance": 5000}}).encode(),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            antwort = json.loads(r.read())
    except urllib.error.HTTPError:
        raise RuntimeError("Zwischen diesen Punkten findet Valhalla keinen Weg") from None
    voll, namen = [], []
    for leg in antwort.get("trip", {}).get("legs", []):
        for mv in leg.get("maneuvers", []):
            for n in mv.get("street_names", []):
                if not namen or namen[-1] != n:
                    namen.append(n)
        stueck = dekodieren(leg.get("shape", ""))
        voll += stueck if not voll else stueck[1:]
    if len(voll) < 2:
        return {"form": [], "laenge": 0, "namen": []}
    # Nur das neue Stück: bis zum (bzw. ab dem) Punkt, der dem Anschluss am nächsten liegt
    i = min(range(len(voll)), key=lambda k: abstand(voll[k], anker))
    form = voll[:i + 1] if wo == "anfang" else voll[i:]
    meter = laenge(form)
    if daten.get("vorschau") or len(form) < 2:
        return {"form": form, "laenge": meter, "namen": namen}

    neu = []
    if wo == "anfang":
        t = punkte[0][2]
        for k in range(len(form) - 1, 0, -1):
            t -= abstand(form[k - 1], form[k]) / 7.0
            neu.insert(0, [form[k - 1][0], form[k - 1][1], t])
        alle = neu + punkte
    else:
        t = punkte[-1][2]
        for k in range(1, len(form)):
            t += abstand(form[k - 1], form[k]) / 7.0
            neu.append([form[k][0], form[k][1], t])
        alle = punkte + neu
    speichern(alle)
    return {"form": form, "laenge": meter, "namen": namen, "punkte": alle}


def arbeiter():
    """Legt wartende Strecken nacheinander auf die Straße – neueste zuerst."""
    while True:
        try:
            z = db().execute("SELECT id, art, punkte, quelle, start FROM strecken WHERE status='wartet' ORDER BY start DESC LIMIT 1").fetchone()
            if not z:
                _stand["laeuft"] = False
                time.sleep(10)
                continue
            _stand["laeuft"] = True
            db().execute("UPDATE strecken SET status='laeuft' WHERE id=?", (z["id"],))
            db().commit()
            punkte = json.loads(z["punkte"] or "[]")
            mit_anfang = anfang_ergaenzen(z, punkte)
            try:
                if z["art"] in ("bus", "bahn"):
                    spur, dichte, linie = oepnv_abgleichen(nachbarn_ergaenzen(z["id"], punkte) if z["art"] == "bahn" else punkte, z["art"])
                    speichere_spur(z["id"], spur, dichte, linie or "")
                    _stand["fertig_seit_start"] += 1
                    continue
                spur, dichte = abgleichen(punkte, z["art"])
                if mit_anfang is not punkte:
                    # Ergänzten Anfang nur nehmen, wenn er kein Umweg ist (höchstens 1,6 × Luftlinie + 150 m)
                    weg = abstand(mit_anfang[0], punkte[0])
                    try:
                        spur2, dichte2 = abgleichen(mit_anfang, z["art"])
                        if laenge(spur2) - laenge(spur) <= 1.6 * weg + 150:
                            spur, dichte = spur2, dichte2
                    except RuntimeError:
                        pass
                speichere_spur(z["id"], spur, dichte)
                if z["quelle"] in ("google", "korr", "luecke"):
                    # Google gibt manchmal viel zu wenig km an – dann zählt die Linie auf der Straße
                    meter = laenge(spur)
                    d = db().execute("SELECT distanz FROM strecken WHERE id=?", (z["id"],)).fetchone()[0] or 0
                    if d < 0.6 * meter and meter - d > 2000:
                        db().execute("UPDATE strecken SET distanz=?, quelle=CASE WHEN quelle='luecke' THEN 'luecke' ELSE 'korr' END "
                                     "WHERE id=?", (meter, z["id"]))
                        db().commit()
                _stand["fertig_seit_start"] += 1
                _stand["fehler"] = None
            except urllib.error.URLError as e:
                # Valhalla nicht erreichbar: zurückstellen und später erneut versuchen
                db().execute("UPDATE strecken SET status='wartet' WHERE id=?", (z["id"],))
                db().commit()
                _stand["fehler"] = f"Valhalla nicht erreichbar ({e.reason})"
                time.sleep(30)
            except Exception as e:  # noqa: BLE001
                db().execute("UPDATE strecken SET status='fehler', fehler=?, geaendert=? WHERE id=?",
                             (str(e)[:300], time.time(), z["id"]))
                db().commit()
        except Exception as e:  # noqa: BLE001
            _stand["fehler"] = str(e)
            time.sleep(5)


# ---------------------------------------------------------------- Daten für App und Browser

def hochladen(liste):
    n = 0
    for s in liste:
        sid = str(s.get("id", ""))
        art = s.get("art") if s.get("art") in PROFIL else "auto"
        if not sid:
            continue
        punkte = [[float(p[0]), float(p[1]), float(p[2]) if len(p) > 2 else 0.0] for p in s.get("punkte", [])]
        dichte = mittlerer_abstand(punkte) if punkte else None
        alt = db().execute("SELECT status FROM strecken WHERE id=?", (sid,)).fetchone()
        db().execute("""INSERT INTO strecken(id, art, start, ende, distanz, quelle, status, punkte, dichte, geaendert)
                        VALUES(?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(id) DO UPDATE SET art=excluded.art, start=excluded.start, ende=excluded.ende,
                        distanz=excluded.distanz, quelle=excluded.quelle, punkte=excluded.punkte, dichte=excluded.dichte,
                        ziel_lat=NULL, ziel_lon=NULL, start_lat=NULL, start_lon=NULL""",
                     (sid, art, float(s.get("start", 0)), float(s.get("ende", s.get("start", 0))),
                      float(s.get("distanz", 0)), s.get("quelle", "app"), "wartet", json.dumps(punkte), dichte, time.time()))
        if s.get("spur"):
            # Schon auf dem iPhone abgeglichen – nicht noch einmal rechnen
            speichere_spur(sid, [(float(p[0]), float(p[1])) for p in s["spur"]])
        elif s.get("neu_abgleichen") or not alt or alt["status"] in ("fehler",):
            db().execute("UPDATE strecken SET status='wartet' WHERE id=?", (sid,))
        n += 1
    db().commit()
    return n


def zeile_meta(z):
    return {"id": z["id"], "art": z["art"], "start": z["start"], "ende": z["ende"], "distanz": z["distanz"],
            "quelle": z["quelle"], "status": z["status"], "linie": z["linie"] or "",
            "geschaetzt": bool(z["dichte"] and z["dichte"] > 150)}


def bereich(q):
    von = float(q.get("von", ["0"])[0] or 0)
    bis = float(q.get("bis", ["1e12"])[0] or 1e12)
    arten = [a for a in q.get("art", [""])[0].split(",") if a in PROFIL]
    sql, args = "start >= ? AND start < ?", [von, bis]
    if arten:
        sql += " AND art IN (%s)" % ",".join("?" * len(arten))
        args += arten
    return sql, args


def halte_alle():
    """Halte wie in der App: Parken von einer Autofahrt bis zur nächsten, Aufenthalt nach Fuß-/Radstrecken."""
    fehlend = db().execute("SELECT id, punkte FROM strecken WHERE ziel_lat IS NULL").fetchall()
    if fehlend:
        neu = []
        for z in fehlend:
            p = json.loads(z["punkte"] or "[]")
            if p:
                neu.append((p[-1][0], p[-1][1], p[0][0], p[0][1], z["id"]))
        db().executemany("UPDATE strecken SET ziel_lat=?, ziel_lon=?, start_lat=?, start_lon=? WHERE id=?", neu)
        db().commit()
    s = db().execute("SELECT id, art, start, ende, ziel_lat, ziel_lon, start_lat, start_lon FROM strecken "
                     "WHERE ziel_lat IS NOT NULL ORDER BY start").fetchall()
    naechstes_auto = [None] * len(s)
    letztes = None
    for i in range(len(s) - 1, -1, -1):
        naechstes_auto[i] = letztes
        if s[i]["art"] == "auto":
            letztes = i
    halte = []
    for i, a in enumerate(s):
        if a["art"] == "auto":
            j = naechstes_auto[i]
            bis = s[j]["start"] if j is not None else None
            if j is not None and not (180 <= bis - a["ende"] <= 30 * 86400
                                      and abstand((a["ziel_lat"], a["ziel_lon"]), (s[j]["start_lat"], s[j]["start_lon"])) <= 1000):
                continue  # zu kurz, zu lang oder nächste Fahrt beginnt woanders → kein Parken
            halte.append({"id": a["id"], "p": 1, "lat": a["ziel_lat"], "lon": a["ziel_lon"], "von": a["ende"], "bis": bis})
        elif i + 1 < len(s):
            d = s[i + 1]["start"] - a["ende"]
            if 120 <= d <= 2 * 86400 and abstand((a["ziel_lat"], a["ziel_lon"]), (s[i + 1]["start_lat"], s[i + 1]["start_lon"])) <= 500:
                halte.append({"id": a["id"], "p": 0, "lat": a["ziel_lat"], "lon": a["ziel_lon"], "von": a["ende"], "bis": s[i + 1]["start"]})
    # Aufenthalt während der Parkzeit am selben Ort nicht doppelt zeigen
    parken = [h for h in halte if h["p"]]
    vons = [h["von"] for h in parken]
    def doppelt(h):
        k = bisect.bisect_right(vons, h["von"])
        for p in parken[max(0, k - 3):k]:
            if (p["bis"] is None or p["bis"] >= h["bis"] - 60) and abstand((p["lat"], p["lon"]), (h["lat"], h["lon"])) <= 100:
                return True
        return False
    return [h for h in halte if h["p"] or not doppelt(h)]


def status():
    zahlen = {r["status"]: r["n"] for r in db().execute("SELECT status, COUNT(*) n FROM strecken GROUP BY status")}
    return {"zahlen": zahlen, "gesamt": sum(zahlen.values()), "laeuft": _stand["laeuft"],
            "fehler": _stand["fehler"], "valhalla": VALHALLA}


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "Spurwerk/1.0"

    def log_message(self, *a):
        pass

    def _send(self, code, payload, ctype="application/json; charset=utf-8"):
        body = payload if isinstance(payload, bytes) else json.dumps(payload, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _erlaubt(self):
        if not TOKEN:
            return True
        q = parse_qs(urlparse(self.path).query)
        return self.headers.get("X-Token") == TOKEN or q.get("token", [""])[0] == TOKEN

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path in ("/api/status", "/api/abholen", "/api/bekannt", "/api/wiederherstellen"):
            print(f"{datetime.now():%H:%M:%S} GET {url.path} von {self.client_address[0]} {url.query[:60]}", flush=True)
        try:
            if url.path in ("/", "/index.html"):
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if not self._erlaubt():
                return self._send(401, {"error": "Token fehlt"})
            if url.path == "/api/status":
                return self._send(200, status())
            if url.path == "/api/strecken":
                sql, args = bereich(q)
                grenze = min(int(q.get("limit", ["200"])[0]), 2000)
                versatz = int(q.get("offset", ["0"])[0])
                zeilen = db().execute(f"SELECT id, art, start, ende, distanz, quelle, status, dichte, linie FROM strecken WHERE {sql} ORDER BY start DESC LIMIT ? OFFSET ?",
                                      args + [grenze, versatz]).fetchall()
                return self._send(200, {"strecken": [zeile_meta(z) for z in zeilen]})
            if url.path == "/api/summen":
                sql, args = bereich(q)
                out = {}
                for z in db().execute(f"SELECT art, COUNT(*) n, SUM(distanz) d, SUM(ende-start) t FROM strecken WHERE {sql} GROUP BY art", args):
                    out[z["art"]] = {"anzahl": z["n"], "meter": z["d"] or 0, "sekunden": z["t"] or 0}
                return self._send(200, out)
            if url.path == "/api/linien":
                sql, args = bereich(q)
                spalte = "grob" if q.get("grob", ["0"])[0] == "1" else "fein"
                linien = []
                for z in db().execute(f"SELECT id, art, status, dichte, {spalte} g, punkte FROM strecken WHERE {sql}", args):
                    if z["g"]:
                        linien.append({"id": z["id"], "a": z["art"], "s": z["g"], "f": 1,
                                       "x": 1 if (z["dichte"] or 0) > 150 else 0})
                    else:  # noch nicht abgeglichen: rohe Punkte (gestrichelt)
                        p = [(x[0], x[1]) for x in json.loads(z["punkte"] or "[]")]
                        if len(p) > 1:
                            linien.append({"id": z["id"], "a": z["art"], "s": kodieren(vereinfachen(p, 35 if spalte == "grob" else 8)), "f": 0, "x": 0})
                return self._send(200, {"linien": linien})
            if url.path == "/api/halte":
                von = float(q.get("von", ["0"])[0] or 0)
                bis = float(q.get("bis", ["1e12"])[0] or 1e12)
                arten = [a for a in q.get("art", [""])[0].split(",") if a in PROFIL]
                jetzt = time.time()
                out = [h for h in halte_alle() if h["von"] < bis and (h["bis"] or jetzt) > von
                       and (not arten or ("auto" in arten if h["p"] else any(a != "auto" for a in arten)))]
                return self._send(200, {"halte": out[-3000:]})
            if url.path == "/api/wiederherstellen":
                # Alles für ein neu installiertes iPhone – seitenweise, nach Startzeit sortiert
                ab = int(q.get("ab", ["0"])[0] or 0)
                anzahl = min(int(q.get("anzahl", ["300"])[0] or 300), 1000)
                zeilen = db().execute("SELECT id, art, start, ende, distanz, quelle, punkte, status, fehler, spur, geaendert, linie "
                                      "FROM strecken ORDER BY start, id LIMIT ? OFFSET ?", (anzahl, ab)).fetchall()
                gesamt = db().execute("SELECT COUNT(*) FROM strecken").fetchone()[0]
                return self._send(200, {"gesamt": gesamt, "strecken": [
                    {"id": z["id"], "art": z["art"], "start": z["start"], "ende": z["ende"], "distanz": z["distanz"],
                     "quelle": z["quelle"], "status": z["status"], "fehler": z["fehler"], "spur": z["spur"],
                     "geaendert": z["geaendert"], "linie": z["linie"] or "",
                     "punkte": json.loads(z["punkte"] or "[]")} for z in zeilen]})
            if url.path == "/api/abholen":
                seit = float(q.get("seit", ["0"])[0] or 0)
                zeilen = db().execute("SELECT id, art, start, ende, distanz, quelle, punkte, status, fehler, spur, geaendert, linie FROM strecken "
                                      "WHERE geaendert > ? AND status IN ('fertig','fehler') ORDER BY geaendert LIMIT 500",
                                      (seit,)).fetchall()
                def eintrag(z):
                    e = {"id": z["id"], "status": z["status"], "fehler": z["fehler"], "spur": z["spur"], "geaendert": z["geaendert"],
                         "linie": z["linie"] or "", "art": z["art"]}
                    if z["quelle"] in ("hand", "korr", "luecke"):   # geschätzte Lücke, nachgetragen bzw. auf dem NUC geteilt – Punkte mitschicken
                        e.update(art=z["art"], start=z["start"], ende=z["ende"], distanz=z["distanz"], quelle=z["quelle"],
                                 punkte=json.loads(z["punkte"] or "[]"))
                    return e
                return self._send(200, {"strecken": [eintrag(z) for z in zeilen]})
            if url.path == "/api/bekannt":
                return self._send(200, {"ids": [z[0] for z in db().execute("SELECT id FROM strecken")]})
            return self._send(404, {"error": "Unbekannt"})
        except Exception as e:  # noqa: BLE001
            return self._send(500, {"error": str(e)})

    def do_POST(self):
        url = urlparse(self.path)
        try:
            if not self._erlaubt():
                return self._send(401, {"error": "Token fehlt"})
            laenge = int(self.headers.get("Content-Length", "0"))
            daten = json.loads(self.rfile.read(laenge) or b"{}")
            if url.path in ("/api/hochladen", "/api/loeschen", "/api/neu_abgleichen"):
                liste = daten.get("strecken", daten.get("ids", []))
                print(f"{datetime.now():%H:%M:%S} POST {url.path} von {self.client_address[0]}: {len(liste)} Einträge", flush=True)
            if url.path == "/api/hochladen":
                n = hochladen(daten.get("strecken", []))
                fusswege_verbinden(3)
                autostart_ergaenzen(3)   # gleich mitnehmen, damit die App die Lücke sofort abholt
                return self._send(200, {"ok": True, "anzahl": n})
            if url.path == "/api/linien_fein":
                ids = [str(x) for x in daten.get("ids", [])][:600]
                linien = []
                for z in db().execute("SELECT id, fein FROM strecken WHERE fein IS NOT NULL AND id IN (%s)" % ",".join("?" * len(ids)), ids) if ids else []:
                    linien.append({"id": z["id"], "s": z["fein"]})
                return self._send(200, {"linien": linien})
            if url.path == "/api/neu_abgleichen":
                ids = [str(x) for x in daten.get("ids", [])]
                db().executemany("UPDATE strecken SET status='wartet' WHERE id=?", [(i,) for i in ids])
                db().commit()
                return self._send(200, {"ok": True})
            if url.path == "/api/korrigieren":
                return self._send(200, korrigieren(daten))
            if url.path == "/api/loeschen":
                ids = [str(x) for x in daten.get("ids", [])]
                # Gelöschte geschätzte Lücken merken, sonst legt der NUC sie wieder an
                db().executemany("INSERT OR IGNORE INTO luecke_geloescht SELECT id FROM strecken WHERE id=? AND quelle='luecke'",
                                 [(i,) for i in ids])
                db().executemany("DELETE FROM strecken WHERE id=?", [(i,) for i in ids])
                db().commit()
                return self._send(200, {"ok": True})
            return self._send(404, {"error": "Unbekannt"})
        except Exception as e:  # noqa: BLE001
            return self._send(500, {"error": str(e)})



# ---------------------------------------------------------------- Google-Daten bereinigen

VMAX = {"auto": 55, "bus": 40, "bahn": 85, "rad": 14, "fuss": 7}   # m/s, darüber ist ein Sprung unmöglich


def ausreisser_weg(punkte, art):
    """Entfernt Punkte, die nur mit unmöglichem Tempo erreichbar wären.
    Google setzt z. B. an den Anfang einer Fahrt oft den Zielort („Magdeburg 11:54, Berlin 11:55“)."""
    vmax = VMAX.get(art, 55)

    def tempo(a, b):
        return abstand(a, b) / max(abs(b[2] - a[2]), 30)

    p = list(punkte)
    geaendert = True
    while geaendert and len(p) > 2:
        geaendert = False
        if tempo(p[0], p[1]) > vmax and (len(p) < 3 or tempo(p[1], p[2]) <= vmax):
            p.pop(0); geaendert = True; continue
        if tempo(p[-2], p[-1]) > vmax and (len(p) < 3 or tempo(p[-3], p[-2]) <= vmax):
            p.pop(); geaendert = True; continue
        for i in range(1, len(p) - 1):
            if tempo(p[i - 1], p[i]) > vmax and tempo(p[i], p[i + 1]) > vmax and tempo(p[i - 1], p[i + 1]) <= vmax:
                p.pop(i); geaendert = True; break
    return p


def google_reparieren():
    """Einmalig: Google-Strecken mit Sprüngen bereinigen und zu kurze Google-Kilometer berichtigen."""
    marke = os.path.join(os.path.dirname(DB), "reparatur-google-1.fertig")
    if os.path.exists(marke):
        return
    try:
        n_punkte = n_km = 0
        zeilen = db().execute("SELECT id, art, distanz, punkte FROM strecken WHERE quelle IN ('google','korr')").fetchall()
        for z in zeilen:
            alt = json.loads(z["punkte"] or "[]")
            if len(alt) < 2:
                continue
            neu = ausreisser_weg(alt, z["art"])
            meter = laenge(neu)
            dist = z["distanz"] or 0
            km_falsch = dist < 0.6 * meter and meter - dist > 2000
            if len(neu) == len(alt) and not km_falsch:
                continue
            n_punkte += len(neu) != len(alt)
            n_km += km_falsch
            db().execute("UPDATE strecken SET punkte=?, distanz=?, quelle='korr', status='wartet', ziel_lat=NULL, "
                         "ziel_lon=NULL, start_lat=NULL, start_lon=NULL WHERE id=?",
                         (json.dumps(neu), meter if km_falsch else dist, z["id"]))
        db().commit()
        with open(marke, "w") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M} Sprünge entfernt: {n_punkte}, km berichtigt: {n_km}\n")
        print(f"Google-Reparatur: {len(zeilen)} geprüft, Sprünge entfernt bei {n_punkte}, km berichtigt bei {n_km}", flush=True)
    except Exception as e:  # noqa: BLE001
        print("Google-Reparatur fehlgeschlagen:", e, flush=True)


def kurze_linien_neu():
    """Einmalig: Strecken, deren Linie viel kürzer ist als der Weg von Start zu Ziel, neu abgleichen."""
    marke = os.path.join(os.path.dirname(DB), "reparatur-kurz-2.fertig")
    if os.path.exists(marke):
        return
    try:
        n = 0
        for z in db().execute("SELECT id, punkte, spur FROM strecken WHERE status='fertig' AND spur IS NOT NULL "
                              "AND art NOT IN ('bus','bahn')").fetchall():
            p = json.loads(z["punkte"] or "[]")
            if len(p) < 2:
                continue
            luft = abstand(p[0], p[-1])
            roh = laenge(p)
            if luft < 1000 and roh < 3000:
                continue
            spur = dekodieren(z["spur"], 1e6)
            lang = laenge(spur)
            if (luft >= 1000 and lang < 0.6 * luft) or (roh >= 3000 and mittlerer_abstand(p) > 150 and lang < 0.85 * roh):
                db().execute("UPDATE strecken SET status='wartet' WHERE id=?", (z["id"],))
                n += 1
        db().commit()
        with open(marke, "w") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M} neu abgeglichen: {n}\n")
        print(f"Kurze Linien: {n} Strecken werden neu abgeglichen", flush=True)
    except Exception as e:  # noqa: BLE001
        print("Kurze Linien fehlgeschlagen:", e, flush=True)


def luecken_fuellen():
    """Lücken zwischen zwei Autofahrten (Google hatte keine Punkte) als geschätzte Strecke anlegen.
    Bedingung: Ende der einen und Start der nächsten Fahrt liegen weit auseinander, und die Zeit passt zum Fahren."""
    try:
        zeilen = db().execute("SELECT id, art, start, ende, punkte FROM strecken WHERE quelle != 'luecke' ORDER BY start").fetchall()
        neu = 0
        for a, b in zip(zeilen, zeilen[1:]):
            if a["art"] != "auto" or b["art"] != "auto":
                continue
            pa, pb = json.loads(a["punkte"] or "[]"), json.loads(b["punkte"] or "[]")
            if not pa or not pb:
                continue
            von, bis = pa[-1], pb[0]
            luft = abstand(von, bis)
            zeit = (b["start"] or 0) - (a["ende"] or a["start"] or 0)
            if not (20000 < luft < 600000) or zeit <= 0:
                continue
            tempo = luft / zeit                       # Luftlinie geteilt durch Zeit, m/s
            if not (5 <= tempo <= 40):                # langsamer: wohl woanders gewesen; schneller: Flug o. Ä.
                continue
            sid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"spurwerk-luecke:{a['id']}:{b['id']}")).upper()
            t0, t1 = a["ende"] or a["start"], b["start"]
            punkte = [[von[0], von[1], t0], [bis[0], bis[1], t1]]
            c = db().execute("INSERT OR IGNORE INTO strecken(id, art, start, ende, distanz, quelle, status, punkte, dichte, geaendert) "
                             "VALUES(?,?,?,?,?,?,?,?,?,?)",
                             (sid, "auto", t0, t1, luft, "luecke", "wartet", json.dumps(punkte), luft, time.time()))
            neu += c.rowcount
        db().commit()
        if neu:
            print(f"Lücken gefüllt: {neu} geschätzte Strecken angelegt", flush=True)
    except Exception as e:  # noqa: BLE001
        print("Lücken füllen fehlgeschlagen:", e, flush=True)


_fuss_sperre = threading.Lock()


def fusswege_verbinden(tage):
    """Kurze Lücken vor einem aufgenommenen Fußweg (Pause, Anfang verpasst) über die Wege
    schließen und als geschätzt speichern. Nur wenn der Weg kein Umweg ist und zeitlich zu schaffen war."""
    neu = 0
    try:
        with _fuss_sperre:
            zeilen = db().execute("SELECT id, art, quelle, start, ende, punkte FROM strecken WHERE quelle != 'luecke' AND start > ? "
                                  "ORDER BY start", (time.time() - tage * 86400,)).fetchall()
            for a, b in zip(zeilen, zeilen[1:]):
                if b["art"] != "fuss" or a["quelle"] != "app" or b["quelle"] != "app":
                    continue
                pa, pb = json.loads(a["punkte"] or "[]"), json.loads(b["punkte"] or "[]")
                if not pa or not pb:
                    continue
                von, bis = pa[-1], pb[0]
                luft = abstand(von, bis)
                t0, t1 = a["ende"] or a["start"], b["start"]
                # Pause während eines Spaziergangs – oder Anfang verpasst: Die Automatik startet erst unterwegs,
                # losgegangen bist du dort, wo die Strecke davor endete (zu Hause, am Auto).
                pause = a["art"] == "fuss" and t1 - t0 <= 7200
                if not (40 <= luft <= (1000 if pause else 400)) or not (0 < t1 - t0 <= 3 * 86400):
                    continue
                sid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"spurwerk-luecke:{a['id']}:{b['id']}")).upper()
                if db().execute("SELECT 1 FROM strecken WHERE id=? UNION SELECT 1 FROM luecke_geloescht WHERE id=?", (sid, sid)).fetchone():
                    continue
                try:
                    weg = routen([von, bis], "fuss")
                except (RuntimeError, OSError) as e:
                    print("Fußweg-Lücke: kein Weg gefunden:", e, flush=True)
                    continue
                meter = laenge(weg)
                if len(weg) < 2 or meter > 2 * luft + 100 or meter / (t1 - t0) > 2.5:
                    print(f"Fußweg-Lücke ausgelassen: Luftlinie {luft:.0f} m, Weg {meter:.0f} m, {(t1 - t0) / 60:.0f} min", flush=True)
                    continue
                start = max(t0, t1 - meter / 1.2)   # Pause davor nicht als Gehzeit zählen
                punkte = [[von[0], von[1], start], [bis[0], bis[1], t1]]
                db().execute("INSERT OR IGNORE INTO strecken(id, art, start, ende, distanz, quelle, status, punkte, dichte, geaendert) "
                             "VALUES(?,?,?,?,?,?,?,?,?,?)",
                             (sid, "fuss", start, t1, meter, "luecke", "laeuft", json.dumps(punkte), max(luft, 151), time.time()))
                speichere_spur(sid, weg)
                neu += 1
                print(f"Fußweg-Lücke gefüllt: {meter:.0f} m, {datetime.fromtimestamp(t0):%d.%m. %H:%M}–{datetime.fromtimestamp(t1):%H:%M}", flush=True)
    except Exception as e:  # noqa: BLE001
        print("Fußwege verbinden fehlgeschlagen:", e, flush=True)
    return neu


def autostart_ergaenzen(tage):
    """Autofahrt zu spät erkannt: Das Stück vom Parkplatz (Ende der letzten eigenen Autofahrt) bis zum ersten
    GPS-Punkt über die Straße als geschätzte Strecke ergänzen. Bis 250 m macht das schon anfang_ergaenzen."""
    try:
        with _fuss_sperre:
            zeilen = db().execute("SELECT id, quelle, start, ende, punkte FROM strecken WHERE art='auto' AND quelle != 'luecke' "
                                  "AND start > ? ORDER BY start", (time.time() - tage * 86400,)).fetchall()
            for a, b in zip(zeilen, zeilen[1:]):
                if a["quelle"] != "app" or b["quelle"] != "app":
                    continue
                pa, pb = json.loads(a["punkte"] or "[]"), json.loads(b["punkte"] or "[]")
                if not pa or not pb:
                    continue
                von, bis = pa[-1], pb[0]
                luft = abstand(von, bis)
                t0, t1 = a["ende"] or a["start"], b["start"]
                if not (250 < luft <= 3000) or not (0 < t1 - t0 <= 3 * 86400):
                    continue
                sid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"spurwerk-luecke:{a['id']}:{b['id']}")).upper()
                if db().execute("SELECT 1 FROM strecken WHERE id=? UNION SELECT 1 FROM luecke_geloescht WHERE id=?", (sid, sid)).fetchone():
                    continue
                # Die ersten Punkte der Fahrt mitgeben, damit der Weg in der richtigen Fahrtrichtung ankommt
                weiter = next((p for p in pb if abstand(bis, p) > 60), None)
                try:
                    weg = routen([von, bis, weiter] if weiter else [von, bis], "auto")
                except (RuntimeError, OSError) as e:
                    print("Autostart: kein Weg gefunden:", e, flush=True)
                    continue
                if weiter and len(weg) > 2:
                    weg = weg[:min(range(len(weg)), key=lambda i: abstand(weg[i], bis)) + 1] + [(bis[0], bis[1])]
                meter = laenge(weg)
                info = f"{datetime.fromtimestamp(t1):%d.%m. %H:%M}, Luftlinie {luft:.0f} m, Weg {meter:.0f} m, Pause {(t1 - t0) / 60:.0f} min"
                if len(weg) < 2 or meter > 2 * luft + 300 or meter / (t1 - t0) > 25:
                    print("Autostart ausgelassen:", info, flush=True)
                    continue
                start = max(t0, t1 - meter / 9)
                punkte = [[von[0], von[1], start], [bis[0], bis[1], t1]]
                db().execute("INSERT OR IGNORE INTO strecken(id, art, start, ende, distanz, quelle, status, punkte, dichte, geaendert) "
                             "VALUES(?,?,?,?,?,?,?,?,?,?)",
                             (sid, "auto", start, t1, meter, "luecke", "laeuft", json.dumps(punkte), luft, time.time()))
                speichere_spur(sid, weg)
                print("Autostart ergänzt:", info, flush=True)
    except Exception as e:  # noqa: BLE001
        print("Autostart ergänzen fehlgeschlagen:", e, flush=True)


def luecken_dauerhaft():
    fusswege_verbinden(60)
    autostart_ergaenzen(60)
    tag_pruefen(f"{datetime.now():%Y-%m-%d}")
    tag_pruefen("2026-12-22")
    while True:
        fusswege_verbinden(60)
        autostart_ergaenzen(60)
        luecken_fuellen()
        time.sleep(6 * 3600)


def tag_pruefen(datum):
    """Diagnose: alle Strecken eines Tages mit Punkten ins Log."""
    try:
        von = datetime.strptime(datum, "%Y-%m-%d").timestamp()
        for z in db().execute("SELECT id, art, quelle, status, fehler, start, ende, distanz, punkte, spur FROM strecken "
                              "WHERE start >= ? AND start < ? ORDER BY start", (von, von + 86400)):
            p = json.loads(z["punkte"] or "[]")
            spur = dekodieren(z["spur"], 1e6) if z["spur"] else []
            sp = spur
            sprung = max((abstand(sp[i - 1], sp[i]) for i in range(1, len(sp))), default=0)
            print("TAG", z["id"][:8], z["art"], z["quelle"], z["status"], z["fehler"], f"spursprung={sprung/1000:.1f}",
                  f"{datetime.fromtimestamp(z['start']):%H:%M}-{datetime.fromtimestamp(z['ende'] or z['start']):%H:%M}",
                  f"dist={(z['distanz'] or 0)/1000:.1f} roh={laenge(p)/1000 if len(p)>1 else 0:.1f} spur={laenge(spur)/1000 if len(spur)>1 else 0:.1f} n={len(p)}",
                  " ".join(f"{a:.3f},{b:.3f}@{datetime.fromtimestamp(t):%H:%M}" for a, b, t in p[:: max(1, len(p) // 25)]),
                  flush=True)
    except Exception as e:  # noqa: BLE001
        print("TAG fehler", e, flush=True)


if __name__ == "__main__":
    einrichten()
    threading.Thread(target=google_reparieren, daemon=True).start()
    threading.Thread(target=kurze_linien_neu, daemon=True).start()
    threading.Thread(target=luecken_dauerhaft, daemon=True).start()
    threading.Thread(target=arbeiter, daemon=True).start()
    print(f"Spurwerk-Server auf Port {PORT}, Valhalla {VALHALLA}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
