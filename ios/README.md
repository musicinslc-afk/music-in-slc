# iPhone app

A small native app that shows musicinslc.com full screen, like the Android app. Site changes reach both apps without a release.

## Where a change goes

| Change | Where | Reaches people |
| --- | --- | --- |
| Anything on a page: features, design, wording, listings | `web/` | Both apps, when the site publishes |
| App ID, name, version, first page, colors | `app-shared.json`, then whatever `scripts/check_apps.py` lists | New build of both apps |
| Press-and-hold shortcuts | `web/manifest.webmanifest`, `android/.../shortcuts.xml` and `strings.xml`, `ios/project.yml` | New build of both apps |
| Something only a phone can do | `ios/App/` and `android/` | New build of each app |

The **Apps match** workflow fails when the two apps and the site disagree. Raise `version` in `app-shared.json` once and both apps take it.

Don't write "if iPhone" or "if Android" in `web/` unless the phone itself behaves differently. The iPhone app's browser name contains `MusicInSLC-iOS`.

## What the phone handles

- Other sites open in their own app or a browser sheet, so the calendar stays put.
- Calendar files open the iPhone's new event screen.
- Saved share cards open the share menu, which includes Save Image.
- Impact's tag is blocked, because Apple would count it as tracking (`ios/App/Site.swift`).
- Offline uses the site's own service worker. That only runs because `WKAppBoundDomains` lists musicinslc.com.

## Build and test

The **iPhone app** workflow runs on every change here, or by hand. It builds for a real iPhone without signing, then tests on a simulated one against the live site, including offline, and saves pictures as `iphone-screens`. No Mac is needed. On a Mac with Xcode 26: `brew install xcodegen`, then `APP_VERSION=1.0.0 APP_BUILD=1 xcodegen generate` in this folder.

## Before the App Store

1. Apple Developer Program membership. Signing and TestFlight need its Team ID.
2. `web/.well-known/apple-app-site-association` with the Team ID, so musicinslc.com links open in the app.
3. Sign-in codes: add `{{ .Token }}` to the Supabase "Magic Link" and "Confirm signup" emails, then set `emailCode: true` in `web/config.js`.
