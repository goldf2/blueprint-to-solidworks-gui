import SWStudioCore
import SwiftUI
import UniformTypeIdentifiers

struct MainContentView: View {
    @EnvironmentObject private var appState: AppState
    @State private var columnVisibility: NavigationSplitViewVisibility = .all

    var body: some View {
        NavigationSplitView(columnVisibility: $columnVisibility) {
            TaskSidebarView()
                .navigationSplitViewColumnWidth(min: 250, ideal: 290, max: 380)
        } content: {
            ViewportCanvasView()
                .navigationSplitViewColumnWidth(min: 480, ideal: 760)
        } detail: {
            InspectorView()
                .navigationSplitViewColumnWidth(min: 300, ideal: 340, max: 440)
        }
        .safeAreaInset(edge: .top, spacing: 0) {
            if let message = appState.bannerMessage {
                StatusBannerView(message: message, isError: appState.bannerIsError) {
                    appState.clearBanner()
                }
            }
        }
        .toolbar {
            ToolbarItemGroup(placement: .navigation) {
                Button {
                    appState.promptImportFiles()
                } label: {
                    Label("导入", systemImage: "folder.badge.plus")
                }
                .help("导入蓝图文件或文件夹 (Cmd+O)")

                if let task = appState.selectedTask {
                    Button {
                        Task { await appState.analyzeTask(task) }
                    } label: {
                        Label("AI 解析", systemImage: "sparkles")
                    }
                    .help("调用 AI 解析当前蓝图并生成参数规格")

                    Button {
                        Task { await appState.buildTask(task, repairMode: .rebuild3D) }
                    } label: {
                        Label("远程建模", systemImage: "cube.transparent")
                    }
                    .help("提交到远程 SolidWorks 节点生成 3D/2D")
                    .disabled(!appState.isRemoteConfigured)
                }
            }

            ToolbarItem(placement: .principal) {
                Picker("视图模式", selection: $appState.viewportMode) {
                    ForEach(ViewportMode.allCases) { mode in
                        Label(mode.label, systemImage: mode.systemImage)
                            .tag(mode)
                    }
                }
                .pickerStyle(.segmented)
                .frame(maxWidth: 420)
            }

            ToolbarItemGroup(placement: .primaryAction) {
                if appState.hasAvailableUpdate {
                    UpdateAvailablePillButton()
                        .help("点击查看更新详情并下载安装")
                }

                RemoteStatusPillButton()
                    .help("点击配置或测试远程 SolidWorks 建模节点")

                Button {
                    appState.showSettingsSheet = true
                } label: {
                    Label("设置", systemImage: "gearshape")
                }
                .help("输出目录、导出格式与 AI 引擎设置")
            }
        }
        .sheet(isPresented: $appState.showRemoteSheet) {
            RemoteNodeSheet()
                .environmentObject(appState)
        }
        .sheet(isPresented: $appState.showSettingsSheet) {
            SettingsSheet()
                .environmentObject(appState)
        }
        .sheet(isPresented: $appState.showUpdateSheet) {
            UpdateSheet()
                .environmentObject(appState)
        }
        .overlay {
            if case .starting = appState.bridgeState {
                BridgeStartupOverlay()
            }
        }
    }
}

private struct UpdateAvailablePillButton: View {
    @EnvironmentObject private var appState: AppState

    var body: some View {
        let rawVersion = appState.updateCheckResult?.latest?.version
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let versionLabel: String = {
            guard !rawVersion.isEmpty else { return "" }
            if rawVersion.hasPrefix("v") || rawVersion.hasPrefix("V") {
                return rawVersion
            }
            return "v\(rawVersion)"
        }()

        Button {
            appState.showUpdateSheet = true
        } label: {
            HStack(spacing: 5) {
                Image(systemName: "arrow.down.circle.fill")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(.blue)
                Text(versionLabel.isEmpty ? "发现新版本" : "发现新版本 \(versionLabel)")
                    .font(.system(size: 11, weight: .semibold))
                    .lineLimit(1)
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 5)
            .background(
                Capsule()
                    .fill(Color.blue.opacity(0.12))
                    .overlay(
                        Capsule()
                            .strokeBorder(Color.blue.opacity(0.45), lineWidth: 1)
                    )
            )
        }
        .buttonStyle(.plain)
    }
}

private struct RemoteStatusPillButton: View {
    @EnvironmentObject private var appState: AppState

    var body: some View {
        let info = appState.remoteStatusPillInfo
        Button {
            appState.showRemoteSheet = true
        } label: {
            HStack(spacing: 6) {
                Circle()
                    .fill(info.color)
                    .frame(width: 8, height: 8)
                VStack(alignment: .leading, spacing: 0) {
                    Text(info.title)
                        .font(.system(size: 11, weight: .semibold))
                        .lineLimit(1)
                    Text(info.subtitle)
                        .font(.system(size: 9))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
                if appState.isTestingRemote {
                    ProgressView()
                        .controlSize(.mini)
                }
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 4)
            .background(
                Capsule()
                    .fill(Color(nsColor: .controlBackgroundColor))
                    .overlay(
                        Capsule()
                            .strokeBorder(info.color.opacity(0.45), lineWidth: 1)
                    )
            )
        }
        .buttonStyle(.plain)
    }
}

private struct StatusBannerView: View {
    let message: String
    let isError: Bool
    let onDismiss: () -> Void

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: isError ? "exclamationmark.triangle.fill" : "checkmark.circle.fill")
                .foregroundStyle(isError ? .red : .green)
            Text(message)
                .font(.callout)
                .lineLimit(2)
            Spacer()
            Button {
                onDismiss()
            } label: {
                Image(systemName: "xmark")
                    .font(.caption.weight(.semibold))
            }
            .buttonStyle(.plain)
            .foregroundStyle(.secondary)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 8)
        .background(
            (isError ? Color.red.opacity(0.10) : Color.green.opacity(0.10))
                .overlay(alignment: .bottom) {
                    Divider()
                }
        )
    }
}

private struct BridgeStartupOverlay: View {
    var body: some View {
        VStack(spacing: 12) {
            ProgressView()
                .controlSize(.large)
            Text("正在启动本地桥接服务...")
                .font(.headline)
            Text("连接 Python headless bridge (bp2sw.studio_bridge)")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
        .padding(24)
        .background(
            RoundedRectangle(cornerRadius: 14)
                .fill(.regularMaterial)
                .shadow(radius: 16)
        )
    }
}

// MARK: - File Drop Helper

enum FileDropHelper {
    static func extractFileURLs(from providers: [NSItemProvider], completion: @escaping ([URL]) -> Void) -> Bool {
        let matching = providers.filter { $0.hasItemConformingToTypeIdentifier(UTType.fileURL.identifier) }
        guard !matching.isEmpty else { return false }

        let group = DispatchGroup()
        let lock = NSLock()
        var urls: [URL] = []

        for provider in matching {
            group.enter()
            provider.loadItem(forTypeIdentifier: UTType.fileURL.identifier, options: nil) { item, _ in
                defer { group.leave() }
                let resolved: URL?
                if let data = item as? Data {
                    resolved = URL(dataRepresentation: data, relativeTo: nil)
                } else if let url = item as? URL {
                    resolved = url
                } else if let nsurl = item as? NSURL {
                    resolved = nsurl as URL
                } else {
                    resolved = nil
                }
                if let resolved {
                    lock.lock()
                    urls.append(resolved)
                    lock.unlock()
                }
            }
        }

        group.notify(queue: .main) {
            completion(urls)
        }
        return true
    }
}
