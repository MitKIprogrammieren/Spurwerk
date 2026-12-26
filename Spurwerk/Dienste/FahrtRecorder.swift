import Foundation
import CoreLocation
import CoreMotion
import SwiftData
import UIKit

/// Zeichnet Strecken per GPS auf – Auto, zu Fuß oder Fahrrad.
/// Von Hand oder automatisch, sobald das iPhone erkennt, dass du fährst bzw. läufst.
@MainActor
final class FahrtRecorder: NSObject, ObservableObject {
    static let shared = FahrtRecorder()

    @Published private(set) var nimmtAuf = false
    @Published private(set) var art: FahrtArt = .auto
    @Published private(set) var livePunkte: [CLLocationCoordinate2D] = []
    @Published private(set) var liveDistanz: Double = 0
    /// Echte Distanz der laufenden Aufnahme. Angezeigt (liveDistanz/livePunkte) wird nur im Vordergrund –
    /// jede Änderung im Hintergrund ließe sonst Karte und Oberfläche neu rechnen und kostet Akku.
    private var distanz: Double = 0
    @Published private(set) var startZeit: Date?
    @Published private(set) var berechtigung: CLAuthorizationStatus = .notDetermined

    private(set) var container: ModelContainer?

    private let manager = CLLocationManager()
    private let bewegung = CMMotionActivityManager()
    private var punkte: [Punkt] = []
    private var letzterOrt: CLLocation?
    private var aktuelleFahrt: Fahrt?
    private var letztesSpeichern = Date.distantPast
    private var letzteBewegung = Date()
    private var gehenSeit: Date?
    private var automatischGestartet = false
    private var pruefTimer: Timer?
    private var hintergrundSitzung: CLBackgroundActivitySession?
    private var bewegungLaeuft = false
    /// Nach einem verworfenen Mini-Fußweg eine Weile keine neue Fußaufnahme starten.
    private var fussPauseBis = Date.distantPast
    private var miniFusswege = 0
    /// Nach dem Verlassen des Parkplatz-Zauns: kurz GPS mitschreiben, bis klar ist, ob wir fahren.
    private var probeBis: Date?
    private var probePunkte: [Punkt] = []
    private var letzteProbePruefung = Date.distantPast
    /// Mitte des Zauns, den wir zuletzt verlassen haben (Auto oder Ende eines Fußwegs)
    private var zaunMitte: CLLocation?
    /// Wie viele GPS-Punkte hintereinander bei einem Fußweg schon Autotempo hatten
    private var schnellePunkte = 0
    /// Wann die letzte Aufnahme endete – Bewegungsdaten davor zählen nicht für einen neuen Start
    private var letztesEnde = Date.distantPast

    /// So lange darf man stehen, bevor die Aufnahme endet. Zu Fuß gehören Pausen (Spielplatz, See) dazu.
    private static func pauseErlaubt(_ art: FahrtArt) -> TimeInterval { art == .fuss ? 900 : 300 }
    /// So lange ohne neuen Punkt, bis die Aufnahme als hängen geblieben gilt. Muss über der Pause liegen:
    /// Im Stehen kommen keine Punkte.
    private static func haengtNach(_ art: FahrtArt) -> TimeInterval { art == .fuss ? 1020 : 600 }

    // MARK: - Einstellungen

    /// Autofahrten automatisch aufzeichnen (Schlüssel „automatik“ aus der ersten Version).
    var automatikAuto: Bool {
        get { UserDefaults.standard.object(forKey: "automatik") as? Bool ?? true }
        set { einstellen("automatik", newValue) }
    }

    /// Fußwege automatisch aufzeichnen.
    var automatikFuss: Bool {
        get { UserDefaults.standard.object(forKey: "automatikFuss") as? Bool ?? false }
        set { einstellen("automatikFuss", newValue) }
    }

    var automatik: Bool { automatikAuto || automatikFuss }

    private func einstellen(_ schluessel: String, _ wert: Bool) {
        objectWillChange.send()
        UserDefaults.standard.set(wert, forKey: schluessel)
        if wert && manager.authorizationStatus == .authorizedWhenInUse {
            manager.requestAlwaysAuthorization()
        }
        automatikAnwenden()
    }

    override init() {
        super.init()
        manager.delegate = self
        manager.pausesLocationUpdatesAutomatically = false
        berechtigung = manager.authorizationStatus
    }

    func vorbereiten(container: ModelContainer) {
        self.container = container
        abgebrocheneFahrtenRetten()
        automatikAnwenden()
    }

    func berechtigungAnfragen() {
        switch manager.authorizationStatus {
        case .notDetermined: manager.requestWhenInUseAuthorization()
        case .authorizedWhenInUse: manager.requestAlwaysAuthorization()
        default: break
        }
    }

    // MARK: - Aufnahme

    func starten(_ art: FahrtArt, automatisch: Bool = false) {
        guard !nimmtAuf, let container else { return }
        if manager.authorizationStatus == .notDetermined {
            manager.requestWhenInUseAuthorization()
        }
        let fahrt = Fahrt(start: Date(), art: art)
        // Was seit dem Verlassen des Parkplatzes schon mitgeschrieben wurde, gehört zur Fahrt
        let vorlauf = art == .rad ? [] : probePunkte
        if let erster = vorlauf.first { fahrt.start = Date(timeIntervalSince1970: erster.zeit) }
        probeBis = nil
        probePunkte = []
        container.mainContext.insert(fahrt)
        try? container.mainContext.save()

        self.art = art
        aktuelleFahrt = fahrt
        punkte = vorlauf
        livePunkte = vorlauf.map { CLLocationCoordinate2D(latitude: $0.lat, longitude: $0.lon) }
        distanz = 0
        for i in vorlauf.indices.dropFirst() {
            distanz += CLLocation(latitude: vorlauf[i - 1].lat, longitude: vorlauf[i - 1].lon)
                .distance(from: CLLocation(latitude: vorlauf[i].lat, longitude: vorlauf[i].lon))
        }
        liveDistanz = distanz
        letzterOrt = vorlauf.last.map { CLLocation(latitude: $0.lat, longitude: $0.lon) }
        startZeit = fahrt.start
        letzteBewegung = Date()
        gehenSeit = nil
        automatischGestartet = automatisch
        schnellePunkte = 0
        nimmtAuf = true

        ortungEinstellen(art)
        manager.allowsBackgroundLocationUpdates = true
        manager.showsBackgroundLocationIndicator = true
        hintergrundSitzung?.invalidate()
        hintergrundSitzung = CLBackgroundActivitySession()
        manager.startUpdatingLocation()

        pruefTimer?.invalidate()
        pruefTimer = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.stillstandPruefen() }
        }
    }

    func beenden() {
        guard nimmtAuf else { return }
        manager.stopUpdatingLocation()
        manager.allowsBackgroundLocationUpdates = false
        pruefTimer?.invalidate()
        pruefTimer = nil
        hintergrundSitzung?.invalidate()
        hintergrundSitzung = nil
        nimmtAuf = false
        startZeit = nil
        letztesEnde = Date()

        guard let fahrt = aktuelleFahrt, let container else { return }
        aktuelleFahrt = nil
        let context = container.mainContext

        if distanz < fahrt.art.mindestStrecke {
            context.delete(fahrt)
        } else {
            if fahrt.art == .fuss { miniFusswege = 0 }
            fahrt.punkte = punkte
            fahrt.distanzMeter = distanz
            // Ende = letzter echter Punkt (nicht „jetzt“ – die App kann eingeschlafen gewesen sein)
            fahrt.ende = punkte.last.map { Date(timeIntervalSince1970: $0.zeit) } ?? Date()
            fahrt.status = .wartet
            fahrt.dichte = mittlererAbstand(punkte)
            fahrt.mussHoch = true
            if let p = punkte.last {
                // Auto: Zaun um den Parkplatz. Fußweg: Zaun um den Ort, an dem du jetzt bist
                // (Café, Imbiss …), damit auch der Rückweg aufgenommen wird.
                if fahrt.art == .auto { parkZaunSetzen(lat: p.lat, lon: p.lon, id: "parkplatz") }
                if fahrt.art == .fuss { parkZaunSetzen(lat: p.lat, lon: p.lon, id: "halt") }
            }
        }
        try? context.save()
        livePunkte = []
        liveDistanz = 0
        punkte = []

        Task { await Abgleich.shared.ausstehendeAbgleichen(container: container) }
    }

    private func fortsetzen(_ fahrt: Fahrt) {
        art = fahrt.art
        aktuelleFahrt = fahrt
        punkte = fahrt.punkte
        livePunkte = punkte.map { CLLocationCoordinate2D(latitude: $0.lat, longitude: $0.lon) }
        distanz = fahrt.distanzMeter
        liveDistanz = distanz
        letzterOrt = punkte.last.map { CLLocation(latitude: $0.lat, longitude: $0.lon) }
        startZeit = fahrt.start
        letzteBewegung = Date()
        gehenSeit = nil
        automatischGestartet = true
        nimmtAuf = true
        ortungEinstellen(art)
        manager.allowsBackgroundLocationUpdates = true
        manager.showsBackgroundLocationIndicator = true
        hintergrundSitzung?.invalidate()
        hintergrundSitzung = CLBackgroundActivitySession()
        manager.startUpdatingLocation()
        pruefTimer?.invalidate()
        pruefTimer = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.stillstandPruefen() }
        }
    }

    private var imVordergrund: Bool { UIApplication.shared.applicationState == .active }

    /// Anzeige auf den Stand der Aufnahme bringen (nur im Vordergrund).
    private func anzeigeAktualisieren() {
        guard imVordergrund else { return }
        if livePunkte.count != punkte.count {
            livePunkte = punkte.map { CLLocationCoordinate2D(latitude: $0.lat, longitude: $0.lon) }
        }
        if abs(liveDistanz - distanz) > 1 { liveDistanz = distanz }
    }

    /// Wie genau und wie oft geortet wird. Für die Straßenzuordnung reicht ein Punkt alle 20–30 m –
    /// „Navigation“-Genauigkeit und Punkte alle 5 m kosten deutlich mehr Akku, ohne die Linie zu verbessern.
    private func ortungEinstellen(_ art: FahrtArt) {
        switch art {
        case .auto:
            manager.activityType = .automotiveNavigation
            manager.desiredAccuracy = kCLLocationAccuracyBest
            manager.distanceFilter = 20
        case .bus, .bahn:
            manager.activityType = .otherNavigation
            manager.desiredAccuracy = kCLLocationAccuracyBest
            manager.distanceFilter = 30
        case .fuss:
            manager.activityType = .fitness
            manager.desiredAccuracy = kCLLocationAccuracyBest
            manager.distanceFilter = 8
        case .rad:
            manager.activityType = .fitness
            manager.desiredAccuracy = kCLLocationAccuracyBest
            manager.distanceFilter = 10
        }
    }

    private func zwischenspeichern() {
        guard let fahrt = aktuelleFahrt else { return }
        fahrt.punkte = punkte
        fahrt.distanzMeter = distanz
        try? container?.mainContext.save()
        letztesSpeichern = Date()
    }

    /// App kommt nach vorne: eine automatisch gestartete Aufnahme, die seit über 10 Minuten keinen Punkt
    /// mehr bekommen hat, hing (App eingeschlafen) → am letzten Punkt abschließen.
    func aufwachen() {
        anzeigeAktualisieren()
        guard nimmtAuf, automatischGestartet else { return }
        if let alt = punkte.last, Date().timeIntervalSince1970 - alt.zeit > Self.haengtNach(art) {
            beenden()
        } else {
            stillstandPruefen()
        }
    }

    private func stillstandPruefen() {
        guard nimmtAuf else { return }
        if Date().timeIntervalSince(letztesSpeichern) > 120 { zwischenspeichern() }
        anzeigeAktualisieren()
        guard automatischGestartet, let start = startZeit else { return }
        let jetzt = Date()

        switch art {
        case .auto:
            // 5 Minuten kein Fahren → geparkt
            if jetzt.timeIntervalSince(letzteBewegung) > 300 {
                beenden()
            } else if let g = gehenSeit, jetzt.timeIntervalSince(g) > 90 {
                // ausgestiegen und losgelaufen → Autofahrt fertig, ggf. Fußweg anfangen
                beenden()
                if automatikFuss { starten(.fuss, automatisch: true) }
            }
        case .fuss, .rad, .bus, .bahn:
            if jetzt.timeIntervalSince(letzteBewegung) > Self.pauseErlaubt(art) {
                beenden()
            } else if jetzt.timeIntervalSince(start) > 180 && distanz < 100 {
                // nur in der Wohnung herumgelaufen → GPS wieder aus, spart Akku
                // Mehrere Mini-Fußwege hintereinander (z. B. auf der Baustelle): Pause wächst bis 1 Stunde
                miniFusswege += 1
                fussPauseBis = jetzt.addingTimeInterval(min(Double(miniFusswege) * 900, 3600))
                beenden()
            }
        }
    }

    /// Falls die App während einer Aufnahme beendet wurde (z. B. von iOS wegen Speicher):
    /// Liegt der letzte Punkt keine 5 Minuten (zu Fuß 15) zurück, geht dieselbe Fahrt einfach weiter.
    /// Ältere Aufnahmen werden abgeschlossen und behalten.
    private func abgebrocheneFahrtenRetten() {
        guard let context = container?.mainContext else { return }
        let beschreibung = FetchDescriptor<Fahrt>(predicate: #Predicate { $0.statusText == "aufnahme" })
        var offen = ((try? context.fetch(beschreibung)) ?? []).sorted { $0.start > $1.start }
        if !nimmtAuf, let neueste = offen.first, let letzter = neueste.punkte.last,
           Date().timeIntervalSince1970 - letzter.zeit < Self.pauseErlaubt(neueste.art),
           manager.authorizationStatus == .authorizedAlways {
            offen.removeFirst()
            fortsetzen(neueste)
        }
        for fahrt in offen {
            if fahrt.distanzMeter < fahrt.art.mindestStrecke {
                context.delete(fahrt)
            } else {
                fahrt.ende = fahrt.punkte.last.map { Date(timeIntervalSince1970: $0.zeit) } ?? fahrt.start
                fahrt.status = .wartet
            }
        }
        try? context.save()
    }

    // MARK: - Automatik

    private func automatikAnwenden() {
        let erlaubt = manager.authorizationStatus == .authorizedAlways
        guard automatik, erlaubt else {
            manager.stopMonitoringSignificantLocationChanges()
            if bewegungLaeuft { bewegung.stopActivityUpdates(); bewegungLaeuft = false }
            return
        }
        // Weckt die App auch dann, wenn sie geschlossen ist (bei größeren Ortswechseln).
        manager.startMonitoringSignificantLocationChanges()
        if CMMotionActivityManager.isActivityAvailable() && !bewegungLaeuft {
            bewegungLaeuft = true
            bewegung.startActivityUpdates(to: .main) { [weak self] aktivitaet in
                guard let aktivitaet else { return }
                Task { @MainActor in self?.bewegungErkannt(aktivitaet) }
            }
        }
    }

    private func bewegungErkannt(_ a: CMMotionActivity) {
        let sicher = a.confidence != .low
        if a.automotive && sicher {
            gehenSeit = nil
            if nimmtAuf && art == .auto { letzteBewegung = Date() }
            // Vom Fußweg ins Auto gestiegen → Fußweg beenden, Autofahrt starten
            if nimmtAuf && art == .fuss && automatischGestartet { umsteigenAufAuto(); return }
            if !nimmtAuf && automatikAuto { starten(.auto, automatisch: true) }
        } else if (a.walking || a.running) && sicher {
            if gehenSeit == nil { gehenSeit = Date() }
            if nimmtAuf && art == .fuss { letzteBewegung = Date() }
            if !nimmtAuf && automatikFuss && Date() > fussPauseBis { starten(.fuss, automatisch: true) }
        } else if a.cycling && sicher {
            if nimmtAuf && art == .rad { letzteBewegung = Date() }
        } else if a.stationary {
            gehenSeit = nil
        }
    }

    // MARK: - Parkplatz-Zaun

    /// Unsichtbarer Zaun (50 m) um das geparkte Auto bzw. das Ende eines Fußwegs. Gehst oder fährst du los,
    /// weckt iOS die App beim Verlassen des Zauns – deutlich früher als die stromsparende Ortung (~500 m).
    /// iOS löst kleine Zäune oft erst nach ~100 m aus; die genaue Prüfung macht danach das GPS.
    private func parkZaunSetzen(lat: Double, lon: Double, id: String) {
        for r in manager.monitoredRegions where r.identifier == id { manager.stopMonitoring(for: r) }
        guard automatik, CLLocationManager.isMonitoringAvailable(for: CLCircularRegion.self) else { return }
        let zaun = CLCircularRegion(center: CLLocationCoordinate2D(latitude: lat, longitude: lon),
                                    radius: 50, identifier: id)
        zaun.notifyOnEntry = false
        zaun.notifyOnExit = true
        manager.startMonitoring(for: zaun)
    }

    fileprivate func parkZaunVerlassen(_ mitte: CLLocationCoordinate2D) {
        guard automatik, !nimmtAuf else { return }
        zaunMitte = CLLocation(latitude: mitte.latitude, longitude: mitte.longitude)
        // Bis zu 2,5 Minuten GPS mitschreiben; fahren wir, beginnt die Fahrt mit diesen Punkten.
        probeBis = Date().addingTimeInterval(150)
        probePunkte = []
        manager.activityType = .automotiveNavigation
        manager.desiredAccuracy = kCLLocationAccuracyBest
        manager.distanceFilter = 10
        manager.allowsBackgroundLocationUpdates = true
        hintergrundSitzung?.invalidate()
        hintergrundSitzung = CLBackgroundActivitySession()
        manager.startUpdatingLocation()
        // Falls keine Punkte mehr kommen (Auto steht doch): GPS nach Ablauf sicher wieder aus
        Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(155))
            guard let self, let bis = self.probeBis, Date() >= bis else { return }
            self.probeBeenden()
        }
    }

    private func probeBeenden() {
        probeBis = nil
        probePunkte = []
        guard !nimmtAuf else { return }
        manager.stopUpdatingLocation()
        manager.allowsBackgroundLocationUpdates = false
        hintergrundSitzung?.invalidate()
        hintergrundSitzung = nil
    }

    /// Nach einem Aufwecken durch Ortswechsel: nachsehen, ob wir fahren oder laufen.
    private func nachAufweckenPruefen(_ ort: CLLocation) {
        guard automatik, !nimmtAuf else { return }
        if automatikAuto && ort.speed > 8 { // über ca. 30 km/h
            starten(.auto, automatisch: true)
            return
        }
        guard CMMotionActivityManager.isActivityAvailable() else { return }
        // Nur die letzten 5 Minuten – aber nichts von vor dem Ende der letzten Aufnahme.
        // Sonst zählt beim Aussteigen die gerade beendete Autofahrt noch als „im Auto“ und es startet
        // sofort eine neue Aufnahme, die dann bis zur nächsten Fahrt offen bleibt.
        let ab = max(Date().addingTimeInterval(-300), letztesEnde.addingTimeInterval(60))
        guard ab < Date() else { return }
        bewegung.queryActivityStarting(from: ab, to: Date(), to: .main) { [weak self] liste, _ in
            let letzte = liste?.last(where: { $0.confidence != .low })
            let imAuto = letzte?.automotive == true
            let zuFuss = letzte?.walking == true || letzte?.running == true
            Task { @MainActor in
                guard let self, !self.nimmtAuf else { return }
                if imAuto && self.automatikAuto {
                    self.starten(.auto, automatisch: true)
                } else if zuFuss && self.automatikFuss && Date() > self.fussPauseBis {
                    self.starten(.fuss, automatisch: true)
                }
            }
        }
    }

    fileprivate func orteEmpfangen(_ orte: [CLLocation]) {
        guard nimmtAuf else {
            if let bis = probeBis {
                guard Date() < bis else { probeBeenden(); return }
                for ort in orte where ort.horizontalAccuracy > 0 && ort.horizontalAccuracy < 40 {
                    probePunkte.append(Punkt(lat: ort.coordinate.latitude, lon: ort.coordinate.longitude,
                                             zeit: ort.timestamp.timeIntervalSince1970,
                                             genauigkeit: ort.horizontalAccuracy, tempo: ort.speed))
                }
                // Zu Fuß losgegangen? Mehr als 70 m vom Zaun weg, aber langsam → Fußweg mit diesen Punkten
                if automatikFuss, let mitte = zaunMitte, let letzter = orte.last,
                   letzter.horizontalAccuracy > 0, letzter.horizontalAccuracy < 30,
                   letzter.distance(from: mitte) > 70, letzter.speed >= 0, letzter.speed < 2.5 {
                    starten(.fuss, automatisch: true)
                    return
                }
                // Nicht bei jedem Punkt nachfragen – alle 15 s reicht
                if let letzter = orte.last, letzter.speed > 8 || Date().timeIntervalSince(letzteProbePruefung) > 15 {
                    letzteProbePruefung = Date()
                    nachAufweckenPruefen(letzter)
                }
                return
            }
            if let letzter = orte.last { nachAufweckenPruefen(letzter) }
            return
        }
        // Hing die Aufnahme? (App war eingeschlafen, z. B. über Nacht.) Großer Zeitsprung zum letzten Punkt →
        // alte Aufnahme am letzten Punkt abschließen und die neuen Orte frisch bewerten.
        if let alt = punkte.last, let neu = orte.last, neu.timestamp.timeIntervalSince1970 - alt.zeit > Self.haengtNach(art) {
            beenden()
            orteEmpfangen(orte)
            return
        }
        let bewegtAb: Double = art == .auto ? 2.5 : 0.7   // m/s
        let maxUngenau: Double = art == .auto ? 40 : 30
        for ort in orte {
            guard ort.horizontalAccuracy > 0, ort.horizontalAccuracy < maxUngenau else { continue }
            if let vorher = letzterOrt {
                let abstand = ort.distance(from: vorher)
                if abstand < 3 { continue }
                distanz += abstand
            }
            letzterOrt = ort
            if ort.speed > bewegtAb { letzteBewegung = Date() }
            punkte.append(Punkt(lat: ort.coordinate.latitude,
                                lon: ort.coordinate.longitude,
                                zeit: ort.timestamp.timeIntervalSince1970,
                                genauigkeit: ort.horizontalAccuracy,
                                tempo: ort.speed))
            // Zu Fuß losgegangen und dann ins Auto gestiegen: Das iPhone meldet „im Auto“ nicht immer.
            // Mehrere Punkte über 25 km/h → Fußweg hier beenden, ab da Autofahrt.
            if art == .fuss && automatischGestartet {
                schnellePunkte = ort.speed > 7 ? schnellePunkte + 1 : 0
                if schnellePunkte >= 4 {
                    umsteigenAufAuto()
                    return
                }
            }
        }
        if Date().timeIntervalSince(letztesSpeichern) > 120 { zwischenspeichern() }
        anzeigeAktualisieren()
    }

    /// Teilt die laufende Fußweg-Aufnahme: alles bis zum letzten langsamen Punkt bleibt Fußweg,
    /// der Rest wird der Anfang einer neuen Autofahrt.
    private func umsteigenAufAuto() {
        schnellePunkte = 0
        // letzter Punkt, an dem man noch ging (unter ~11 km/h)
        var teil = punkte.count
        while teil > 0, punkte[teil - 1].tempo > 3 { teil -= 1 }
        let autoAnfang = Array(punkte[max(0, teil - 1)...])
        punkte = Array(punkte[..<teil])
        distanz = 0
        for i in punkte.indices.dropFirst() {
            distanz += CLLocation(latitude: punkte[i - 1].lat, longitude: punkte[i - 1].lon)
                .distance(from: CLLocation(latitude: punkte[i].lat, longitude: punkte[i].lon))
        }
        beenden()
        guard automatikAuto else { return }
        probePunkte = autoAnfang
        starten(.auto, automatisch: true)
    }

    fileprivate func berechtigungGeaendert() {
        berechtigung = manager.authorizationStatus
        automatikAnwenden()
    }
}

extension FahrtRecorder: CLLocationManagerDelegate {
    nonisolated func locationManager(_ manager: CLLocationManager, didUpdateLocations locations: [CLLocation]) {
        Task { @MainActor in self.orteEmpfangen(locations) }
    }

    nonisolated func locationManagerDidChangeAuthorization(_ manager: CLLocationManager) {
        Task { @MainActor in self.berechtigungGeaendert() }
    }

    nonisolated func locationManager(_ manager: CLLocationManager, didFailWithError error: Error) {}

    nonisolated func locationManager(_ manager: CLLocationManager, didExitRegion region: CLRegion) {
        guard region.identifier == "parkplatz" || region.identifier == "halt",
              let kreis = region as? CLCircularRegion else { return }
        let mitte = kreis.center
        Task { @MainActor in self.parkZaunVerlassen(mitte) }
    }
}
