import EventKitUI
import SafariServices
import UIKit
import WebKit

/// Shows musicinslc.com full screen and hands the phone's own jobs to the phone: other sites, calendar
/// events, saved images, texts and email. Features belong in web/, so that both apps get them.
final class WebViewController: UIViewController {
    private(set) var webView: WKWebView!
    private var wanted: URL
    private var saved: [ObjectIdentifier: URL] = [:]
    private let store = EKEventStore()
    private let offline = UIStackView()

    init(start: URL) { wanted = start; super.init(nibName: nil, bundle: nil) }
    required init?(coder: NSCoder) { fatalError("not used") }

    override var preferredStatusBarStyle: UIStatusBarStyle { .lightContent }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = UIColor(named: "Bar")

        let config = WKWebViewConfiguration()
        config.limitsNavigationsToAppBoundDomains = true   // needed for offline; see WKAppBoundDomains
        config.allowsInlineMediaPlayback = true
        let version = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "0"
        config.applicationNameForUserAgent = "MusicInSLC-iOS/\(version)"

        webView = WKWebView(frame: view.bounds, configuration: config)
        webView.autoresizingMask = [.flexibleWidth, .flexibleHeight]
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsBackForwardNavigationGestures = true
        webView.isOpaque = false
        webView.backgroundColor = view.backgroundColor
        webView.scrollView.contentInsetAdjustmentBehavior = .never   // the site leaves room for the notch itself
        let pull = UIRefreshControl()
        pull.tintColor = .white
        pull.addTarget(self, action: #selector(reload), for: .valueChanged)
        webView.scrollView.refreshControl = pull
        view.addSubview(webView)
        buildOfflineScreen()

        WKContentRuleListStore.default().compileContentRuleList(forIdentifier: "blocked", encodedContentRuleList: Site.blocked) { [weak self] rules, error in
            guard let self else { return }
            if let rules { self.webView.configuration.userContentController.add(rules) }
            else { assertionFailure("Blocking rules didn't compile: \(String(describing: error))") }
            self.webView.load(URLRequest(url: self.wanted))
        }
    }

    /// Opens an address the way the app should: our pages here, everything else where it belongs.
    func open(_ url: URL) {
        if Site.owns(url) {
            if presentedViewController != nil { dismiss(animated: false) }
            if url.pathExtension == "ics" { addToCalendar(url) } else { wanted = url; webView.load(URLRequest(url: url)) }
        } else if url.scheme == "https" || url.scheme == "http" {
            // The ticket seller's, Instagram's or Spotify's own app when it's installed, else a browser sheet
            UIApplication.shared.open(url, options: [.universalLinksOnly: true]) { [weak self] opened in
                if !opened { self?.show(SFSafariViewController(url: url)) }
            }
        } else if ["sms", "mailto", "tel", "maps"].contains(url.scheme ?? "") {
            UIApplication.shared.open(url)
        }
    }

    private func show(_ controller: UIViewController) { (presentedViewController ?? self).present(controller, animated: true) }

    private func say(_ text: String) {
        let box = UIAlertController(title: nil, message: text, preferredStyle: .alert)
        box.addAction(UIAlertAction(title: "OK", style: .default))
        show(box)
    }

    // MARK: Calendar

    private func addToCalendar(_ url: URL) {
        Task { @MainActor in
            guard let (data, response) = try? await URLSession.shared.data(from: url),
                  (response as? HTTPURLResponse)?.statusCode == 200 else {
                say("The calendar event didn't load. Check your connection and try again.")
                return
            }
            addToCalendar(data)
        }
    }

    private func addToCalendar(_ data: Data) {
        guard let file = CalendarFile(String(decoding: data, as: UTF8.self)) else {
            say("That calendar event couldn't be read.")
            return
        }
        let editor = EKEventEditViewController()
        editor.eventStore = store
        editor.event = file.event(in: store)
        editor.editViewDelegate = self
        show(editor)
    }

    // MARK: No connection and nothing saved yet

    private func buildOfflineScreen() {
        let text = UILabel()
        text.text = "Music in SLC needs a connection the first time it opens."
        text.font = .preferredFont(forTextStyle: .body)
        text.adjustsFontForContentSizeCategory = true
        text.textColor = .white
        text.numberOfLines = 0
        text.textAlignment = .center
        var look = UIButton.Configuration.filled()
        look.title = "Try again"
        let again = UIButton(configuration: look, primaryAction: UIAction { [weak self] _ in self?.reload() })
        offline.axis = .vertical
        offline.spacing = 20
        offline.alignment = .center
        [text, again].forEach(offline.addArrangedSubview)
        offline.isHidden = true
        offline.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(offline)
        NSLayoutConstraint.activate([
            offline.centerYAnchor.constraint(equalTo: view.centerYAnchor),
            offline.leadingAnchor.constraint(equalTo: view.layoutMarginsGuide.leadingAnchor, constant: 16),
            offline.trailingAnchor.constraint(equalTo: view.layoutMarginsGuide.trailingAnchor, constant: -16),
        ])
    }

    @objc private func reload() {
        if offline.isHidden, webView.url != nil { webView.reload() } else { webView.load(URLRequest(url: wanted)) }
    }

    private func finished(failed: Bool) {
        webView.scrollView.refreshControl?.endRefreshing()
        offline.isHidden = !failed
        webView.isHidden = failed
    }
}

// MARK: - Pages

extension WebViewController: WKNavigationDelegate {
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { return decisionHandler(.cancel) }
        if let frame = action.targetFrame, !frame.isMainFrame { return decisionHandler(.allow) }   // maps inside a page
        if Site.owns(url), url.pathExtension == "ics" { decisionHandler(.cancel); return open(url) }
        if action.shouldPerformDownload { return decisionHandler(.download) }   // a share card or a calendar file
        if action.targetFrame == nil { return decisionHandler(.allow) }         // new windows: see createWebViewWith
        if Site.owns(url) || url.scheme == "about" { return decisionHandler(.allow) }
        decisionHandler(.cancel)
        open(url)
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) { finished(failed: false) }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        webView.scrollView.refreshControl?.endRefreshing()
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let e = error as NSError
        // Not failures: a newer page replaced this one, or the address was handed to another app
        if e.code == NSURLErrorCancelled || (e.domain == "WebKitErrorDomain" && e.code == 102) {
            webView.scrollView.refreshControl?.endRefreshing()
            return
        }
        if let url = e.userInfo[NSURLErrorFailingURLErrorKey] as? URL, Site.owns(url) { wanted = url }
        finished(failed: true)
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { reload() }
}

// MARK: - Links that ask for a new window, and the page's own questions

extension WebViewController: WKUIDelegate {
    func webView(_ webView: WKWebView, createWebViewWith config: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url { open(url) }
        return nil
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        ask(message, cancel: false) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        ask(message) { completionHandler($0 != nil) }
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
        ask(prompt, text: defaultText ?? "", completionHandler)
    }

    private func ask(_ message: String, text: String? = nil, cancel: Bool = true, _ done: @escaping (String?) -> Void) {
        let box = UIAlertController(title: nil, message: message, preferredStyle: .alert)
        if let text { box.addTextField { $0.text = text } }
        if cancel { box.addAction(UIAlertAction(title: "Cancel", style: .cancel) { _ in done(nil) }) }
        box.addAction(UIAlertAction(title: "OK", style: .default) { _ in done(box.textFields?.first?.text ?? "") })
        show(box)
    }
}

// MARK: - Saved images and calendar files

extension WebViewController: WKDownloadDelegate {
    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename name: String,
                  completionHandler: @escaping (URL?) -> Void) {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        let file = folder.appendingPathComponent(name)
        saved[ObjectIdentifier(download)] = file
        completionHandler(file)
    }

    func downloadDidFinish(_ download: WKDownload) {
        guard let file = saved.removeValue(forKey: ObjectIdentifier(download)) else { return }
        if file.pathExtension == "ics" {
            if let data = try? Data(contentsOf: file) { addToCalendar(data) }
        } else {
            show(UIActivityViewController(activityItems: [file], applicationActivities: nil))   // includes Save Image
        }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        saved.removeValue(forKey: ObjectIdentifier(download))
        say("That didn't save. Try again.")
    }
}

extension WebViewController: EKEventEditViewDelegate {
    func eventEditViewController(_ controller: EKEventEditViewController, didCompleteWith action: EKEventEditViewAction) {
        controller.dismiss(animated: true)
    }
}
