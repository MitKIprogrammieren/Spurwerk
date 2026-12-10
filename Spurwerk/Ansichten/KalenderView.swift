import SwiftUI
import SwiftData

/// Monatskalender: zeigt pro Tag die gefahrenen km, Tippen springt zu diesem Tag.
struct KalenderView: View {
    @Environment(\.modelContext) private var context
    @Environment(\.dismiss) private var dismiss
    @ObservedObject private var zeit = ZeitFilter.shared

    @State private var monat: Date
    @State private var tage: [Date: TagWert] = [:]

    private struct TagWert {
        var meter: Double = 0
        var anzahl = 0
    }

    private static let kalender: Calendar = {
        var k = Calendar(identifier: .gregorian)
        k.locale = Locale(identifier: "de_DE")
        k.firstWeekday = 2
        return k
    }()
    private var kal: Calendar { Self.kalender }
    private let de = Locale(identifier: "de_DE")

    // Spurwerk-Farben: leuchtendes Türkis wie die Linien, Cyan für Auswahl und Knöpfe
    private let tuerkis = Color(red: 0.37, green: 0.90, blue: 0.72)
    private let tuerkisHell = Color(red: 0.72, green: 0.96, blue: 0.87)
    private let cyan = Color(red: 0.13, green: 0.83, blue: 0.93)
    private let cyanDunkel = Color(red: 0.02, green: 0.15, blue: 0.17)
    private let leer = Color(red: 0.08, green: 0.09, blue: 0.11)
    static let hintergrund = Color(red: 0.05, green: 0.06, blue: 0.07)

    init() {
        let k = Self.kalender
        let z = ZeitFilter.shared
        let bezug = z.spanne == .alles ? Date() : z.bereich.von
        _monat = State(initialValue: k.dateInterval(of: .month, for: bezug)!.start)
    }

    private var monatsEnde: Date { kal.date(byAdding: .month, value: 1, to: monat)! }
    private var istAktuellerMonat: Bool { kal.isDate(monat, equalTo: Date(), toGranularity: .month) }

    private var leerAmAnfang: Int {
        (kal.component(.weekday, from: monat) - kal.firstWeekday + 7) % 7
    }

    private var tageImMonat: [Date] {
        let n = kal.range(of: .day, in: .month, for: monat)!.count
        return (0..<n).map { kal.date(byAdding: .day, value: $0, to: monat)! }
    }

    private var gewaehlterTag: Date? {
        zeit.spanne == .tag ? kal.startOfDay(for: zeit.bereich.von) : nil
    }

    var body: some View {
        VStack(spacing: 12) {
            kopf
            raster
                .gesture(DragGesture(minimumDistance: 30).onEnded { g in
                    if g.translation.width < -50 { blaettern(1) }
                    if g.translation.width > 50 { blaettern(-1) }
                })
            HStack(spacing: 10) {
                knopf("Heute") { zeit.zeigeTag(Date()) }
                knopf("Ganzen Monat") { zeit.zeigeMonat(monat) }
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 16)
        .padding(.top, 20)
        .foregroundStyle(.white)
        .tint(cyan)
        .onAppear(perform: laden)
        .onChange(of: monat) { _, _ in laden() }
    }

    private func knopf(_ titel: String, _ aktion: @escaping () -> Void) -> some View {
        Button {
            aktion(); dismiss()
        } label: {
            Text(titel)
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(cyan)
                .frame(maxWidth: .infinity, minHeight: 40)
                .background(Color(red: 0.11, green: 0.13, blue: 0.14), in: RoundedRectangle(cornerRadius: 12))
        }
        .buttonStyle(.plain)
    }

    private var kopf: some View {
        let summe = tage.values.reduce(0) { $0 + $1.meter }
        let anzahl = tage.values.reduce(0) { $0 + $1.anzahl }
        return HStack {
            Button { blaettern(-1) } label: {
                Image(systemName: "chevron.left").frame(width: 40, height: 40).foregroundStyle(cyan)
            }
            Spacer()
            VStack(spacing: 2) {
                Text(monat.formatted(.dateTime.month(.wide).year().locale(de)))
                    .font(.headline)
                Text(anzahl == 0 ? "Keine Strecken" : "\(Format.km(summe)) · \(anzahl) Strecken")
                    .font(.caption).foregroundStyle(.white.opacity(0.55))
            }
            Spacer()
            Button { blaettern(1) } label: {
                Image(systemName: "chevron.right").frame(width: 40, height: 40)
                    .foregroundStyle(istAktuellerMonat ? cyan.opacity(0.25) : cyan)
            }
            .disabled(istAktuellerMonat)
        }
        .font(.body.weight(.semibold))
    }

    private var raster: some View {
        let spalten = Array(repeating: GridItem(.flexible(), spacing: 4), count: 7)
        return LazyVGrid(columns: spalten, spacing: 4) {
            ForEach(["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"], id: \.self) {
                Text($0).font(.caption2).foregroundStyle(.white.opacity(0.4))
            }
            ForEach(0..<leerAmAnfang, id: \.self) { _ in Color.clear.frame(height: 46) }
            ForEach(tageImMonat, id: \.self) { tag in zelle(tag) }
        }
    }

    /// Stärke der Färbung: je mehr km (im Verhältnis zum stärksten Tag des Monats), desto kräftiger
    private func staerke(_ meter: Double) -> Double {
        let max = tage.values.map(\.meter).max() ?? 1
        guard max > 0 else { return 0.2 }
        return min(0.18 + (meter / max).squareRoot() * 0.5, 0.68)
    }

    private func zelle(_ tag: Date) -> some View {
        let wert = tage[tag]
        let zukunft = tag > Date()
        let gewaehlt = tag == gewaehlterTag
        let heute = kal.isDateInToday(tag)
        let flaeche: Color = gewaehlt ? cyan : (wert.map { tuerkis.opacity(staerke($0.meter)) } ?? leer)
        return Button {
            zeit.zeigeTag(tag)
            dismiss()
        } label: {
            VStack(spacing: 1) {
                Text("\(kal.component(.day, from: tag))")
                    .font(.subheadline.weight(heute || gewaehlt ? .bold : .medium))
                    .foregroundStyle(gewaehlt ? cyanDunkel : .white.opacity(zukunft ? 0.25 : 0.95))
                Text(wert.map { kmKurz($0.meter) } ?? " ")
                    .font(.system(size: 10, weight: .semibold))
                    .foregroundStyle(gewaehlt ? cyanDunkel : tuerkisHell)
                    .lineLimit(1).minimumScaleFactor(0.7)
            }
            .frame(maxWidth: .infinity, minHeight: 46)
            .background(RoundedRectangle(cornerRadius: 11).fill(flaeche))
            .overlay(
                RoundedRectangle(cornerRadius: 11)
                    .stroke(heute && !gewaehlt ? cyan : (wert != nil && !gewaehlt ? tuerkis.opacity(0.35) : .clear),
                            lineWidth: heute && !gewaehlt ? 1.5 : 0.5)
            )
            .shadow(color: gewaehlt ? cyan.opacity(0.5) : .clear, radius: 6)
        }
        .buttonStyle(.plain)
        .disabled(zukunft)
    }

    private func kmKurz(_ meter: Double) -> String {
        let km = meter / 1000
        return km < 10 ? String(format: "%.1f km", km).replacingOccurrences(of: ".", with: ",")
                       : "\(Int(km.rounded())) km"
    }

    private func blaettern(_ richtung: Int) {
        guard let neu = kal.date(byAdding: .month, value: richtung, to: monat) else { return }
        if neu > Date() { return }
        withAnimation(.snappy) { monat = neu }
    }

    private func laden() {
        let von = monat
        let bis = monatsEnde
        let abfrage = FetchDescriptor<Fahrt>(predicate: #Predicate { $0.start >= von && $0.start < bis })
        var neu: [Date: TagWert] = [:]
        for f in (try? context.fetch(abfrage)) ?? [] {
            let k = kal.startOfDay(for: f.start)
            var w = neu[k] ?? TagWert()
            w.meter += f.distanzMeter
            w.anzahl += 1
            neu[k] = w
        }
        tage = neu
    }
}
