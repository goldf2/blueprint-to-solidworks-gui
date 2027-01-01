import SWStudioCore
import SwiftUI

struct InspectorView: View {
    @EnvironmentObject private var appState: AppState
    @State private var selectedTab: InspectorTab = .overview
    @State private var draftSpecJson: String = ""
    @State private var draftCustomScript: String = ""
    @State private var draftNotes: String = ""
    @State private var feedbackText: String = ""
    @State private var lastWarnings: [String] = []
    @State private var loadedTaskID: String?

    private enum InspectorTab: String, CaseIterable, Identifiable {
        case overview = "概览"
        case spec = "规格脚本"
        case qa = "质检返工"

        var id: String { rawValue }
    }

    var body: some View {
        Group {
            if let task = appState.selectedTask {
                VStack(spacing: 0) {
                    Picker("检查器标签", selection: $selectedTab) {
                        ForEach(InspectorTab.allCases) { tab in
                            Text(tab.rawValue).tag(tab)
                        }
                    }
                    .pickerStyle(.segmented)
                    .padding(12)

                    Divider()

                    ScrollView {
                        VStack(alignment: .leading, spacing: 14) {
                            switch selectedTab {
                            case .overview:
                                overviewSection(for: task)
                            case .spec:
                                specEditorSection(for: task)
                            case .qa:
                                qaSection(for: task)
                            }
                        }
                        .padding(14)
                    }

                    Divider()

                    actionFooter(for: task)
                }
                .onAppear {
                    syncDraftsIfNeeded(for: task, force: true)
                }
                .onChange(of: task.id) { _, _ in
                    syncDraftsIfNeeded(for: task, force: true)
                }
                .onChange(of: task.updatedAt) { _, _ in
                    syncDraftsIfNeeded(for: task, force: true)
                }
            } else {
                VStack(spacing: 8) {
                    Image(systemName: "sidebar.right")
                        .font(.system(size: 30))
                        .foregroundStyle(.secondary)
                    Text("选择一份图纸查看详情")
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .background(Color(nsColor: .controlBackgroundColor).opacity(0.45))
    }

    // MARK: - Overview Tab

    @ViewBuilder
    private func overviewSection(for task: TaskItem) -> some View {
        InspectorCard(title: "零件元数据") {
            KeyValueRow(label: "文件名", value: task.filename)
            KeyValueRow(label: "图号", value: task.drawingNumber.isEmpty ? "-" : task.drawingNumber)
            KeyValueRow(label: "名称", value: task.partName.isEmpty ? "-" : task.partName)
            KeyValueRow(label: "材料", value: task.material.isEmpty ? "-" : task.material)
            KeyValueRow(label: "来源类型", value: task.sourceKind.isEmpty ? "-" : task.sourceKind.uppercased())
            KeyValueRow(
                label: "输出方式",
                value: OutputLayout(rawValue: task.outputLayout)?.displayName ?? task.outputLayout
            )
            KeyValueRow(label: "旋转角度", value: "\(task.rotationDeg)°")
        }

        InspectorCard(title: "质量核验（理论 vs SW 实测）") {
            HStack(spacing: 12) {
                MassMetricBox(
                    label: "理论质量",
                    value: formatMass(task.theoreticalMassKg)
                )
                MassMetricBox(
                    label: "SW 实测质量",
                    value: formatMass(task.calculatedMassKg)
                )
                MassMetricBox(
                    label: "偏差",
                    value: formatDiff(task.massDiffPct),
                    accent: massDiffColor(task.massDiffPct)
                )
            }
        }

        InspectorCard(title: "输出文件") {
            ArtifactRow(label: "SLDPRT", path: task.partPath)
            ArtifactRow(label: "STEP", path: task.stepPath)
            ArtifactRow(label: "SLDDRW", path: task.drawingPath)
            ArtifactRow(label: "PDF", path: task.pdfPath)
            ArtifactRow(label: "DWG", path: task.dwgPath)
            ArtifactRow(label: "STL 预览", path: task.stlPreviewPath)
        }

        if !task.warnings.isEmpty {
            InspectorCard(title: "校验提示 (\(task.warnings.count))") {
                ForEach(Array(task.warnings.enumerated()), id: \.offset) { _, warning in
                    HStack(alignment: .top, spacing: 6) {
                        Image(systemName: "exclamationmark.triangle.fill")
                            .foregroundStyle(.orange)
                            .font(.caption)
                        Text(warning)
                            .font(.caption)
                            .textSelection(.enabled)
                    }
                }
            }
        }
    }

    // MARK: - Spec & Script Tab

    @ViewBuilder
    private func specEditorSection(for task: TaskItem) -> some View {
        InspectorCard(title: "参数规格 (spec_json)") {
            TextEditor(text: $draftSpecJson)
                .font(.system(size: 11, design: .monospaced))
                .frame(minHeight: 160, maxHeight: 260)
                .padding(4)
                .background(RoundedRectangle(cornerRadius: 6).fill(Color(nsColor: .textBackgroundColor)))
                .overlay(RoundedRectangle(cornerRadius: 6).strokeBorder(Color.secondary.opacity(0.25)))
        }

        InspectorCard(title: "自定义建模脚本 (custom_script)") {
            TextEditor(text: $draftCustomScript)
                .font(.system(size: 11, design: .monospaced))
                .frame(minHeight: 130, maxHeight: 220)
                .padding(4)
                .background(RoundedRectangle(cornerRadius: 6).fill(Color(nsColor: .textBackgroundColor)))
                .overlay(RoundedRectangle(cornerRadius: 6).strokeBorder(Color.secondary.opacity(0.25)))
        }

        InspectorCard(title: "备注") {
            TextField("补充尺寸约束、工艺要求或公差说明...", text: $draftNotes, axis: .vertical)
                .lineLimit(2...5)
                .textFieldStyle(.roundedBorder)
        }

        if !lastWarnings.isEmpty {
            InspectorCard(title: "保存后校验提示") {
                ForEach(Array(lastWarnings.enumerated()), id: \.offset) { _, w in
                    Text(w)
                        .font(.caption)
                        .foregroundStyle(.orange)
                }
            }
        }

        HStack {
            Spacer()
            Button {
                Task {
                    if let resp = await appState.saveTaskSpec(
                        sourcePath: task.sourcePath,
                        specJson: draftSpecJson,
                        customScript: draftCustomScript,
                        notes: draftNotes
                    ) {
                        lastWarnings = resp.warnings
                    }
                }
            } label: {
                if appState.isSavingSpec {
                    ProgressView().controlSize(.small)
                } else {
                    Label("保存规格与脚本", systemImage: "square.and.arrow.down")
                }
            }
            .buttonStyle(.borderedProminent)
            .disabled(appState.isSavingSpec)
        }
    }

    // MARK: - QA & Rework Tab

    @ViewBuilder
    private func qaSection(for task: TaskItem) -> some View {
        InspectorCard(title: "质检评分") {
            HStack(spacing: 10) {
                ScoreBox(title: "综合", score: task.qaScore)
                ScoreBox(title: "3D 模型", score: task.qa3DScore)
                ScoreBox(title: "2D 图纸", score: task.qa2DScore)
            }
            if !task.qaSummary.isEmpty {
                Text(task.qaSummary)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .padding(.top, 4)
                    .textSelection(.enabled)
            }
            HStack {
                Text("状态：\(task.qaStatus.isEmpty ? "尚未质检" : task.qaStatus)")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                Spacer()
                Button("立即质检") {
                    Task { await appState.qaTask(task) }
                }
                .controlSize(.small)
            }
        }

        InspectorCard(title: "问题清单 (\(task.qaIssues.count))") {
            if task.qaIssues.isEmpty {
                Text("暂无质检问题记录")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            } else {
                ForEach(task.qaIssues) { issue in
                    VStack(alignment: .leading, spacing: 3) {
                        HStack(spacing: 6) {
                            Image(systemName: severityIcon(issue.severity))
                                .foregroundStyle(severityColor(issue.severity))
                                .font(.caption)
                            Text(issue.category.isEmpty ? issue.severity.uppercased() : issue.category)
                                .font(.caption.weight(.semibold))
                        }
                        if !issue.description.isEmpty {
                            Text(issue.description)
                                .font(.caption)
                                .textSelection(.enabled)
                        }
                        if !issue.suggestedFix.isEmpty {
                            Text("建议：\(issue.suggestedFix)")
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                                .textSelection(.enabled)
                        }
                    }
                    .padding(8)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(RoundedRectangle(cornerRadius: 6).fill(Color(nsColor: .textBackgroundColor)))
                }
            }
        }

        InspectorCard(title: "反馈返工") {
            TextField("输入返工说明（例如：孔径应为 M8 沉头孔，右侧倒角 C2）", text: $feedbackText, axis: .vertical)
                .lineLimit(3...6)
                .textFieldStyle(.roundedBorder)

            HStack(spacing: 8) {
                Button("按反馈重新解析") {
                    let fb = feedbackText.trimmingCharacters(in: .whitespacesAndNewlines)
                    Task { await appState.analyzeTask(task, repairFeedback: fb) }
                }
                .buttonStyle(.borderedProminent)
                .controlSize(.small)

                Button("仅重绘 2D") {
                    Task { await appState.buildTask(task, repairMode: .reannotate2D) }
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .disabled(!appState.isRemoteConfigured)
            }
        }
    }

    // MARK: - Bottom Action Bar

    private func actionFooter(for task: TaskItem) -> some View {
        VStack(spacing: 8) {
            HStack(spacing: 8) {
                Button {
                    Task { await appState.analyzeTask(task) }
                } label: {
                    Label("AI 解析", systemImage: "sparkles")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)

                Button {
                    Task { await appState.buildTask(task, repairMode: .rebuild3D) }
                } label: {
                    Label("远程建模", systemImage: "cube")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                .disabled(!appState.isRemoteConfigured)
            }

            Button {
                appState.revealOutputInFinder(for: task)
            } label: {
                Label("在 Finder 中打开输出目录", systemImage: "folder")
                    .frame(maxWidth: .infinity)
            }
            .buttonStyle(.bordered)
            .controlSize(.small)
        }
        .padding(12)
        .background(Color(nsColor: .controlBackgroundColor))
    }

    // MARK: - Helpers

    private func syncDraftsIfNeeded(for task: TaskItem, force: Bool) {
        if force || loadedTaskID != task.id {
            draftSpecJson = task.specJson
            draftCustomScript = task.customScript
            draftNotes = task.notes
            lastWarnings = task.warnings
            loadedTaskID = task.id
        }
    }

    private func formatMass(_ kg: Double?) -> String {
        guard let kg, kg > 0 else { return "-" }
        if kg < 1.0 {
            return String(format: "%.0f g", kg * 1000.0)
        }
        return String(format: "%.3f kg", kg)
    }

    private func formatDiff(_ diffPct: Double?) -> String {
        guard let diffPct else { return "-" }
        return String(format: "%+.1f%%", diffPct)
    }

    private func massDiffColor(_ diffPct: Double?) -> Color {
        guard let diffPct else { return .secondary }
        let absVal = abs(diffPct)
        if absVal <= 5.0 { return .green }
        if absVal <= 15.0 { return .orange }
        return .red
    }

    private func severityIcon(_ severity: String) -> String {
        switch severity.lowercased() {
        case "critical", "error", "high": return "xmark.octagon.fill"
        case "warning", "warn", "medium": return "exclamationmark.triangle.fill"
        default: return "info.circle.fill"
        }
    }

    private func severityColor(_ severity: String) -> Color {
        switch severity.lowercased() {
        case "critical", "error", "high": return .red
        case "warning", "warn", "medium": return .orange
        default: return .blue
        }
    }
}

private struct InspectorCard<Content: View>: View {
    let title: String
    @ViewBuilder let content: Content

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title)
                .font(.caption.weight(.semibold))
                .foregroundStyle(.secondary)
            content
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 8)
                .fill(Color(nsColor: .windowBackgroundColor))
                .overlay(
                    RoundedRectangle(cornerRadius: 8)
                        .strokeBorder(Color.secondary.opacity(0.18))
                )
        )
    }
}

private struct KeyValueRow: View {
    let label: String
    let value: String

    var body: some View {
        HStack(alignment: .top) {
            Text(label)
                .font(.caption)
                .foregroundStyle(.secondary)
                .frame(width: 66, alignment: .leading)
            Text(value)
                .font(.caption)
                .textSelection(.enabled)
            Spacer(minLength: 0)
        }
    }
}

private struct MassMetricBox: View {
    let label: String
    let value: String
    var accent: Color = .primary

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(label)
                .font(.system(size: 10))
                .foregroundStyle(.secondary)
            Text(value)
                .font(.system(size: 13, weight: .semibold).monospacedDigit())
                .foregroundStyle(accent)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

private struct ScoreBox: View {
    let title: String
    let score: Int?

    var body: some View {
        VStack(spacing: 2) {
            Text(title)
                .font(.system(size: 10))
                .foregroundStyle(.secondary)
            if let score {
                Text("\(score)")
                    .font(.system(size: 18, weight: .bold).monospacedDigit())
                    .foregroundStyle(scoreColor(score))
            } else {
                Text("-")
                    .font(.system(size: 18, weight: .bold))
                    .foregroundStyle(.secondary)
            }
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 6)
        .background(RoundedRectangle(cornerRadius: 6).fill(Color(nsColor: .controlBackgroundColor)))
    }

    private func scoreColor(_ value: Int) -> Color {
        if value >= 85 { return .green }
        if value >= 65 { return .orange }
        return .red
    }
}

private struct ArtifactRow: View {
    let label: String
    let path: String

    var body: some View {
        let exists = !path.isEmpty && FileManager.default.fileExists(atPath: path)
        HStack(spacing: 6) {
            Image(systemName: exists ? "checkmark.circle.fill" : "circle")
                .foregroundStyle(exists ? .green : .secondary.opacity(0.5))
                .font(.caption)
            Text(label)
                .font(.caption.weight(.medium))
                .frame(width: 58, alignment: .leading)
            Text(exists ? URL(fileURLWithPath: path).lastPathComponent : "未生成")
                .font(.caption2)
                .foregroundStyle(exists ? .primary : .secondary)
                .lineLimit(1)
            Spacer(minLength: 0)
        }
    }
}
