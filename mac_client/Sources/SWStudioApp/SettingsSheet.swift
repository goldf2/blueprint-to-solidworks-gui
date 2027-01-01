import SWStudioCore
import SwiftUI

struct SettingsSheet: View {
    @EnvironmentObject private var appState: AppState
    @Environment(\.dismiss) private var dismiss

    @State private var draft: BridgeConfigDTO = BridgeConfigDTO()
    @State private var useAutoModel: Bool = true
    @State private var customModelText: String = ""

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text("工作台设置")
                    .font(.title3.weight(.semibold))
                Spacer()
                Button("取消") { dismiss() }
                    .keyboardShortcut(.cancelAction)
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 14)

            Divider()

            Form {
                Section("输出目录布局（就地输出）") {
                    Picker("布局模式", selection: $draft.outputLayout) {
                        ForEach(OutputLayout.allCases) { layout in
                            Text(layout.displayName).tag(layout.rawValue)
                        }
                    }
                    .pickerStyle(.radioGroup)

                    if let layout = OutputLayout(rawValue: draft.outputLayout) {
                        Text(layout.detail)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }

                Section("SolidWorks 导出格式") {
                    Toggle("导出 SLDPRT 零件模型", isOn: $draft.exportSldprt)
                    Toggle("导出 STEP 通用三维格式", isOn: $draft.exportStep)
                    Toggle("导出 SLDDRW 工程图", isOn: $draft.exportSlddrw)
                    Toggle("导出 PDF 工程图预览", isOn: $draft.exportPdf)
                    Toggle("导出 DWG 二维图纸", isOn: $draft.exportDwg)
                    Toggle("建模完成后自动执行 AI 质检", isOn: $draft.autoQaAfterSw)
                }

                Section("AI 引擎与模型路由") {
                    Picker("推理引擎", selection: $draft.aiEngine) {
                        ForEach(AIEngineOption.all) { engine in
                            Text("\(engine.displayName) - \(engine.subtitle)")
                                .tag(engine.id)
                        }
                    }

                    Toggle("使用自动模型路由 (auto，按图纸复杂度分级)", isOn: $useAutoModel)
                    if !useAutoModel {
                        TextField("手动指定模型名称", text: $customModelText)
                            .textFieldStyle(.roundedBorder)
                    }

                    if draft.aiEngine == "gemini_api" {
                        SecureField("Gemini API Key", text: $draft.geminiApiKey)
                    } else if draft.aiEngine == "openai_api" {
                        SecureField("OpenAI API Key", text: $draft.openaiApiKey)
                        TextField("OpenAI Base URL（可选）", text: $draft.openaiBaseUrl)
                    } else if draft.aiEngine == "antigravity_cli" {
                        TextField("agy CLI 路径（留空自动发现）", text: $draft.agyCliPath)
                    } else if draft.aiEngine == "codex_cli" {
                        TextField("codex CLI 路径（留空自动发现）", text: $draft.codexCliPath)
                    }
                }

                Section("远程调用超时") {
                    Stepper(
                        "远程 SW 超时：\(draft.swRemoteTimeoutSec) 秒",
                        value: $draft.swRemoteTimeoutSec,
                        in: 60...3600,
                        step: 60
                    )
                }
            }
            .formStyle(.grouped)

            Divider()

            HStack {
                if let health = appState.localHealth {
                    Text("桥接 v\(health.appVersion)  |  Python \(health.pythonVersion)")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button("取消") { dismiss() }
                Button("保存") {
                    var updated = draft
                    let trimmedModel = customModelText.trimmingCharacters(in: .whitespacesAndNewlines)
                    updated.model = (useAutoModel || trimmedModel.isEmpty) ? "auto" : trimmedModel
                    Task {
                        if await appState.saveConfig(updated) {
                            dismiss()
                        }
                    }
                }
                .buttonStyle(.borderedProminent)
                .keyboardShortcut(.defaultAction)
                .disabled(appState.isSavingConfig)
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 12)
        }
        .frame(width: 560, height: 610)
        .onAppear {
            draft = appState.config
            let modelLower = draft.model.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            if modelLower.isEmpty || modelLower == "auto" {
                useAutoModel = true
                customModelText = ""
            } else {
                useAutoModel = false
                customModelText = draft.model
            }
        }
    }
}
