# Android app

A Trusted Web Activity: the Play Store app opens musicinslc.com full screen, so site changes reach the app without a new release.

- **Build:** the **Android app** workflow runs on every change here, or by hand. Download `music-in-slc-play-bundle` from the run and upload it to Play Console. Each run gets a higher version code.
- **Test:** the same workflow opens the app on an emulated phone, including offline, and saves pictures as `phone-screens`.
- **Signing:** set the repository secrets `ANDROID_KEYSTORE_BASE64` and `ANDROID_KEYSTORE_PASSWORD` (the key is named `upload` and shares the password). Without them the bundle is unsigned and Play refuses it. Never commit the key.
- **Ownership check:** `web/.well-known/assetlinks.json` must list the upload key and, after the first upload, Play's own app signing key (Play Console, App integrity). Without Play's key the installed app shows a browser address bar.
