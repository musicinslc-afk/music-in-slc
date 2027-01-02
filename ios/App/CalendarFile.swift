import EventKit

/// Reads the one-show calendar files the site makes (icsText in web/details.js, calendar_file in ingest/build_pages.py).
struct CalendarFile {
    var title = "", place = "", notes = ""
    var url: URL?
    var start: Date
    var end: Date

    init?(_ text: String) {
        // Long lines continue on the next one, which then starts with a space
        let lines = text.replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\n ", with: "").split(separator: "\n")
        var fields: [String: String] = [:]
        for line in lines {
            guard let colon = line.firstIndex(of: ":") else { continue }
            let name = line[..<colon].split(separator: ";").first.map(String.init) ?? ""
            if fields[name] == nil { fields[name] = String(line[line.index(after: colon)...]) }
        }
        let dates = DateFormatter()
        dates.locale = Locale(identifier: "en_US_POSIX")
        dates.timeZone = TimeZone(identifier: "UTC")
        dates.dateFormat = "yyyyMMdd'T'HHmmss'Z'"
        guard let start = fields["DTSTART"].flatMap(dates.date(from:)) else { return nil }
        self.start = start
        end = fields["DTEND"].flatMap(dates.date(from:)) ?? start.addingTimeInterval(3 * 3600)
        title = Self.plain(fields["SUMMARY"])
        place = Self.plain(fields["LOCATION"])
        notes = Self.plain(fields["DESCRIPTION"])
        url = fields["URL"].flatMap(URL.init(string:))
    }

    private static func plain(_ value: String?) -> String {
        var out = "", escaped = false
        for c in value ?? "" {
            if escaped { out.append(c == "n" || c == "N" ? "\n" : c); escaped = false }
            else if c == "\\" { escaped = true }
            else { out.append(c) }
        }
        return out
    }

    func event(in store: EKEventStore) -> EKEvent {
        let e = EKEvent(eventStore: store)
        e.title = title; e.location = place; e.notes = notes; e.url = url
        e.startDate = start; e.endDate = end
        return e
    }
}
