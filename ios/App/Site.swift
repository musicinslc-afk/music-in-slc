import Foundation

/// Where the app points. Everything people see and use is the website; see app-shared.json.
enum Site {
    static let host = "musicinslc.com"
    static let home = URL(string: "https://musicinslc.com/?src=app")!

    static func owns(_ url: URL) -> Bool { url.scheme == "https" && url.host == host }

    /// Impact's ad tag stays out of the iPhone app, where Apple would count it as tracking.
    static let blocked = """
    [{"trigger":{"url-filter":"^https?://([^/]+\\\\.)?impactcdn\\\\.com/"},"action":{"type":"block"}}]
    """
}
