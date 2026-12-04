// Cortex for the Mac App Store: one native window around the same local app.
// The Python server (brain_app.py, frozen) runs as a child process on a free loopback port and the window shows its page.
// ponytail: the server is restarted whenever the folder changes, because a sandboxed child only sees the folders its
// parent had open at the moment it was started. A crash of this shell can leave the server running until logout.
import AppKit
import WebKit

final class App: NSObject, NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate {
    var window: NSWindow!, web: WKWebView!, server: Process?, folder: URL?

    // The page's own "Open folder" button asks the server for a dialog. In the sandbox the dialog has to be ours,
    // so the click is caught here first. Quit is the window's job, so the page's button is hidden.
    let hook = """
    document.addEventListener('click',e=>{if(e.target.closest&&e.target.closest('#fold')){e.preventDefault();e.stopImmediatePropagation();webkit.messageHandlers.cortex.postMessage('pick')}},true);
    document.addEventListener('DOMContentLoaded',()=>{const s=document.createElement('style');s.textContent='#quit{display:none!important}';document.head.appendChild(s)});
    """
    func note(_ text: String) -> String {
        "<body style='margin:0;height:100vh;display:flex;align-items:center;justify-content:center;background:#03060c;color:#5fd3ee;font:13px ui-monospace,Menlo,monospace;letter-spacing:.2em'>\(text)</body>"
    }

    func applicationDidFinishLaunching(_ n: Notification) {
        let cfg = WKWebViewConfiguration()
        cfg.userContentController.add(self, name: "cortex")
        cfg.userContentController.addUserScript(WKUserScript(source: hook, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        web = WKWebView(frame: .zero, configuration: cfg)
        web.navigationDelegate = self
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 820),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "Cortex"; window.contentView = web; window.center()
        window.setFrameAutosaveName("main"); window.makeKeyAndOrderFront(nil)
        menu()
        if folder == nil { folder = restore() }
        start()
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ a: NSApplication) -> Bool { true }
    func applicationWillTerminate(_ n: Notification) { server?.terminate() }
    func application(_ a: NSApplication, open urls: [URL]) {   // a folder dropped on the icon
        if let u = urls.first(where: { $0.hasDirectoryPath }) { open(u) }
    }

    func start() {
        server?.terminate()
        let dir = URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent(".cortex")   // inside the sandbox container
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        if let f = folder, let d = try? JSONSerialization.data(withJSONObject: ["notes": f.path]) {
            try? d.write(to: dir.appendingPathComponent("config.json"))   // the server reopens the folder named here
        }
        let port = freePort(), p = Process()
        p.executableURL = Bundle.main.bundleURL.appendingPathComponent("Contents/MacOS/CortexServer")
        p.arguments = ["--app", "--port", "\(port)"]
        var env = ProcessInfo.processInfo.environment
        env["HOME"] = NSHomeDirectory(); env["BROWSER"] = "/usr/bin/true"   // this window is the browser
        p.environment = env
        server = p
        web.loadHTMLString(note(folder == nil ? "STARTING" : "INDEXING " + folder!.lastPathComponent.uppercased()), baseURL: nil)
        do { try p.run() } catch { web.loadHTMLString(note("CORTEX COULD NOT START"), baseURL: nil); return }
        poll(port, p)
    }
    func poll(_ port: Int, _ p: Process) {
        guard p === server else { return }   // a newer start() replaced this one
        let url = URL(string: "http://127.0.0.1:\(port)/")!
        URLSession.shared.dataTask(with: url.appendingPathComponent("api/config")) { _, r, _ in
            DispatchQueue.main.async {
                if (r as? HTTPURLResponse)?.statusCode == 200 { self.web.load(URLRequest(url: url)) }
                else if !p.isRunning { if p === self.server { self.web.loadHTMLString(self.note("CORTEX COULD NOT START"), baseURL: nil) } }
                else { DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { self.poll(port, p) } }
            }
        }.resume()
    }
    func freePort() -> Int {
        let s = socket(AF_INET, SOCK_STREAM, 0); defer { close(s) }
        var a = sockaddr_in(); a.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        a.sin_family = sa_family_t(AF_INET); a.sin_addr.s_addr = inet_addr("127.0.0.1")
        var len = socklen_t(MemoryLayout<sockaddr_in>.size)
        withUnsafeMutablePointer(to: &a) { $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { _ = Darwin.bind(s, $0, len); _ = getsockname(s, $0, &len) } }
        return Int(UInt16(bigEndian: a.sin_port))
    }

    // Folder access: the user picks, we keep a read-only bookmark so the same folder reopens next launch.
    @objc func pick() {
        let p = NSOpenPanel()
        p.canChooseDirectories = true; p.canChooseFiles = false; p.prompt = "Open"
        p.message = "Open a folder in Cortex. It is only read, never changed."
        p.beginSheetModal(for: window) { r in if r == .OK, let u = p.url { self.open(u) } }
    }
    func open(_ u: URL) {
        folder?.stopAccessingSecurityScopedResource()
        _ = u.startAccessingSecurityScopedResource()
        if let b = try? u.bookmarkData(options: [.withSecurityScope, .securityScopeAllowOnlyReadAccess]) {
            UserDefaults.standard.set(b, forKey: "folder")
        }
        folder = u
        if web != nil { start() }
    }
    func restore() -> URL? {
        guard let b = UserDefaults.standard.data(forKey: "folder") else { return nil }
        var stale = false
        guard let u = try? URL(resolvingBookmarkData: b, options: [.withSecurityScope], bookmarkDataIsStale: &stale),
              u.startAccessingSecurityScopedResource() else { return nil }
        return u
    }
    func userContentController(_ c: WKUserContentController, didReceive m: WKScriptMessage) {
        if m.body as? String == "pick" { pick() }
    }
    // Only our own page lives in the window. A link in a note opens in the real browser.
    func webView(_ w: WKWebView, decidePolicyFor a: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let u = a.request.url, let h = u.host, h != "127.0.0.1" else { return decisionHandler(.allow) }
        NSWorkspace.shared.open(u); decisionHandler(.cancel)
    }

    func menu() {
        let bar = NSMenu()
        func add(_ title: String, _ items: [(String, Selector?, String)]) {
            let m = NSMenu(title: title), top = NSMenuItem()
            for (t, s, k) in items { if t == "-" { m.addItem(.separator()) } else { m.addItem(withTitle: t, action: s, keyEquivalent: k) } }
            top.submenu = m; bar.addItem(top)
        }
        add("Cortex", [("About Cortex", #selector(NSApplication.orderFrontStandardAboutPanel(_:)), ""), ("-", nil, ""),
                       ("Hide Cortex", #selector(NSApplication.hide(_:)), "h"), ("Quit Cortex", #selector(NSApplication.terminate(_:)), "q")])
        add("File", [("Open Folder...", #selector(pick), "o"), ("Close Window", #selector(NSWindow.performClose(_:)), "w")])
        add("Edit", [("Cut", #selector(NSText.cut(_:)), "x"), ("Copy", #selector(NSText.copy(_:)), "c"),
                     ("Paste", #selector(NSText.paste(_:)), "v"), ("Select All", #selector(NSText.selectAll(_:)), "a")])
        add("View", [("Reload", #selector(WKWebView.reload(_:)), "r")])
        add("Window", [("Minimize", #selector(NSWindow.performMiniaturize(_:)), "m")])
        NSApp.mainMenu = bar
    }
}

let app = NSApplication.shared
let delegate = App()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
