# Cortex for the Mac App Store

A native window (`Cortex.swift`, one `WKWebView`) around the same local app. The frozen Python server runs as a child process on a free loopback port. No Xcode project: `build.sh` does PyInstaller, `swiftc`, icon, `Info.plist` and `codesign`.

```bash
./build.sh            # ad-hoc signed, sandbox ON, for testing on this Mac (build/Cortex.app)
./build.sh --check    # also launches it hidden and proves: sandbox entitlement, index inside the app container, recall works
```

## What the sandbox changes

- **Folder access.** The page's Open folder button is caught by the window and shown as a native `NSOpenPanel`. The grant is kept as a read-only security-scoped bookmark, so the same folder reopens on the next launch. A folder dropped on the app icon works too. A folder nobody granted indexes as empty (checked).
- **Index location.** The server's `~/.cortex` is the app container (`~/Library/Containers/com.thestaleysocial.cortex/Data/.cortex`).
- **Restart on folder change.** The server child inherits the sandbox and its folder grants at the moment it starts, so choosing another folder restarts it.
- **Entitlements.** App: sandbox, user-selected read-only, app-scope bookmarks, network client and server (loopback only). Server: sandbox + inherit.

## Proven here (macOS 27, Apple silicon, ad-hoc signed)

Sandboxed app launches, serves the demo notes, answers a recall, keeps its index in the container, refuses a folder it was not granted, opens a granted folder (20,000 notes), reopens it after relaunch from the bookmark, and quits without leaving a process behind.

## Not proven, and what is left before App Review

1. **Python build.** `PYTHON=python3` here is Homebrew's, so the app requires macOS 26. For the store use the python.org universal2 build (`PYTHON=/Library/Frameworks/Python.framework/Versions/3.13/bin/python3` with PyInstaller installed in it). `build.sh` sets `LSMinimumSystemVersion` from the Python inside, so check the number it prints. Intel Macs need that universal2 build and a universal `swiftc` (`-target x86_64` too, then `lipo`).
2. **Certificates (Jameson).** This Mac has only a Developer ID Application identity, which is for downloads outside the store. The store needs "Apple Distribution" and "Mac Installer Distribution" certificates, an App ID `com.thestaleysocial.cortex`, and a Mac App Store provisioning profile. The keychain identity shows team `P6VZRB72AU`, but our notes say the Apple team is `438WGP7G46`. Confirm which team owns the store account before creating anything.
3. **Sign and package.** `SIGN="Apple Distribution: ... (TEAM)" INSTALLER="3rd Party Mac Developer Installer: ... (TEAM)" PROFILE=... ./build.sh` signs inside out and writes `build/Cortex.pkg`. Upload with Transporter or `xcrun altool`. Not yet run with a real identity, so expect one round of signing fixes.
4. **App Store Connect record (Jameson).** Name, subtitle, description, category Productivity, privacy answers ("Data Not Collected"), 1280x800 screenshots, support URL, price. The app makes no network calls beyond loopback and collects nothing.
5. **Review risks.** A review note should say the app is a local viewer for the user's own folders and starts a bundled helper on a loopback port. Reviewers sometimes question a bundled interpreter; shipping the frozen helper (not source) is the safest form.

Nothing is submitted, and no App Store Connect record exists.
