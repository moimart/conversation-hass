import UIKit
import Capacitor

/// UIScene lifecycle. Apps built with the iOS 27 SDK that still run the old
/// app-delegate-only lifecycle are stopped at launch by UIKit
/// (`UIApplicationEvaluateRuntimeIssueForNoSceneLifecycleAdoption`), so the
/// window now comes from this scene (Main.storyboard → MainViewController, see
/// Info.plist UIApplicationSceneManifest). URLs and user activities arrive here
/// instead of the app delegate: widget taps (palapp://) go to PalLaunch, the
/// rest to Capacitor as before.
class SceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?

    func scene(_ scene: UIScene, willConnectTo session: UISceneSession,
               options connectionOptions: UIScene.ConnectionOptions) {
        guard scene is UIWindowScene else { return }
        for ctx in connectionOptions.urlContexts { open(ctx.url) }
        for activity in connectionOptions.userActivities { carryOn(activity) }
    }

    func scene(_ scene: UIScene, openURLContexts URLContexts: Set<UIOpenURLContext>) {
        for ctx in URLContexts { open(ctx.url) }
    }

    func scene(_ scene: UIScene, continue userActivity: NSUserActivity) {
        carryOn(userActivity)
    }

    private func open(_ url: URL) {
        if PalLaunch.handle(url) { return }   // a home-screen widget tap
        _ = ApplicationDelegateProxy.shared.application(UIApplication.shared, open: url, options: [:])
    }

    private func carryOn(_ activity: NSUserActivity) {
        _ = ApplicationDelegateProxy.shared.application(UIApplication.shared, continue: activity,
                                                        restorationHandler: { _ in })
    }
}
