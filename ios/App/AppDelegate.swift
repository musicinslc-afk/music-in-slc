import UIKit

@main
final class AppDelegate: UIResponder, UIApplicationDelegate {
    func application(_ application: UIApplication,
                     didFinishLaunchingWithOptions options: [UIApplication.LaunchOptionsKey: Any]?) -> Bool { true }
}

final class SceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?
    private var web: WebViewController? { window?.rootViewController as? WebViewController }

    func scene(_ scene: UIScene, willConnectTo session: UISceneSession, options: UIScene.ConnectionOptions) {
        guard let scene = scene as? UIWindowScene else { return }
        let asked = options.userActivities.compactMap(\.webpageURL).first
            ?? options.shortcutItem.flatMap { URL(string: $0.type) }
        let window = UIWindow(windowScene: scene)
        window.rootViewController = WebViewController(start: asked.flatMap { Site.owns($0) ? $0 : nil } ?? Site.home)
        window.makeKeyAndVisible()
        self.window = window
    }

    // A shared show link, an invite or a friend's page
    func scene(_ scene: UIScene, continue activity: NSUserActivity) {
        if let url = activity.webpageURL { web?.open(url) }
    }

    // Press and hold the app icon
    func windowScene(_ scene: UIWindowScene, performActionFor item: UIApplicationShortcutItem,
                     completionHandler: @escaping (Bool) -> Void) {
        if let url = URL(string: item.type) { web?.open(url) }
        completionHandler(true)
    }
}
