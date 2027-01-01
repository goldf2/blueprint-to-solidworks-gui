import AppKit
import Combine
import Foundation
import SWStudioCore
import SwiftUI

enum ViewportMode: String, CaseIterable, Identifiable {
    case blueprint
    case preview3D
    case drawing2D
    case split

    var id: String { rawValue }

    var label: String {
        switch self {
        case .blueprint: return "原蓝图"
        case .preview3D: return "3D 预览"
        case .drawing2D: return "2D 工程图"
        case .split: return "分屏对照"
        }
    }

    var systemImage: String {
        switch self {
        case .blueprint: return "doc.text.image"
        case .preview3D: return "cube"
        case .drawing2D: return "doc.richtext"
        case .split: return "rectangle.split.2x1"
        }
    }
}

enum BridgeConnectionState: Equatable {
    case idle
    case starting
    case connected(port: Int, version: String)
    case failed(String)
}

@MainActor
final class AppState: ObservableObject {
    // MARK: - Published State

    @Published var bridgeState: BridgeConnectionState = .idle
    @Published var localHealth: LocalHealthDTO?
    @Published var config: BridgeConfigDTO = BridgeConfigDTO()

    @Published var tasks: [TaskItem] = []
    @Published var selectedTaskID: String?
    @Published var viewportMode: ViewportMode = .blueprint
    @Published var showLogDrawer: Bool = false

    @Published var remoteProbe: RemoteProbeResponse?
    @Published var isTestingRemote: Bool = false

    @Published var showRemoteSheet: Bool = false
    @Published var showSettingsSheet: Bool = false
    @Published var bannerMessage: String?
    @Published var bannerIsError: Bool = false

    @Published var activeJobs: [String: JobStatusDTO] = [:]
    @Published var jobLogsByTask: [String: [String]] = [:]
    @Published var isScanning: Bool = false
    @Published var isSavingConfig: Bool = false
    @Published var isSavingSpec: Bool = false

    // MARK: - Internals

    private let processManager = BridgeProcessManager()
    private var client: BridgeClient?
    private var pollingTasks: [String: Task<Void, Never>] = [:]
    private var hasStarted = false
    private var bannerDismissTask: Task<Void, Never>?

    var selectedTask: TaskItem? {
        guard let selectedTaskID else { return nil }
        return tasks.first(where: { $0.id == selectedTaskID })
    }

    var activeJobForSelectedTask: JobStatusDTO? {
        guard let task = selectedTask else { return nil }
        return activeJobs.values.first(where: {
            $0.sourcePath == task.sourcePath && !$0.isTerminal
        })
    }

    var logsForSelectedTask: [String] {
        guard let task = selectedTask else { return [] }
        return jobLogsByTask[task.sourcePath] ?? []
    }

    var isRemoteConfigured: Bool {
        !config.swRemoteUrl.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    var remoteStatusPillInfo: (color: Color, title: String, subtitle: String) {
        if !isRemoteConfigured {
            return (.secondary, "SW 节点未配置", "点击配对")
        }
        guard let probe = remoteProbe else {
            return (.orange, "SW 节点待检测", shortHost(from: config.swRemoteUrl))
        }
        if !probe.ok {
            return (.orange, "SW 节点不可达", shortHost(from: config.swRemoteUrl))
        }
        let host = nonEmpty(probe.health?.hostname) ?? shortHost(from: probe.url.isEmpty ? config.swRemoteUrl : probe.url)
        let latencyText = probe.latencyMs.map { String(format: "%.0f ms", $0) } ?? "--"
        guard let health = probe.health else {
            return (.orange, "SW 节点在线", "\(host)  \(latencyText)")
        }
        if !health.swConnected {
            return (.orange, "SW 未连接", "\(host)  \(latencyText)")
        }
        let parallelMax = health.capabilities?.parallelMax ?? (health.parallel ? 2 : 1)
        let slotText = "\(health.runningJobs)/\(max(1, parallelMax)) 槽"
        return (.green, host, "\(slotText)  \(latencyText)")
    }

    // MARK: - Lifecycle

    func startIfNeeded() {
        guard !hasStarted else { return }
        hasStarted = true
        Task {
            await startBridge()
        }
    }

    func startBridge() async {
        bridgeState = .starting
        clearBanner()

        let manager = processManager
        do {
            let handshake = try await Task.detached(priority: .userInitiated) {
                try manager.start(handshakeTimeout: 15.0)
            }.value

            let newClient = try BridgeClient(port: handshake.port, token: handshake.token)
            self.client = newClient

            let health = try await newClient.health()
            self.localHealth = health
            self.bridgeState = .connected(port: handshake.port, version: health.appVersion)

            let loadedConfig = try await newClient.getConfig()
            self.config = loadedConfig

            if !loadedConfig.swRemoteUrl.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                await refreshRemoteStatus()
            }
        } catch {
            self.client = nil
            self.bridgeState = .failed(error.localizedDescription)
            showBanner(error.localizedDescription, isError: true, autoDismiss: false)
        }
    }

    func shutdown() {
        bannerDismissTask?.cancel()
        for (_, task) in pollingTasks {
            task.cancel()
        }
        pollingTasks.removeAll()
        client = nil
        processManager.stop()
    }

    // MARK: - Workspace Import & Scan

    func promptImportFiles() {
        let panel = NSOpenPanel()
        panel.title = "选择蓝图文件或图纸目录"
        panel.canChooseFiles = true
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = true
        panel.resolvesAliases = true
        guard panel.runModal() == .OK else { return }
        let urls = panel.urls
        Task {
            await scanPaths(urls.map(\.path))
        }
    }

    func handleDroppedURLs(_ urls: [URL]) {
        let paths = urls
            .filter(\.isFileURL)
            .map(\.path)
        guard !paths.isEmpty else { return }
        Task {
            await scanPaths(paths)
        }
    }

    func scanPaths(_ paths: [String], recursive: Bool = true) async {
        guard let client else {
            showBanner("本地桥接服务尚未就绪", isError: true)
            return
        }
        isScanning = true
        defer { isScanning = false }
        do {
            let scanned = try await client.scanWorkspace(paths: paths, recursive: recursive)
            mergeTasks(scanned)
            if selectedTaskID == nil, let first = tasks.first {
                selectedTaskID = first.id
            }
            if scanned.isEmpty {
                showBanner("未在所选路径中发现受支持的蓝图文件", isError: false)
            } else {
                showBanner("已扫描并加载 \(scanned.count) 份图纸任务", isError: false)
            }
        } catch {
            showBanner("扫描失败：\(error.localizedDescription)", isError: true)
        }
    }

    func removeTask(id: String) {
        tasks.removeAll(where: { $0.id == id })
        if selectedTaskID == id {
            selectedTaskID = tasks.first?.id
        }
    }

    // MARK: - Config & Remote Node

    func saveConfig(_ updated: BridgeConfigDTO) async -> Bool {
        guard let client else {
            showBanner("本地桥接服务尚未就绪", isError: true)
            return false
        }
        isSavingConfig = true
        defer { isSavingConfig = false }
        do {
            let saved = try await client.saveConfig(updated)
            config = saved
            showBanner("设置已保存", isError: false)
            return true
        } catch {
            showBanner("保存设置失败：\(error.localizedDescription)", isError: true)
            return false
        }
    }

    func pairRemote(payload: String) async -> RemoteProbeResponse? {
        guard let client else {
            showBanner("本地桥接服务尚未就绪", isError: true)
            return nil
        }
        isTestingRemote = true
        defer { isTestingRemote = false }
        do {
            let response = try await client.pairRemote(pairingPayload: payload)
            remoteProbe = response
            if response.ok {
                if let refreshed = try? await client.getConfig() {
                    config = refreshed
                }
                showBanner("已成功配对远程 SW 节点", isError: false)
            } else {
                showBanner(response.error.isEmpty ? "配对失败" : response.error, isError: true)
            }
            return response
        } catch {
            showBanner("配对失败：\(error.localizedDescription)", isError: true)
            return nil
        }
    }

    func refreshRemoteStatus(url: String? = nil, token: String? = nil) async {
        guard let client else { return }
        isTestingRemote = true
        defer { isTestingRemote = false }
        do {
            let probe = try await client.testRemote(url: url, token: token)
            remoteProbe = probe
        } catch {
            showBanner("测试远程节点失败：\(error.localizedDescription)", isError: true)
        }
    }

    // MARK: - Task Actions

    func rotateSelectedTask(deltaDeg: Int = 90) async {
        guard let task = selectedTask else { return }
        await rotateTask(sourcePath: task.sourcePath, deltaDeg: deltaDeg)
    }

    func rotateTask(sourcePath: String, deltaDeg: Int = 90) async {
        guard let client else {
            showBanner("本地桥接服务尚未就绪", isError: true)
            return
        }
        do {
            let resp = try await client.rotateTask(sourcePath: sourcePath, deltaDeg: deltaDeg)
            if let updated = resp.task {
                upsertTask(updated)
            }
        } catch {
            showBanner("旋转蓝图失败：\(error.localizedDescription)", isError: true)
        }
    }

    func saveTaskSpec(
        sourcePath: String,
        specJson: String,
        customScript: String,
        notes: String
    ) async -> TaskMutationResponse? {
        guard let client else {
            showBanner("本地桥接服务尚未就绪", isError: true)
            return nil
        }
        isSavingSpec = true
        defer { isSavingSpec = false }
        do {
            let resp = try await client.saveTaskSpec(
                sourcePath: sourcePath,
                specJson: specJson,
                customScript: customScript,
                notes: notes
            )
            if let updated = resp.task {
                upsertTask(updated)
            }
            if resp.warnings.isEmpty {
                showBanner("规格与脚本已保存", isError: false)
            } else {
                showBanner("已保存，但包含 \(resp.warnings.count) 条校验提示", isError: false)
            }
            return resp
        } catch {
            showBanner("保存规格失败：\(error.localizedDescription)", isError: true)
            return nil
        }
    }

    func analyzeTask(_ task: TaskItem, repairFeedback: String = "") async {
        guard let client else {
            showBanner("本地桥接服务尚未就绪", isError: true)
            return
        }
        do {
            let jobId = try await client.enqueueAnalyze(sourcePath: task.sourcePath, repairFeedback: repairFeedback)
            beginPollingJob(jobId: jobId, kind: "analyze", sourcePath: task.sourcePath)
        } catch {
            showBanner("启动 AI 解析失败：\(error.localizedDescription)", isError: true)
        }
    }

    func buildTask(_ task: TaskItem, repairMode: RepairMode = .rebuild3D) async {
        guard let client else {
            showBanner("本地桥接服务尚未就绪", isError: true)
            return
        }
        do {
            let jobId = try await client.enqueueBuild(sourcePath: task.sourcePath, repairMode: repairMode)
            beginPollingJob(jobId: jobId, kind: "build", sourcePath: task.sourcePath)
        } catch {
            showBanner("启动远程建模失败：\(error.localizedDescription)", isError: true)
        }
    }

    func qaTask(_ task: TaskItem) async {
        guard let client else {
            showBanner("本地桥接服务尚未就绪", isError: true)
            return
        }
        do {
            let jobId = try await client.enqueueQA(sourcePath: task.sourcePath)
            beginPollingJob(jobId: jobId, kind: "qa", sourcePath: task.sourcePath)
        } catch {
            showBanner("启动质检失败：\(error.localizedDescription)", isError: true)
        }
    }

    func cancelActiveJob(for task: TaskItem) async {
        guard let client,
              let job = activeJobs.values.first(where: { $0.sourcePath == task.sourcePath && !$0.isTerminal }) else {
            return
        }
        do {
            _ = try await client.cancelJob(jobId: job.jobId)
            appendLogs(sourcePath: task.sourcePath, lines: ["已发送取消请求..."])
        } catch {
            showBanner("取消任务失败：\(error.localizedDescription)", isError: true)
        }
    }

    func revealOutputInFinder(for task: TaskItem) {
        let candidates = [
            task.partPath,
            task.stepPath,
            task.drawingPath,
            task.pdfPath,
            task.outputDir,
            task.sidecarPath,
            task.sourcePath
        ]
        let fm = FileManager.default
        if let target = candidates.first(where: { !$0.isEmpty && fm.fileExists(atPath: $0) }) {
            let url = URL(fileURLWithPath: target)
            NSWorkspace.shared.activateFileViewerSelecting([url])
        } else {
            showBanner("未找到可打开的输出文件或目录", isError: false)
        }
    }

    // MARK: - Job Polling

    private func beginPollingJob(jobId: String, kind: String, sourcePath: String) {
        showLogDrawer = true
        appendLogs(sourcePath: sourcePath, lines: ["[\(kind)] 任务已入队 (ID: \(jobId))"])

        pollingTasks[jobId]?.cancel()
        pollingTasks[jobId] = Task { [weak self] in
            var offset = 0
            var consecutiveErrors = 0
            let maxConsecutiveErrors = 6
            while !Task.isCancelled {
                guard let self, let client = self.client else { break }
                do {
                    let status = try await client.pollJob(jobId: jobId, logOffset: offset)
                    consecutiveErrors = 0
                    self.activeJobs[jobId] = status
                    if !status.logs.isEmpty {
                        self.appendLogs(sourcePath: sourcePath, lines: status.logs)
                    }
                    offset = max(offset, status.nextLogOffset)
                    if let updatedTask = status.task {
                        self.upsertTask(updatedTask)
                    }
                    if status.isTerminal {
                        if status.status.lowercased() == "failed" || status.status.lowercased() == "error" {
                            let detail = status.error.isEmpty ? "任务执行失败" : status.error
                            self.appendLogs(sourcePath: sourcePath, lines: ["[错误] \(detail)"])
                            self.showBanner(detail, isError: true)
                        } else if status.status.lowercased().hasPrefix("cancel") {
                            self.appendLogs(sourcePath: sourcePath, lines: ["[已取消] 任务已停止"])
                        } else {
                            self.appendLogs(sourcePath: sourcePath, lines: ["[完成] \(kind) 任务完成"])
                            self.showBanner("\(self.jobKindLabel(kind))已完成", isError: false)
                        }
                        self.pollingTasks.removeValue(forKey: jobId)
                        break
                    }
                } catch let error as BridgeError {
                    if case .httpError(let statusCode, let message) = error,
                       (400...499).contains(statusCode),
                       statusCode != 408,
                       statusCode != 429 {
                        let detail = message.isEmpty ? error.localizedDescription : message
                        self.appendLogs(sourcePath: sourcePath, lines: ["[终止轮询] HTTP \(statusCode)：\(detail)"])
                        self.showBanner("任务轮询已终止 (HTTP \(statusCode))：\(detail)", isError: true)
                        self.pollingTasks.removeValue(forKey: jobId)
                        break
                    }
                    consecutiveErrors += 1
                    self.appendLogs(
                        sourcePath: sourcePath,
                        lines: ["[轮询异常 \(consecutiveErrors)/\(maxConsecutiveErrors)] \(error.localizedDescription)"]
                    )
                    if consecutiveErrors >= maxConsecutiveErrors {
                        self.showBanner("任务轮询连续失败 \(maxConsecutiveErrors) 次，已停止轮询：\(error.localizedDescription)", isError: true)
                        self.pollingTasks.removeValue(forKey: jobId)
                        break
                    }
                } catch {
                    consecutiveErrors += 1
                    self.appendLogs(
                        sourcePath: sourcePath,
                        lines: ["[轮询异常 \(consecutiveErrors)/\(maxConsecutiveErrors)] \(error.localizedDescription)"]
                    )
                    if consecutiveErrors >= maxConsecutiveErrors {
                        self.showBanner("任务轮询连续失败 \(maxConsecutiveErrors) 次，已停止轮询：\(error.localizedDescription)", isError: true)
                        self.pollingTasks.removeValue(forKey: jobId)
                        break
                    }
                }
                try? await Task.sleep(nanoseconds: 700_000_000)
            }
            if let self, !Task.isCancelled {
                self.pollingTasks.removeValue(forKey: jobId)
            }
        }
    }

    private func appendLogs(sourcePath: String, lines: [String]) {
        var existing = jobLogsByTask[sourcePath] ?? []
        existing.append(contentsOf: lines)
        if existing.count > 1000 {
            existing.removeFirst(existing.count - 1000)
        }
        jobLogsByTask[sourcePath] = existing
    }

    func clearLogs(for task: TaskItem) {
        jobLogsByTask[task.sourcePath] = []
    }

    // MARK: - Helpers

    private func mergeTasks(_ incoming: [TaskItem]) {
        for item in incoming {
            upsertTask(item)
        }
    }

    private func upsertTask(_ item: TaskItem) {
        if let idx = tasks.firstIndex(where: { $0.id == item.id || $0.sourcePath == item.sourcePath }) {
            tasks[idx] = item
        } else {
            tasks.append(item)
        }
    }

    func showBanner(_ message: String, isError: Bool, autoDismiss: Bool = true) {
        bannerDismissTask?.cancel()
        bannerMessage = message
        bannerIsError = isError
        if autoDismiss && !isError {
            bannerDismissTask = Task { [weak self] in
                try? await Task.sleep(nanoseconds: 4_000_000_000)
                if !Task.isCancelled {
                    self?.bannerMessage = nil
                }
            }
        }
    }

    func clearBanner() {
        bannerDismissTask?.cancel()
        bannerMessage = nil
    }

    private func jobKindLabel(_ kind: String) -> String {
        switch kind.lowercased() {
        case "analyze": return "AI 解析"
        case "build": return "远程 SolidWorks 建模"
        case "qa": return "质量检测"
        default: return "任务"
        }
    }

    private func shortHost(from rawURL: String) -> String {
        guard let url = URL(string: rawURL), let host = url.host, !host.isEmpty else {
            return rawURL
        }
        if let port = url.port {
            return "\(host):\(port)"
        }
        return host
    }

    private func nonEmpty(_ value: String?) -> String? {
        guard let trimmed = value?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty else {
            return nil
        }
        return trimmed
    }
}
