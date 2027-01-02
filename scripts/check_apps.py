"""Fails when the Android app, the iPhone app and the website disagree on what they share.

app-shared.json holds the app ID, name, version, address and colors. web/manifest.webmanifest holds the
icon shortcuts. Run from anywhere: python3 scripts/check_apps.py
"""
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
A = "{http://schemas.android.com/apk/res/android}"
problems = []


def same(what, want, **found):
    for where, got in found.items():
        if got != want:
            problems.append(f"{what}: {where} has {got!r}, expected {want!r}")


def text(path):
    return (ROOT / path).read_text(encoding="utf-8")


def first(pattern, body):
    m = re.search(pattern, body)
    return m.group(1) if m else None


shared = json.loads(text("app-shared.json"))
site = json.loads(text("web/manifest.webmanifest"))

res = ROOT / "android/app/src/main/res"
strings = {s.get("name"): s.text for s in ET.parse(res / "values/strings.xml").getroot()}
colors = {c.get("name"): c.text for c in ET.parse(res / "values/colors.xml").getroot()}
gradle = text("android/app/build.gradle")
manifest = ET.parse(ROOT / "android/app/src/main/AndroidManifest.xml").getroot()

ios = yaml.safe_load(text("ios/project.yml"))["targets"]["MusicInSLC"]
info = ios["info"]["properties"]
swift = text("ios/App/Site.swift")


def ios_color(name):
    c = json.loads(text(f"ios/App/Assets.xcassets/{name}.colorset/Contents.json"))["colors"][0]["color"]["components"]
    return "#" + "".join(c[k][2:] for k in ("red", "green", "blue"))


same("App ID", shared["id"], android=first(r'applicationId "([^"]+)"', gradle),
     iphone=ios["settings"]["base"]["PRODUCT_BUNDLE_IDENTIFIER"])
same("Name", shared["name"], website=site["name"], android=strings["app_name"], iphone=info["CFBundleDisplayName"])
same("First page", shared["start"], website=f"https://{shared['host']}{site['start_url']}",
     android=strings["launch_url"], iphone=first(r'home = URL\(string: "([^"]+)"\)', swift))
same("Address", shared["host"], android=next((d.get(A + "host") for d in manifest.iter("data") if d.get(A + "host")), None),
     iphone=first(r'host = "([^"]+)"', swift), iphone_offline=info["WKAppBoundDomains"][0])
same("Background color", shared["background"], website=site["background_color"], android=colors["bar"], iphone=ios_color("Bar"))
same("Opening color", shared["splash"], website=site["theme_color"], android=colors["splash"], iphone=ios_color("Splash"))

want = [(s["name"], f"https://{shared['host']}{s['url']}") for s in site["shortcuts"]]
android = [(strings[s.get(A + "shortcutShortLabel").split("/")[1]], s.find("intent").get(A + "data"))
           for s in ET.parse(res / "xml/shortcuts.xml").getroot()]
iphone = [(s["UIApplicationShortcutItemTitle"], s["UIApplicationShortcutItemType"]) for s in info["UIApplicationShortcutItems"]]
same("Shortcuts", want, android=android, iphone=iphone)

# The version number is read from app-shared.json when each app is built
if "app-shared.json" not in gradle:
    problems.append("Version: android/app/build.gradle no longer reads app-shared.json")
if "app-shared.json" not in text(".github/workflows/iphone.yml"):
    problems.append("Version: the iPhone app workflow no longer reads app-shared.json")

for p in problems:
    print(f"::error title=The apps don't match::{p}")
if problems:
    sys.exit(1)
print(f"Both apps and the website match (version {shared['version']}, {len(want)} shortcuts).")
