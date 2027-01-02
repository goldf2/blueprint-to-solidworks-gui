import AppKit
import SwiftUI

final class SWStudioAppDelegate: NSObject, NSApplicationDelegate {
    var onTerminate: (() -> Void)?

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        configureApplicationIcon()
        NSApp.activate(ignoringOtherApps: true)
    }

    private func configureApplicationIcon() {
        var candidates: [URL] = []
        if let icnsURL = Bundle.main.url(forResource: "AppIcon", withExtension: "icns") {
            candidates.append(icnsURL)
        }
        if let pngURL = Bundle.main.url(forResource: "AppIcon", withExtension: "png") {
            candidates.append(pngURL)
        }
        if let repoRoot = ProcessInfo.processInfo.environment["BP2SW_REPO_ROOT"], !repoRoot.isEmpty {
            let rootURL = URL(fileURLWithPath: repoRoot, isDirectory: true)
            candidates.append(rootURL.appendingPathComponent("mac_client/Resources/AppIcon.png"))
            candidates.append(rootURL.appendingPathComponent("mac_client/Resources/AppIcon.icns"))
        }
        let cwdURL = URL(fileURLWithPath: FileManager.default.currentDirectoryPath, isDirectory: true)
        candidates.append(cwdURL.appendingPathComponent("mac_client/Resources/AppIcon.png"))
        candidates.append(cwdURL.appendingPathComponent("mac_client/Resources/AppIcon.icns"))

        let fm = FileManager.default
        for url in candidates where fm.fileExists(atPath: url.path) {
            if let image = NSImage(contentsOf: url), image.isValid {
                NSApp.applicationIconImage = image
                return
            }
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        true
    }

    func applicationWillTerminate(_ notification: Notification) {
        onTerminate?()
    }
}

@main
struct SWStudioApp: App {
    @NSApplicationDelegateAdaptor(SWStudioAppDelegate.self) private var appDelegate
    @StateObject private var appState = AppState()

    var body: some Scene {
        WindowGroup("SolidWorks 建模工作台") {
            MainContentView()
                .environmentObject(appState)
                .frame(minWidth: 1120, minHeight: 720)
                .onAppear {
                    appDelegate.onTerminate = { [weak appState] in
                        appState?.shutdown()
                    }
                    NSApp.setActivationPolicy(.regular)
                    NSApp.activate(ignoringOtherApps: true)
                    appState.startIfNeeded()
                }
        }
        .windowStyle(.titleBar)
        .windowToolbarStyle(.unified(showsTitle: true))
        .defaultSize(width: 1440, height: 900)
        .commands {
            CommandGroup(replacing: .newItem) {
                Button("导入图纸或文件夹...") {
                    appState.promptImportFiles()
                }
                .keyboardShortcut("o", modifiers: [.command])
            }
            CommandMenu("工作台") {
                Button("连接远程 SW 节点...") {
                    appState.showRemoteSheet = true
                }
                .keyboardShortcut("k", modifiers: [.command])

                Button("测试 SW 节点连通性") {
                    Task { await appState.refreshRemoteStatus() }
                }
                .keyboardShortcut("r", modifiers: [.command, .shift])

                Divider()

                Button("检查更新...") {
                    appState.showUpdateSheet = true
                    Task { await appState.checkForUpdates(manual: true) }
                }

                Button("设置...") {
                    appState.showSettingsSheet = true
                }
                .keyboardShortcut(",", modifiers: [.command])
            }
        }
    }
}
