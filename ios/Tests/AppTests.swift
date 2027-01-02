import EventKitUI
import SafariServices
import WebKit
import XCTest
@testable import MusicInSLC

/// Runs inside the app on a simulated iPhone, against the live site. The iPhone app workflow runs these.
@MainActor
final class AppTests: XCTestCase {
    private var app: WebViewController {
        let scene = UIApplication.shared.connectedScenes.first as! UIWindowScene
        return scene.windows.compactMap { $0.rootViewController as? WebViewController }.first!
    }
    private let env = ProcessInfo.processInfo.environment

    private func js(_ body: String) async throws -> Any? {
        try await app.webView.callAsyncJavaScript(body, contentWorld: .page)
    }
    private func until(_ what: String, _ seconds: Double = 40, _ test: () async -> Bool) async {
        let end = Date().addingTimeInterval(seconds)
        while Date() < end {
            if await test() { return }
            try? await Task.sleep(for: .milliseconds(300))
        }
        XCTFail("Waited too long for: \(what)")
    }
    private func page(_ path: String, has selector: String) async {
        app.open(URL(string: "https://musicinslc.com/\(path)")!)
        await until("\(selector) on \(path)") {
            (try? await js("return location.href.includes('\(path)') && !!document.querySelector('\(selector)')")) as? Bool == true
        }
    }
    private func shot(_ name: String) async {
        try? await Task.sleep(for: .seconds(2))
        // The pages are the live ones; put this branch's styles on them so a style change shows before it's published
        if let css = env["STYLES"].flatMap({ try? String(contentsOfFile: $0, encoding: .utf8) }) {
            _ = try? await app.webView.callAsyncJavaScript("""
                if (!document.getElementById('branch')) {
                  const s = Object.assign(document.createElement('style'), { id: 'branch', textContent: css });
                  (document.querySelector('link[href*="styles.css"]') || document.head.lastChild).after(s);
                }
                """, arguments: ["css": css], contentWorld: .page)
            try? await Task.sleep(for: .seconds(1))
        }
        guard let folder = env["SHOTS"], let window = app.view.window else { return }
        let image = UIGraphicsImageRenderer(bounds: window.bounds).image { _ in
            window.drawHierarchy(in: window.bounds, afterScreenUpdates: true)
        }
        try? image.pngData()?.write(to: URL(fileURLWithPath: folder).appendingPathComponent("\(name).png"))
    }
    private func close() async {
        app.dismiss(animated: false)
        await until("the sheet to close", 10) { app.presentedViewController == nil }
    }

    func test1PagesAndPhoneJobs() async throws {
        await page("?src=app", has: "article.show")
        await shot("1-calendar")
        let facts = try await js("""
            const ready = await Promise.race([navigator.serviceWorker?.ready, new Promise(r => setTimeout(r, 30000))]);
            const tag = await fetch('https://utt.impactcdn.com/P-A8352463-07f0-4a54-8382-755aa07d062c1.js', { mode: 'no-cors' }).then(() => true, () => false);
            return { ua: navigator.userAgent, worker: !!ready, share: !!navigator.share, tag,
              files: !!navigator.canShare?.({ files: [new File(['x'], 'x.png', { type: 'image/png' })] }),
              top: getComputedStyle(document.documentElement).getPropertyValue('--gutter-l') };
            """) as? [String: Any] ?? [:]
        print("FACTS \(facts)")
        XCTAssertTrue((facts["ua"] as? String ?? "").contains("MusicInSLC-iOS/"))
        XCTAssertEqual(facts["worker"] as? Bool, true, "offline support isn't running")
        XCTAssertEqual(facts["share"] as? Bool, true, "the share menu isn't available")
        XCTAssertEqual(facts["files"] as? Bool, true, "sharing an image isn't available")
        XCTAssertEqual(facts["tag"] as? Bool, false, "Impact's tag loaded")

        // A ticket link opens over the app, and the calendar stays put
        _ = try await js("document.querySelector('a[data-out]').click()")
        await until("the ticket page", 15) { app.presentedViewController is SFSafariViewController }
        XCTAssertTrue(app.webView.url.map(Site.owns) ?? false)
        await close()

        // A share card saves through the phone's own sheet
        _ = try await js("""
            const a = Object.assign(document.createElement('a'), { download: 'card.png',
              href: URL.createObjectURL(new Blob(['x'], { type: 'image/png' })) });
            document.body.append(a); a.click();
            """)
        await until("the save sheet", 15) { app.presentedViewController is UIActivityViewController }
        await close()

        // A published calendar file opens the phone's new event screen
        let id = try await js("return (await (await fetch('/show/index.json')).json())[0]") as? String ?? ""
        app.open(URL(string: "https://musicinslc.com/show/\(id).ics")!)
        await until("the new event screen", 20) { app.presentedViewController is EKEventEditViewController }
        let event = (app.presentedViewController as? EKEventEditViewController)?.event
        XCTAssertFalse((event?.title ?? "").isEmpty)
        XCTAssertNotNil(event?.startDate)
        await close()

        // Pop-ups clear the notch
        for (name, tap) in [("5a-details", "article.show [data-show]"), ("5b-filters", "#filters-btn")] {
            await page("?src=app&t=\(name)", has: "article.show")   // a new address, so this waits for the new page
            _ = try await js("document.querySelector('\(tap)').click()")
            await shot(name)
            let top = try await js("return document.querySelector('dialog[open] .sd-close, dialog[open] button')?.getBoundingClientRect().top") as? Double
            XCTAssertGreaterThanOrEqual(top ?? -1, app.view.safeAreaInsets.top - 1, "\(name): the close button is under the notch")
        }

        await page("week.html?src=app", has: "main")
        await shot("2-week")
        let gap = try await js("scrollTo(0, 0); return document.querySelector('main').getBoundingClientRect().top - document.querySelector('.site-header').getBoundingClientRect().bottom") as? Double
        XCTAssertGreaterThanOrEqual(gap ?? -99, -1, "the header covers the top of the page")
        await page("venues.html", has: "main")
        await shot("3-venues")
        await page("me.html?src=app", has: "main")
        await shot("4-plans")
        await page("show/\(id).html", has: "article.showpage")
        await shot("6-show")
    }

    /// The workflow cuts the site off first, then runs this against what test1 left on the phone.
    func test2Offline() async throws {
        try XCTSkipUnless(env["OFFLINE"] == "1", "only runs with the site cut off")
        await until("saved shows", 60) { (try? await js("return !!document.querySelector('article.show')")) as? Bool == true }
        await shot("7-offline")
    }

    func testCalendarFile() throws {
        let file = try XCTUnwrap(CalendarFile("BEGIN:VEVENT\r\nDTSTART:20270108T030000Z\r\nSUMMARY:Fred\\, Ann\\; and a name that\r\n  runs on\r\nLOCATION:Kilby Court\r\nDESCRIPTION:One\\nTwo\r\nURL:https://musicinslc.com/show/1.html\r\nEND:VEVENT"))
        XCTAssertEqual(file.title, "Fred, Ann; and a name that runs on")
        XCTAssertEqual(file.notes, "One\nTwo")
        XCTAssertEqual(file.start, ISO8601DateFormatter().date(from: "2027-01-08T03:00:00Z"))
        XCTAssertEqual(file.end.timeIntervalSince(file.start), 3 * 3600)
        XCTAssertEqual(file.url?.host, "musicinslc.com")
        XCTAssertNil(CalendarFile("nothing here"))
    }

    func testOwnAddresses() {
        XCTAssertTrue(Site.owns(URL(string: "https://musicinslc.com/week.html")!))
        for other in ["http://musicinslc.com/", "https://musicinslc.com.example.com/", "https://kilbycourt.com/"] {
            XCTAssertFalse(Site.owns(URL(string: other)!), other)
        }
    }
}
