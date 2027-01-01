import SWStudioCore
import SwiftUI

struct RemoteNodeSheet: View {
    @EnvironmentObject private var appState: AppState
    @Environment(\.dismiss) private var dismiss

    @State private var pairingText: String = ""
    @State private var validationError: String?
    @State private var latestProbe: RemoteProbeResponse?

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("远程 SolidWorks 建模节点")
                        .font(.title3.weight(.semibold))
                    Text("粘贴 Windows 建模端生成的配对 JSON 或 bp2sw://remote?... 链接")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button("关闭") { dismiss() }
                    .keyboardShortcut(.cancelAction)
            }

            Divider()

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
                    .disabled(appState.isTestingRemote || !appState.isRemoteConfigured)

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

            Spacer(minLength: 0)
        }
        .padding(20)
        .frame(width: 540, height: 470)
        .onAppear {
            latestProbe = appState.remoteProbe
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
