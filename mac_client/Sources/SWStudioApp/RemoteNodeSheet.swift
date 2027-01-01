import AppKit
import SWStudioCore
import SwiftUI

private enum RemoteConnectionTab: String, CaseIterable, Identifiable {
    case cloud
    case direct

    var id: String { rawValue }

    var label: String {
        switch self {
        case .cloud: return "账号登录匹配（推荐）"
        case .direct: return "局域网配对码（直连）"
        }
    }
}

struct RemoteNodeSheet: View {
    @EnvironmentObject private var appState: AppState
    @Environment(\.dismiss) private var dismiss

    @State private var selectedTab: RemoteConnectionTab = .cloud
    @State private var relayURLText: String = "https://sw.oaktechz.com"
    @State private var copiedLoginURL: Bool = false

    @State private var pairingText: String = ""
    @State private var validationError: String?
    @State private var latestProbe: RemoteProbeResponse?

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("远程 SolidWorks 建模节点")
                        .font(.title3.weight(.semibold))
                    Text(selectedTab == .cloud
                         ? "登录 Casdoor 云端账号自动匹配在线 Windows 建模端"
                         : "粘贴 Windows 建模端生成的配对 JSON 或 bp2sw://remote?... 链接")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button("关闭") { dismiss() }
                    .keyboardShortcut(.cancelAction)
            }

            Picker("连接方式", selection: $selectedTab) {
                ForEach(RemoteConnectionTab.allCases) { tab in
                    Text(tab.label).tag(tab)
                }
            }
            .pickerStyle(.segmented)

            Divider()

            if selectedTab == .cloud {
                ScrollView {
                    cloudTabContent
                }
            } else {
                directPairingTabContent
            }

            Spacer(minLength: 0)
        }
        .padding(20)
        .frame(width: 580, height: 560)
        .onAppear {
            latestProbe = appState.remoteProbe
            let savedRelay = appState.config.cloudRelayUrl.trimmingCharacters(in: .whitespacesAndNewlines)
            if !savedRelay.isEmpty {
                relayURLText = savedRelay
            } else if let statusRelay = appState.cloudStatus?.relayUrl,
                      !statusRelay.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                relayURLText = statusRelay
            }

            if appState.config.swExecutionMode == "remote"
                && appState.isDirectRemoteConfigured
                && !appState.isCloudLoggedIn {
                selectedTab = .direct
            } else {
                selectedTab = .cloud
            }

            if appState.isCloudLoggedIn {
                Task {
                    await appState.refreshCloudNodes()
                }
            }
        }
    }

    // MARK: - Cloud Account Tab

    private var cloudTabContent: some View {
        VStack(alignment: .leading, spacing: 14) {
            VStack(alignment: .leading, spacing: 6) {
                Text("云端中继服务地址")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.secondary)
                TextField("https://sw.oaktechz.com", text: $relayURLText)
                    .textFieldStyle(.roundedBorder)
                    .font(.system(size: 12, design: .monospaced))
                    .disabled(appState.isCloudLoggingIn)
            }

            if appState.isCloudLoggedIn {
                cloudUserCard
                cloudNodesSection
                if let probe = latestProbe ?? appState.remoteProbe {
                    probeResultCard(probe)
                }
            } else {
                cloudLoggedOutCard
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private var cloudLoggedOutCard: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("登录后可自动发现并连接同账号下的 Windows SolidWorks 建模端，无需局域网 IP 或手动配对码。")
                .font(.caption)
                .foregroundStyle(.secondary)

            if appState.isCloudLoggingIn {
                HStack(spacing: 10) {
                    ProgressView()
                        .controlSize(.small)
                    Text("已在默认浏览器打开登录页，正在等待账号授权完成...")
                        .font(.callout)
                }

                HStack(spacing: 8) {
                    Button(copiedLoginURL ? "已复制登录链接" : "复制登录链接") {
                        copyPendingLoginURL()
                    }
                    .buttonStyle(.bordered)
                    .disabled(appState.pendingLoginAuthURL.isEmpty)

                    Button("取消登录") {
                        appState.cancelCloudLogin()
                        copiedLoginURL = false
                    }
                    .buttonStyle(.bordered)
                }
            } else {
                Button("使用 Casdoor 账号登录") {
                    copiedLoginURL = false
                    let relay = relayURLText
                    Task {
                        await appState.startCloudLogin(relayUrl: relay)
                    }
                }
                .buttonStyle(.borderedProminent)
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 8)
                .fill(Color(nsColor: .controlBackgroundColor))
                .overlay(
                    RoundedRectangle(cornerRadius: 8)
                        .strokeBorder(Color.secondary.opacity(0.2))
                )
        )
    }

    private var cloudUserCard: some View {
        let user = appState.cloudStatus?.user
        let displayName = {
            if let name = user?.displayName, !name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                return name
            }
            if !appState.config.cloudUserName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                return appState.config.cloudUserName
            }
            if let id = user?.userId, !id.isEmpty {
                return id
            }
            return "已登录账号"
        }()
        let email = (user?.email.isEmpty == false ? user?.email : nil)
            ?? (appState.config.cloudUserEmail.isEmpty ? nil : appState.config.cloudUserEmail)
            ?? ""

        return HStack(spacing: 12) {
            Image(systemName: "person.crop.circle.fill")
                .font(.system(size: 28))
                .foregroundStyle(Color.accentColor)

            VStack(alignment: .leading, spacing: 2) {
                Text(displayName)
                    .font(.subheadline.weight(.semibold))
                if !email.isEmpty {
                    Text(email)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                }
            }

            Spacer()

            Button("刷新节点") {
                Task {
                    await appState.refreshCloudNodes()
                }
            }
            .buttonStyle(.bordered)
            .controlSize(.small)
            .disabled(appState.isRefreshingNodes)

            if appState.isRefreshingNodes {
                ProgressView()
                    .controlSize(.small)
            }

            Button("退出登录") {
                Task {
                    await appState.logoutCloud()
                    latestProbe = nil
                }
            }
            .buttonStyle(.bordered)
            .controlSize(.small)
        }
        .padding(12)
        .background(
            RoundedRectangle(cornerRadius: 8)
                .fill(Color(nsColor: .controlBackgroundColor))
        )
    }

    private var cloudNodesSection: some View {
        let selectedID = appState.selectedCloudNode?.nodeId ?? appState.config.cloudNodeId
        let hasOnlineNode = appState.cloudNodes.contains(where: { $0.online })

        return VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("Windows SolidWorks 节点")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.secondary)
                Spacer()
                Text("在线 \(appState.cloudNodes.filter(\.online).count) / 总计 \(appState.cloudNodes.count)")
                    .font(.caption2.monospacedDigit())
                    .foregroundStyle(.secondary)
            }

            if appState.cloudNodes.isEmpty {
                emptyNodesHint(hasOfflineNodes: false)
            } else {
                VStack(spacing: 6) {
                    ForEach(appState.cloudNodes) { node in
                        cloudNodeRow(node, isSelected: node.nodeId == selectedID)
                    }
                }
                if !hasOnlineNode {
                    emptyNodesHint(hasOfflineNodes: true)
                }
            }
        }
    }

    private func cloudNodeRow(_ node: CloudNodeDTO, isSelected: Bool) -> some View {
        Button {
            Task {
                await appState.selectCloudNode(nodeId: node.nodeId)
                latestProbe = appState.remoteProbe
            }
        } label: {
            HStack(spacing: 10) {
                Circle()
                    .fill(node.online ? Color.green : Color.secondary.opacity(0.6))
                    .frame(width: 9, height: 9)

                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 6) {
                        Text(node.label)
                            .font(.subheadline.weight(.medium))
                            .foregroundStyle(.primary)
                        if !node.hostname.isEmpty && node.hostname != node.label {
                            Text(node.hostname)
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                        }
                        Text(node.online ? "在线" : "离线")
                            .font(.caption2)
                            .padding(.horizontal, 6)
                            .padding(.vertical, 1)
                            .background(Capsule().fill((node.online ? Color.green : Color.secondary).opacity(0.15)))
                            .foregroundStyle(node.online ? .green : .secondary)
                    }

                    HStack(spacing: 10) {
                        Text(node.swConnected ? "SW 已连接" : "SW 待连接")
                            .font(.caption)
                            .foregroundStyle(node.swConnected ? .green : .orange)
                        Text("运行 \(node.runningJobs) / 排队 \(node.queuedJobs)")
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(.secondary)
                        if !node.appVersion.isEmpty {
                            Text("v\(node.appVersion)")
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                        }
                    }
                }

                Spacer()

                if isSelected {
                    Image(systemName: "checkmark.circle.fill")
                        .foregroundStyle(.green)
                        .font(.system(size: 16))
                }
            }
            .padding(10)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(
                RoundedRectangle(cornerRadius: 8)
                    .fill(Color(nsColor: .controlBackgroundColor))
                    .overlay(
                        RoundedRectangle(cornerRadius: 8)
                            .strokeBorder(
                                isSelected ? Color.green.opacity(0.55) : Color.secondary.opacity(0.2),
                                lineWidth: isSelected ? 1.5 : 1
                            )
                    )
            )
        }
        .buttonStyle(.plain)
        .disabled(appState.isTestingRemote)
    }

    private func emptyNodesHint(hasOfflineNodes: Bool) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(hasOfflineNodes ? "当前没有在线的 Windows 节点" : "尚未发现同账号的 Windows 建模节点")
                .font(.caption.weight(.semibold))
                .foregroundStyle(.orange)
            Text("请在 Windows 端打开 SW Studio 登录同一 Casdoor 账号并开启共享，或在建模服务器运行 SWModelingServer --relay-login 后点击刷新节点。")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 8)
                .fill(Color.orange.opacity(0.08))
                .overlay(
                    RoundedRectangle(cornerRadius: 8)
                        .strokeBorder(Color.orange.opacity(0.25))
                )
        )
    }

    private func copyPendingLoginURL() {
        let raw = appState.pendingLoginAuthURL.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.isEmpty else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(raw, forType: .string)
        copiedLoginURL = true
    }

    // MARK: - Direct LAN Pairing Tab

    private var directPairingTabContent: some View {
        VStack(alignment: .leading, spacing: 14) {
            VStack(alignment: .leading, spacing: 8) {
                Text("配对载荷")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.secondary)

                TextEditor(text: $pairingText)
                    .font(.system(size: 12, design: .monospaced))
                    .frame(height: 82)
                    .padding(4)
                    .background(RoundedRectangle(cornerRadius: 6).fill(Color(nsColor: .textBackgroundColor)))
                    .overlay(RoundedRectangle(cornerRadius: 6).strokeBorder(Color.secondary.opacity(0.25)))

                if let validationError {
                    Text(validationError)
                        .font(.caption)
                        .foregroundStyle(.red)
                }

                HStack(spacing: 8) {
                    Button("解析并配对") {
                        performPair()
                    }
                    .buttonStyle(.borderedProminent)
                    .disabled(appState.isTestingRemote || pairingText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)

                    Button("测试当前节点") {
                        Task {
                            validationError = nil
                            await appState.refreshRemoteStatus()
                            latestProbe = appState.remoteProbe
                        }
                    }
                    .buttonStyle(.bordered)
                    .disabled(appState.isTestingRemote || !appState.isDirectRemoteConfigured)

                    if appState.isTestingRemote {
                        ProgressView()
                            .controlSize(.small)
                    }
                }
            }

            currentNodeCard

            if let probe = latestProbe ?? appState.remoteProbe {
                probeResultCard(probe)
            }
        }
    }

    private var currentNodeCard: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("当前已配置地址")
                .font(.caption.weight(.semibold))
                .foregroundStyle(.secondary)
            HStack {
                Text(appState.config.swRemoteUrl.isEmpty ? "尚未配置" : appState.config.swRemoteUrl)
                    .font(.system(size: 12, design: .monospaced))
                    .textSelection(.enabled)
                Spacer()
                Text(appState.config.swRemoteToken.isEmpty ? "无 Token" : "已配置 Token")
                    .font(.caption2)
                    .foregroundStyle(appState.config.swRemoteToken.isEmpty ? Color.secondary : Color.green)
            }
        }
        .padding(12)
        .background(
            RoundedRectangle(cornerRadius: 8)
                .fill(Color(nsColor: .controlBackgroundColor))
        )
    }

    @ViewBuilder
    private func probeResultCard(_ probe: RemoteProbeResponse) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Circle()
                    .fill(probe.ok ? (probe.health?.swConnected == true ? Color.green : Color.orange) : Color.red)
                    .frame(width: 9, height: 9)
                Text(probe.ok ? "节点可达" : "连接失败")
                    .font(.subheadline.weight(.semibold))
                Spacer()
                if let latency = probe.latencyMs {
                    Text(String(format: "延迟 %.0f ms", latency))
                        .font(.caption.monospacedDigit())
                        .foregroundStyle(.secondary)
                }
            }

            if !probe.error.isEmpty {
                Text(probe.error)
                    .font(.caption)
                    .foregroundStyle(.red)
                    .textSelection(.enabled)
            }

            if let health = probe.health {
                VStack(alignment: .leading, spacing: 4) {
                    Text("主机：\(health.hostname.isEmpty ? "-" : health.hostname)  |  版本：\(health.appVersion.isEmpty ? "-" : health.appVersion)  |  协议：\(health.protocolVersion.isEmpty ? "-" : health.protocolVersion)")
                        .font(.caption)
                    Text("SolidWorks：\(health.swConnected ? "已连接" : "未连接")  \(health.swMessage)")
                        .font(.caption)
                        .foregroundStyle(health.swConnected ? Color.green : Color.orange)
                    Text("任务队列：运行中 \(health.runningJobs) / 排队中 \(health.queuedJobs)")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                if let caps = health.capabilities {
                    HStack(spacing: 8) {
                        CapabilityBadge(label: "STL 预览", enabled: caps.stlPreview)
                        CapabilityBadge(label: "DWG 解析", enabled: caps.dwgIngest)
                        CapabilityBadge(label: "中继就绪", enabled: caps.relayReady)
                        Text("并发上限 \(caps.parallelMax)")
                            .font(.caption2.monospacedDigit())
                            .padding(.horizontal, 8)
                            .padding(.vertical, 3)
                            .background(Capsule().fill(Color.secondary.opacity(0.14)))
                    }
                }
            }
        }
        .padding(12)
        .background(
            RoundedRectangle(cornerRadius: 8)
                .fill(Color(nsColor: .controlBackgroundColor))
                .overlay(
                    RoundedRectangle(cornerRadius: 8)
                        .strokeBorder(Color.secondary.opacity(0.2))
                )
        )
    }

    private func performPair() {
        validationError = nil
        do {
            _ = try PairingParser.parse(pairingText)
        } catch {
            validationError = error.localizedDescription
            return
        }
        let payload = pairingText
        Task {
            if let response = await appState.pairRemote(payload: payload) {
                latestProbe = response
            }
        }
    }
}

private struct CapabilityBadge: View {
    let label: String
    let enabled: Bool

    var body: some View {
        HStack(spacing: 4) {
            Image(systemName: enabled ? "checkmark.circle.fill" : "minus.circle")
                .font(.system(size: 10))
            Text(label)
                .font(.caption2.weight(.medium))
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 3)
        .background(Capsule().fill((enabled ? Color.green : Color.secondary).opacity(0.16)))
        .foregroundStyle(enabled ? .green : .secondary)
    }
}
