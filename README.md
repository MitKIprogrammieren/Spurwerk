# Spurwerk

iPhone-App, die aufzeichnet, wo du gefahren und gelaufen bist – sauber auf Straßen und Wegen statt Zick-Zack-Linien.

- **Aufnahme:** Auto, zu Fuß oder Fahrrad – von Hand oder automatisch, sobald das iPhone erkennt, dass du fährst oder läufst (Standort „Immer“ nötig).
- **Fußwege** werden auf Geh-/Feldwege gelegt (Valhalla-Profil „pedestrian“), Autofahrten nur auf Straßen.
- **Auf die Straße legen:** Die rohen GPS-Punkte gehen an Valhalla auf dem Proxmox-NUC (Map-Matching mit OpenStreetMap).
  Erst Heimnetz (`http://192.168.1.30:8002`), sonst Tailscale. Ist nichts erreichbar, wartet die Fahrt.
- **Karte:** alle Fahrten übereinander (türkis = Auto, lila = zu Fuß, rot = Rad; gestrichelt = wartet noch auf Abgleich), oben filterbar.
- **Bus und Bahn:** Aufnahme lange drücken → „Bus“ oder „Bahn“ (U-Bahn, S-Bahn, Tram, Regio), oder bei einer Strecke die Art ändern.
  Der NUC sucht über die Fahrplanauskunft (erst BVG `v6.bvg.transport.rest`, dann DB `v6.db.transport.rest`) die Verbindung,
  die zu Start, Ziel und Uhrzeit passt, und legt die Strecke auf den echten Linienverlauf – auch unterirdisch ohne GPS.
  Die Linie (z. B. „U8 Hermannplatz → Alexanderplatz“) steht in der Liste. Ältere Fahrten: gleicher Wochentag/Uhrzeit im aktuellen Fahrplan.
  Kein Treffer: Bus über die Straße (Valhalla-Profil „bus“), Bahn als GPS-Linie. Google-Zeitachse: Bus/U-Bahn/Tram/Zug werden jetzt mit übernommen.
- **Export:** jede Strecke als GPX.
- **Google-Zeitachse importieren:** Export aus der Google-Maps-App (iPhone- und Android-Format sowie alter Takeout) einlesen – Auto-, Fuß- und Radstrecken werden übernommen und ebenfalls auf die Straßen gelegt.
- **Aussehen:** gedämpfte Karte mit leuchtenden Linien, Tageskarte mit heutigen Kilometern, Dunkel/Hell/System wählbar.

## Bauen (Mac)

```
./bauen.sh
```

Ergebnis: `Spurwerk.ipa` → per AirDrop aufs iPhone → in SideStore mit „+“ hinzufügen.
Sobald das Projekt auf GitHub liegt, baut GitHub Actions die IPA bei jedem Push automatisch (Release „latest“).

## Kartendienst

`valhalla/compose.yaml` läuft auf dem NUC als Stack `spurwerk-valhalla`.
Test: `http://192.168.1.30:8002/status`

## Spurwerk-Server (NUC)

`server/` – Stack `spurwerk` auf dem NUC, Port **8084** (Browser: http://192.168.1.30:8084).
Der Container holt `server.py` und `index.html` bei jedem Start aus diesem Repo (Branch main) – nach einem Push reicht ein Neustart des Stacks.
Speichert alle Strecken (SQLite unter /opt/stacks/spurwerk/daten), legt wartende Strecken selbst mit Valhalla
auf die Straße und zeigt Karte + Streckenliste im Browser (Tag/Woche/Monat/Jahr/Alles).
Die App lädt neue/geänderte Strecken hoch (`/api/hochladen`) und holt fertige Linien ab (`/api/abholen`).
Ist der Server nicht erreichbar, gleicht die App wie früher selbst über Valhalla ab.
