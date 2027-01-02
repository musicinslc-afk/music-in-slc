#!/usr/bin/env bash
# Run by the Android app workflow on an emulator: opens the app, its shortcuts, a shared link and a missing
# page, then goes offline, and saves a picture of each. Fails if the app crashes or the site doesn't show.
set -u
mkdir -p screens
pkg=com.musicinslc.app
fail=0
# The test build has its own key, so tell Chrome to skip the ownership check that the Play build passes
flags='_ --disable-fre --no-default-browser-check --no-first-run --disable-digital-asset-link-verification-for-url="https://musicinslc.com"'
echo "$flags" > flags && adb push flags /data/local/tmp/chrome-command-line >/dev/null
adb shell am set-debug-app --persistent com.android.chrome
adb shell dumpsys package com.android.chrome | grep -m1 versionName
adb shell settings put global hide_error_dialogs 1    # the emulator's own home screen can stall and cover the app
adb shell am broadcast -a android.intent.action.CLOSE_SYSTEM_DIALOGS >/dev/null
adb shell am force-stop com.google.android.apps.nexuslauncher
adb install -r app-debug.apk
adb logcat -c

shot() {
  sleep "$2"
  adb exec-out screencap -p > "screens/$1.png"
  top=$(adb shell dumpsys activity activities | grep -m1 -E "topResumedActivity|mResumedActivity")
  echo "$1: $top"
}
open() { adb shell am start -W -a android.intent.action.VIEW -d "'$1'" -n $pkg/.LauncherActivity >/dev/null; }

adb shell monkey -p $pkg -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1
shot 0-splash 1
shot 1-calendar 40
echo "$top" | grep -qiE "chrome|musicinslc" || { echo "FAIL: the app isn't on screen"; fail=1; }
adb shell input swipe 540 1500 540 420 600; shot 1b-tonight 4
open "https://musicinslc.com/week.html?src=app"; shot 2-week 15
adb shell input swipe 540 1500 540 700 600; shot 2b-week 4
open "https://musicinslc.com/venues.html"; shot 3-venues 15
open "https://musicinslc.com/me.html?src=app"; shot 4-plans 12
open "https://musicinslc.com/show/not-a-real-show.html"; shot 5-missing 12
adb shell svc wifi disable; adb shell svc data disable; sleep 5
adb shell am force-stop com.android.chrome; adb shell am force-stop $pkg
adb shell monkey -p $pkg -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1
shot 6-offline 25

adb logcat -d > screens/log.txt
if grep -E "FATAL EXCEPTION" -A3 screens/log.txt | grep -q "$pkg"; then echo "FAIL: the app crashed"; fail=1; fi
grep -A12 "FATAL EXCEPTION" screens/log.txt | head -40
exit $fail
