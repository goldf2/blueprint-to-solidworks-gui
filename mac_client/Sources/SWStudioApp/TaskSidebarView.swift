import SWStudioCore
import SwiftUI
import UniformTypeIdentifiers

struct TaskSidebarView: View {
    @EnvironmentObject private var appState: AppState
    @State private var searchText: String = ""
    @State private var isDropTargeted: Bool = false

    private var filteredTasks: [TaskItem] {
        let q = searchText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !q.isEmpty else { return appState.tasks }
        return appState.tasks.filter {
            $0.filename.lowercased().contains(q)
                || $0.partName.lowercased().contains(q)
                || $0.drawingNumber.lowercased().contains(q)
                || $0.material.lowercased().contains(q)
        }
    }

    var body: some View {
        VStack(spacing: 0) {
            headerBar

            Divider()

            if appState.tasks.isEmpty {
                emptyState
            } else {
                List(selection: $appState.selectedTaskID) {
                    ForEach(filteredTasks) { task in
                        TaskRowView(
                            task: task,
                            isRunning: appState.activeJobs.values.contains(where: {
                                $0.sourcePath == task.sourcePath && !$0.isTerminal
                            })
                        )
                        .tag(task.id)
                        .contextMenu {
                            contextMenu(for: task)
                        }
                    }
                }
                .listStyle(.sidebar)
            }

            Divider()

            footerBar
        }
        .searchable(text: $searchText, placement: .sidebar, prompt: "筛选图号 / 名称 / 材料")
        .overlay {
            if isDropTargeted {
                RoundedRectangle(cornerRadius: 10)
                    .strokeBorder(Color.accentColor, style: StrokeStyle(lineWidth: 2, dash: [6, 4]))
                    .background(Color.accentColor.opacity(0.08).clipShape(RoundedRectangle(cornerRadius: 10)))
                    .padding(6)
                    .allowsHitTesting(false)
            }
        }
        .onDrop(of: [.fileURL], isTargeted: $isDropTargeted) { providers in
            FileDropHelper.extractFileURLs(from: providers) { urls in
                appState.handleDroppedURLs(urls)
            }
        }
    }

    private var headerBar: some View {
        HStack {
            Text("图纸任务")
                .font(.headline)
            Spacer()
            if appState.isScanning {
                ProgressView()
                    .controlSize(.small)
            }
            Text("\(appState.tasks.count)")
                .font(.caption.monospacedDigit())
                .padding(.horizontal, 7)
                .padding(.vertical, 2)
                .background(Capsule().fill(Color.secondary.opacity(0.16)))
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
    }

    private var emptyState: some View {
        VStack(spacing: 12) {
            Spacer()
            Image(systemName: "tray.and.arrow.down")
                .font(.system(size: 32))
                .foregroundStyle(.secondary)
            Text("拖入蓝图文件或文件夹")
                .font(.subheadline.weight(.medium))
            Text("支持 PDF / PNG / JPG / DWG / DXF\n输出将就地写入图纸所在目录")
                .font(.caption)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
            Button("选择文件或文件夹...") {
                appState.promptImportFiles()
            }
            .buttonStyle(.borderedProminent)
            .controlSize(.small)
            Spacer()
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .padding()
    }

    private var footerBar: some View {
        HStack(spacing: 8) {
            Circle()
                .fill(bridgeDotColor)
                .frame(width: 7, height: 7)
            Text(bridgeLabel)
                .font(.caption2)
                .foregroundStyle(.secondary)
                .lineLimit(1)
            Spacer()
            if case .failed = appState.bridgeState {
                Button("重连") {
                    Task { await appState.startBridge() }
                }
                .font(.caption2)
                .buttonStyle(.link)
            }
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 7)
    }

    private var bridgeDotColor: Color {
        switch appState.bridgeState {
        case .connected: return .green
        case .starting: return .orange
        case .failed: return .red
        case .idle: return .secondary
        }
    }

    private var bridgeLabel: String {
        switch appState.bridgeState {
        case .connected(let port, _):
            return "本地桥接已就绪 (:\(port))"
        case .starting:
            return "正在启动桥接服务..."
        case .failed:
            return "桥接服务连接失败"
        case .idle:
            return "桥接未启动"
        }
    }

    @ViewBuilder
    private func contextMenu(for task: TaskItem) -> some View {
        Button("AI 解析蓝图") {
            Task { await appState.analyzeTask(task) }
        }
        Button("远程 SolidWorks 建模") {
            Task { await appState.buildTask(task, repairMode: .rebuild3D) }
        }
        .disabled(!appState.isRemoteConfigured)
        Button("仅重绘 2D 工程图") {
            Task { await appState.buildTask(task, repairMode: .reannotate2D) }
        }
        .disabled(!appState.isRemoteConfigured)
        Button("运行质量检测 (QA)") {
            Task { await appState.qaTask(task) }
        }
        Divider()
        Button("顺时针旋转 90 度") {
            Task { await appState.rotateTask(sourcePath: task.sourcePath, deltaDeg: 90) }
        }
        Button("在 Finder 中显示输出") {
            appState.revealOutputInFinder(for: task)
        }
        Divider()
        Button("从列表移除", role: .destructive) {
            appState.removeTask(id: task.id)
        }
    }
}

private struct TaskRowView: View {
    let task: TaskItem
    let isRunning: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 6) {
                if isRunning {
                    ProgressView()
                        .controlSize(.mini)
                } else {
                    Image(systemName: iconName)
                        .foregroundStyle(statusColor)
                        .font(.system(size: 12))
                }
                Text(task.displayTitle)
                    .font(.system(size: 13, weight: .medium))
                    .lineLimit(1)
                Spacer()
                if let score = task.qaScore {
                    Text("\(score)")
                        .font(.system(size: 10, weight: .semibold).monospacedDigit())
                        .padding(.horizontal, 5)
                        .padding(.vertical, 1)
                        .background(Capsule().fill(qaScoreColor(score).opacity(0.18)))
                        .foregroundStyle(qaScoreColor(score))
                }
            }

            HStack(spacing: 6) {
                if !task.drawingNumber.isEmpty {
                    Text(task.drawingNumber)
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                } else {
                    Text(task.filename)
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
                Spacer()
                BadgeLabel(text: localizedStatus(task.status), color: statusColor)
                if task.freshness == "stale_source_modified" {
                    BadgeLabel(text: "源文件已变更", color: .orange)
                } else if task.freshness == "missing_source" {
                    BadgeLabel(text: "源文件缺失", color: .red)
                }
            }
        }
        .padding(.vertical, 3)
    }

    private var iconName: String {
        if task.isNonPart { return "doc.text" }
        switch task.sourceKind.lowercased() {
        case "pdf": return "doc.richtext"
        case "dwg", "dxf": return "compass.drawing"
        default: return "photo"
        }
    }

    private var statusColor: Color {
        switch task.status {
        case "失败", "质检未通过":
            return .red
        case "已完成", "质检通过":
            return .green
        case "已识图":
            return .blue
        case "识图中", "建模中":
            return .orange
        case "待识图", "非零件图", "":
            return .secondary
        default:
            let s = task.status.lowercased()
            if s.contains("fail") || s.contains("error") { return .red }
            if s.contains("built") || s.contains("complete") || s.contains("done") || s.contains("pass") { return .green }
            if s.contains("analy") || s.contains("ready") || s.contains("spec") { return .blue }
            if s.contains("run") || s.contains("build") || s.contains("queue") { return .orange }
            return .secondary
        }
    }

    private func localizedStatus(_ status: String) -> String {
        switch status {
        case "待识图", "识图中", "已识图", "建模中", "已完成", "质检通过", "质检未通过", "失败", "非零件图":
            return status
        default:
            switch status.lowercased() {
            case "pending", "": return "待识图"
            case "analyzing": return "识图中"
            case "analyzed", "spec_ready", "ready": return "已识图"
            case "building": return "建模中"
            case "built", "completed", "done": return "已完成"
            case "qa_running": return "质检中"
            case "failed", "error": return "失败"
            case "non_part": return "非零件图"
            default: return status
            }
        }
    }

    private func qaScoreColor(_ score: Int) -> Color {
        if score >= 85 { return .green }
        if score >= 65 { return .orange }
        return .red
    }
}

private struct BadgeLabel: View {
    let text: String
    let color: Color

    var body: some View {
        Text(text)
            .font(.system(size: 10, weight: .medium))
            .padding(.horizontal, 6)
            .padding(.vertical, 1)
            .background(Capsule().fill(color.opacity(0.14)))
            .foregroundStyle(color)
    }
}
