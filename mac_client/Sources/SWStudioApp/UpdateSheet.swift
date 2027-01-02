import AppKit
import SWStudioCore
import SwiftUI

struct UpdateSheet: View {
    @EnvironmentObject private var appState: AppState
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        let check = appState.updateCheckResult
        let latest = check?.latest
        let status = appState.updateStatus
        let statusName = status?.status.lowercased() ?? "idle"
        let isDownloadingOrVerifying = statusName == "downloading" || statusName == "verifying"
        let isReady = statusName == "ready"
        let hasUpdate = check?.hasUpdate == true

        VStack(spacing: 0) {
            HStack {
                Text("软件更新")
                    .font(.title3.weight(.semibold))
                Spacer()
                Button("关闭") { dismiss() }
                    .keyboardShortcut(.cancelAction)
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 14)

            Divider()

            VStack(alignment: .leading, spacing: 14) {
                headerSection(check: check, latest: latest)

                if let latest, hasUpdate {
                    releaseNotesSection(notes: latest.releaseNotes)
                } else if appState.isCheckingUpdates && check == nil {
                    HStack(spacing: 10) {
                        ProgressView()
                            .controlSize(.small)
                        Text("正在检查更新...")
                            .font(.callout)
                            .foregroundStyle(.secondary)
                    }
                    .frame(maxWidth: .infinity, minHeight: 120, alignment: .center)
                } else {
                    emptyStateSection(check: check)
                }

                if let status, statusName != "idle" {
                    statusSection(status: status)
                }
            }
            .padding(20)

            Divider()

            footerSection(
                check: check,
                latest: latest,
                hasUpdate: hasUpdate,
                isDownloadingOrVerifying: isDownloadingOrVerifying,
                isReady: isReady
            )
            .padding(.horizontal, 20)
            .padding(.vertical, 12)
        }
        .frame(width: 560)
        .frame(minHeight: 420)
    }

    @ViewBuilder
    private func headerSection(check: UpdateCheckResponse?, latest: UpdateReleaseDTO?) -> some View {
        let currentVersion = formattedVersion(
            nonEmpty(check?.currentVersion) ?? appState.localHealth?.appVersion ?? ""
        )
        let latestVersion = formattedVersion(latest?.version ?? "")
        let sourceUsed = nonEmpty(check?.sourceUsed) ?? ""

        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .center, spacing: 10) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(headerTitle(check: check, latestVersion: latestVersion))
                        .font(.headline)
                    HStack(spacing: 10) {
                        Text("当前版本：\(currentVersion.isEmpty ? "未知" : currentVersion)")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                        if !latestVersion.isEmpty && (check?.hasUpdate == true) {
                            Text("最新版本：\(latestVersion)")
                                .font(.caption.weight(.medium))
                                .foregroundStyle(Color.accentColor)
                        }
                    }
                }
                Spacer()
                if appState.isCheckingUpdates {
                    ProgressView()
                        .controlSize(.small)
                }
            }

            HStack(spacing: 8) {
                if !sourceUsed.isEmpty {
                    chip(
                        text: appState.updateSourceLabel(sourceUsed),
                        color: sourceUsed == "relay" ? .blue : .secondary
                    )
                }
                if check?.fallbackUsed == true {
                    chip(text: "已自动回退", color: .orange)
                }
                if check?.ignored == true && check?.hasUpdate == true {
                    chip(text: "已忽略", color: .secondary)
                }
                if latest?.isPrerelease == true {
                    chip(text: "预发布", color: .purple)
                }
                if let size = latest?.assetSize, size > 0, check?.hasUpdate == true {
                    Text(formatBytes(size))
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
                if let published = nonEmpty(latest?.publishedAt), check?.hasUpdate == true {
                    Text(formatDate(published))
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
            }
        }
    }

    @ViewBuilder
    private func releaseNotesSection(notes: String) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("更新说明")
                .font(.caption.weight(.semibold))
                .foregroundStyle(.secondary)

            ScrollView {
                let displayNotes = notes.trimmingCharacters(in: .whitespacesAndNewlines)
                Text(displayNotes.isEmpty ? "此版本未提供详细更新说明。" : displayNotes)
                    .font(.system(size: 12))
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .textSelection(.enabled)
                    .padding(10)
            }
            .frame(minHeight: 150, maxHeight: 240)
            .background(
                RoundedRectangle(cornerRadius: 8)
                    .fill(Color(nsColor: .textBackgroundColor))
                    .overlay(
                        RoundedRectangle(cornerRadius: 8)
                            .strokeBorder(Color(nsColor: .separatorColor), lineWidth: 1)
                    )
            )
        }
    }

    @ViewBuilder
    private func emptyStateSection(check: UpdateCheckResponse?) -> some View {
        VStack(spacing: 8) {
            if let check {
                Image(systemName: check.ok ? "checkmark.circle" : "exclamationmark.triangle")
                    .font(.system(size: 28))
                    .foregroundStyle(check.ok ? .green : .orange)
                Text(check.message.isEmpty ? (check.ok ? "当前已是最新版本。" : "检查更新失败。") : check.message)
                    .font(.callout)
                    .multilineTextAlignment(.center)
                    .foregroundStyle(.secondary)
            } else {
                Image(systemName: "arrow.triangle.2.circlepath")
                    .font(.system(size: 28))
                    .foregroundStyle(.secondary)
                Text("点击“重新检查”获取最新版本信息。")
                    .font(.callout)
                    .foregroundStyle(.secondary)
            }
        }
        .frame(maxWidth: .infinity, minHeight: 140, alignment: .center)
        .padding(.vertical, 12)
    }

    @ViewBuilder
    private func statusSection(status: UpdateStatusResponse) -> some View {
        let lower = status.status.lowercased()
        VStack(alignment: .leading, spacing: 6) {
            if lower == "downloading" || lower == "verifying" {
                if status.totalBytes > 0 && lower == "downloading" {
                    ProgressView(value: min(max(status.progressPct, 0), 100), total: 100)
                        .progressViewStyle(.linear)
                } else {
                    ProgressView()
                        .progressViewStyle(.linear)
                }
                HStack {
                    Text(lower == "verifying" ? "正在校验 SHA-256..." : "正在下载更新包...")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    Spacer()
                    if status.totalBytes > 0 {
                        Text("\(formatBytes(status.downloadedBytes)) / \(formatBytes(status.totalBytes)) (\(String(format: "%.1f%%", status.progressPct)))")
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(.secondary)
                    } else if status.downloadedBytes > 0 {
                        Text(formatBytes(status.downloadedBytes))
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(.secondary)
                    }
                }
            } else if lower == "ready" {
                HStack(spacing: 6) {
                    Image(systemName: "checkmark.circle.fill")
                        .foregroundStyle(.green)
                    Text(status.canAutoApply ? "更新包已下载并校验完成，可立即安装并重启。" : "更新包已下载并校验完成。")
                        .font(.caption)
                        .foregroundStyle(.primary)
                }
                if !status.canAutoApply && !status.stagedFile.isEmpty {
                    Text("已暂存文件：\(status.stagedFile)")
                        .font(.caption2.monospaced())
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                        .lineLimit(2)
                }
            } else if lower == "error" {
                HStack(alignment: .top, spacing: 6) {
                    Image(systemName: "xmark.octagon.fill")
                        .foregroundStyle(.red)
                    Text(status.error.isEmpty ? "下载或校验更新包失败。" : status.error)
                        .font(.caption)
                        .foregroundStyle(.red)
                        .textSelection(.enabled)
                }
            } else if lower == "cancelled" {
                HStack(spacing: 6) {
                    Image(systemName: "minus.circle.fill")
                        .foregroundStyle(.secondary)
                    Text(status.error.isEmpty ? "下载已取消。" : status.error)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
        }
        .padding(10)
        .background(
            RoundedRectangle(cornerRadius: 8)
                .fill(Color(nsColor: .controlBackgroundColor))
        )
    }

    @ViewBuilder
    private func footerSection(
        check: UpdateCheckResponse?,
        latest: UpdateReleaseDTO?,
        hasUpdate: Bool,
        isDownloadingOrVerifying: Bool,
        isReady: Bool
    ) -> some View {
        HStack(spacing: 8) {
            Button("重新检查") {
                Task { await appState.checkForUpdates(manual: true) }
            }
            .disabled(appState.isCheckingUpdates || isDownloadingOrVerifying)

            if let browserURL = Self.validateHTTPSURL(latest?.htmlUrl ?? "") {
                Button("在浏览器中打开") {
                    NSWorkspace.shared.open(browserURL)
                }
            }

            if hasUpdate && !(check?.ignored == true) && !isDownloadingOrVerifying {
                Button("忽略此版本") {
                    Task { await appState.ignoreLatestUpdate() }
                }
            }

            Spacer()

            if isDownloadingOrVerifying {
                Button("取消下载") {
                    Task { await appState.cancelUpdateDownload() }
                }
            } else if isReady {
                Button("立即安装并重启") {
                    Task { await appState.applyDownloadedUpdate() }
                }
                .buttonStyle(.borderedProminent)
            } else if hasUpdate {
                Button("立即下载并更新") {
                    Task { await appState.startUpdateDownload() }
                }
                .buttonStyle(.borderedProminent)
                .disabled(appState.isCheckingUpdates)
            }

            Button("关闭") { dismiss() }
        }
    }

    private func chip(text: String, color: Color) -> some View {
        Text(text)
            .font(.caption2.weight(.medium))
            .padding(.horizontal, 7)
            .padding(.vertical, 2)
            .background(
                Capsule()
                    .fill(color.opacity(0.14))
            )
            .foregroundStyle(color)
    }

    private func headerTitle(check: UpdateCheckResponse?, latestVersion: String) -> String {
        guard let check else { return "检查应用更新" }
        if !check.ok {
            return "更新检查失败"
        }
        if check.hasUpdate && !latestVersion.isEmpty {
            return "发现新版本 \(latestVersion)"
        }
        return "当前已是最新版本"
    }

    private func formattedVersion(_ raw: String) -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return "" }
        if trimmed.hasPrefix("v") || trimmed.hasPrefix("V") {
            return trimmed
        }
        return "v\(trimmed)"
    }

    private func formatBytes(_ bytes: Int64) -> String {
        ByteCountFormatter.string(fromByteCount: max(0, bytes), countStyle: .file)
    }

    private func formatDate(_ iso: String) -> String {
        let trimmed = iso.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.count >= 10 {
            return String(trimmed.prefix(10))
        }
        return trimmed
    }

    private func nonEmpty(_ value: String?) -> String? {
        guard let trimmed = value?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty else {
            return nil
        }
        return trimmed
    }

    static func validateHTTPSURL(_ raw: String) -> URL? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              let components = URLComponents(string: trimmed),
              let scheme = components.scheme?.lowercased(),
              scheme == "https",
              let host = components.host,
              !host.isEmpty,
              let url = components.url else {
            return nil
        }
        return url
    }
}
