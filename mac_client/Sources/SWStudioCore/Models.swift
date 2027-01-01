import Foundation

// MARK: - Enums

public enum OutputLayout: String, Codable, CaseIterable, Identifiable, Sendable {
    case perFileFolder = "per_file_folder"
    case flatAlongside = "flat_alongside"

    public var id: String { rawValue }

    public var displayName: String {
        switch self {
        case .perFileFolder: return "去后缀同名文件夹"
        case .flatAlongside: return "同级平铺"
        }
    }

    public var detail: String {
        switch self {
        case .perFileFolder: return "在图纸同级创建去后缀同名目录，集中存放输出与预览文件"
        case .flatAlongside: return "与原蓝图文件并排输出到同一目录，适合单层目录管理"
        }
    }
}

public enum RepairMode: String, Codable, Sendable {
    case rebuild3D = "rebuild_3d"
    case reannotate2D = "reannotate_2d"
}

public struct AIEngineOption: Identifiable, Hashable, Sendable {
    public let id: String
    public let displayName: String
    public let subtitle: String

    public init(id: String, displayName: String, subtitle: String) {
        self.id = id
        self.displayName = displayName
        self.subtitle = subtitle
    }

    public static let all: [AIEngineOption] = [
        AIEngineOption(
            id: "antigravity_cli",
            displayName: "Antigravity CLI",
            subtitle: "订阅套餐自动并发"
        ),
        AIEngineOption(
            id: "codex_cli",
            displayName: "Codex CLI",
            subtitle: "ChatGPT 订阅自动并发"
        ),
        AIEngineOption(
            id: "gemini_api",
            displayName: "Gemini API",
            subtitle: "Google AI Studio API Key"
        ),
        AIEngineOption(
            id: "openai_api",
            displayName: "OpenAI 兼容 API",
            subtitle: "官方 / 中转 / 本地服务"
        )
    ]
}

// MARK: - Handshake & Local Health

public struct ReadyHandshake: Codable, Equatable, Sendable {
    public let port: Int
    public let token: String
    public let pid: Int

    public init(port: Int, token: String, pid: Int) {
        self.port = port
        self.token = token
        self.pid = pid
    }
}

public struct LocalHealthDTO: Codable, Equatable, Sendable {
    public let ok: Bool
    public let appVersion: String
    public let pythonVersion: String
    public let agyCliPath: String
    public let codexCliPath: String
    public let activeJobs: Int

    enum CodingKeys: String, CodingKey {
        case ok
        case appVersion = "app_version"
        case pythonVersion = "python_version"
        case agyCliPath = "agy_cli_path"
        case codexCliPath = "codex_cli_path"
        case activeJobs = "active_jobs"
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        appVersion = try c.decodeIfPresent(String.self, forKey: .appVersion) ?? ""
        pythonVersion = try c.decodeIfPresent(String.self, forKey: .pythonVersion) ?? ""
        agyCliPath = try c.decodeIfPresent(String.self, forKey: .agyCliPath) ?? ""
        codexCliPath = try c.decodeIfPresent(String.self, forKey: .codexCliPath) ?? ""
        activeJobs = try c.decodeIfPresent(Int.self, forKey: .activeJobs) ?? 0
    }
}

// MARK: - Bridge Config

public struct BridgeConfigDTO: Codable, Equatable, Sendable {
    public var swRemoteUrl: String
    public var swRemoteToken: String
    public var swRemoteTimeoutSec: Int
    public var outputLayout: String
    public var exportSldprt: Bool
    public var exportStep: Bool
    public var exportSlddrw: Bool
    public var exportPdf: Bool
    public var exportDwg: Bool
    public var aiEngine: String
    public var model: String
    public var geminiApiKey: String
    public var openaiApiKey: String
    public var openaiBaseUrl: String
    public var agyCliPath: String
    public var codexCliPath: String
    public var autoQaAfterSw: Bool

    enum CodingKeys: String, CodingKey {
        case swRemoteUrl = "sw_remote_url"
        case swRemoteToken = "sw_remote_token"
        case swRemoteTimeoutSec = "sw_remote_timeout_sec"
        case outputLayout = "output_layout"
        case exportSldprt = "export_sldprt"
        case exportStep = "export_step"
        case exportSlddrw = "export_slddrw"
        case exportPdf = "export_pdf"
        case exportDwg = "export_dwg"
        case aiEngine = "ai_engine"
        case model
        case geminiApiKey = "gemini_api_key"
        case openaiApiKey = "openai_api_key"
        case openaiBaseUrl = "openai_base_url"
        case agyCliPath = "agy_cli_path"
        case codexCliPath = "codex_cli_path"
        case autoQaAfterSw = "auto_qa_after_sw"
    }

    public init(
        swRemoteUrl: String = "",
        swRemoteToken: String = "",
        swRemoteTimeoutSec: Int = 600,
        outputLayout: String = OutputLayout.perFileFolder.rawValue,
        exportSldprt: Bool = true,
        exportStep: Bool = true,
        exportSlddrw: Bool = true,
        exportPdf: Bool = true,
        exportDwg: Bool = false,
        aiEngine: String = "antigravity_cli",
        model: String = "auto",
        geminiApiKey: String = "",
        openaiApiKey: String = "",
        openaiBaseUrl: String = "",
        agyCliPath: String = "",
        codexCliPath: String = "",
        autoQaAfterSw: Bool = true
    ) {
        self.swRemoteUrl = swRemoteUrl
        self.swRemoteToken = swRemoteToken
        self.swRemoteTimeoutSec = swRemoteTimeoutSec
        self.outputLayout = outputLayout
        self.exportSldprt = exportSldprt
        self.exportStep = exportStep
        self.exportSlddrw = exportSlddrw
        self.exportPdf = exportPdf
        self.exportDwg = exportDwg
        self.aiEngine = aiEngine
        self.model = model
        self.geminiApiKey = geminiApiKey
        self.openaiApiKey = openaiApiKey
        self.openaiBaseUrl = openaiBaseUrl
        self.agyCliPath = agyCliPath
        self.codexCliPath = codexCliPath
        self.autoQaAfterSw = autoQaAfterSw
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        swRemoteUrl = try c.decodeIfPresent(String.self, forKey: .swRemoteUrl) ?? ""
        swRemoteToken = try c.decodeIfPresent(String.self, forKey: .swRemoteToken) ?? ""
        swRemoteTimeoutSec = try c.decodeIfPresent(Int.self, forKey: .swRemoteTimeoutSec) ?? 600
        outputLayout = try c.decodeIfPresent(String.self, forKey: .outputLayout) ?? OutputLayout.perFileFolder.rawValue
        exportSldprt = try c.decodeIfPresent(Bool.self, forKey: .exportSldprt) ?? true
        exportStep = try c.decodeIfPresent(Bool.self, forKey: .exportStep) ?? true
        exportSlddrw = try c.decodeIfPresent(Bool.self, forKey: .exportSlddrw) ?? true
        exportPdf = try c.decodeIfPresent(Bool.self, forKey: .exportPdf) ?? true
        exportDwg = try c.decodeIfPresent(Bool.self, forKey: .exportDwg) ?? false
        aiEngine = try c.decodeIfPresent(String.self, forKey: .aiEngine) ?? "antigravity_cli"
        model = try c.decodeIfPresent(String.self, forKey: .model) ?? "auto"
        geminiApiKey = try c.decodeIfPresent(String.self, forKey: .geminiApiKey) ?? ""
        openaiApiKey = try c.decodeIfPresent(String.self, forKey: .openaiApiKey) ?? ""
        openaiBaseUrl = try c.decodeIfPresent(String.self, forKey: .openaiBaseUrl) ?? ""
        agyCliPath = try c.decodeIfPresent(String.self, forKey: .agyCliPath) ?? ""
        codexCliPath = try c.decodeIfPresent(String.self, forKey: .codexCliPath) ?? ""
        autoQaAfterSw = try c.decodeIfPresent(Bool.self, forKey: .autoQaAfterSw) ?? true
    }
}

// MARK: - Remote SW Node

public struct RemoteCapabilitiesDTO: Codable, Equatable, Sendable {
    public let stlPreview: Bool
    public let dwgIngest: Bool
    public let parallelMax: Int
    public let relayReady: Bool

    enum CodingKeys: String, CodingKey {
        case stlPreview = "stl_preview"
        case dwgIngest = "dwg_ingest"
        case parallelMax = "parallel_max"
        case relayReady = "relay_ready"
    }

    public init(
        stlPreview: Bool = false,
        dwgIngest: Bool = false,
        parallelMax: Int = 1,
        relayReady: Bool = false
    ) {
        self.stlPreview = stlPreview
        self.dwgIngest = dwgIngest
        self.parallelMax = parallelMax
        self.relayReady = relayReady
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        stlPreview = try c.decodeIfPresent(Bool.self, forKey: .stlPreview) ?? false
        dwgIngest = try c.decodeIfPresent(Bool.self, forKey: .dwgIngest) ?? false
        parallelMax = try c.decodeIfPresent(Int.self, forKey: .parallelMax) ?? 1
        relayReady = try c.decodeIfPresent(Bool.self, forKey: .relayReady) ?? false
    }
}

public struct RemoteHealthDTO: Codable, Equatable, Sendable {
    public let ok: Bool
    public let appVersion: String
    public let protocolVersion: String
    public let serverMode: String
    public let swConnected: Bool
    public let swMessage: String
    public let busy: Bool
    public let parallel: Bool
    public let queuedJobs: Int
    public let runningJobs: Int
    public let hostname: String
    public let capabilities: RemoteCapabilitiesDTO?

    enum CodingKeys: String, CodingKey {
        case ok
        case appVersion = "app_version"
        case protocolVersion = "protocol_version"
        case serverMode = "server_mode"
        case swConnected = "sw_connected"
        case swMessage = "sw_message"
        case busy
        case parallel
        case queuedJobs = "queued_jobs"
        case runningJobs = "running_jobs"
        case hostname
        case capabilities
    }

    public init(
        ok: Bool = false,
        appVersion: String = "",
        protocolVersion: String = "",
        serverMode: String = "",
        swConnected: Bool = false,
        swMessage: String = "",
        busy: Bool = false,
        parallel: Bool = false,
        queuedJobs: Int = 0,
        runningJobs: Int = 0,
        hostname: String = "",
        capabilities: RemoteCapabilitiesDTO? = nil
    ) {
        self.ok = ok
        self.appVersion = appVersion
        self.protocolVersion = protocolVersion
        self.serverMode = serverMode
        self.swConnected = swConnected
        self.swMessage = swMessage
        self.busy = busy
        self.parallel = parallel
        self.queuedJobs = queuedJobs
        self.runningJobs = runningJobs
        self.hostname = hostname
        self.capabilities = capabilities
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        appVersion = try c.decodeIfPresent(String.self, forKey: .appVersion) ?? ""
        protocolVersion = try c.decodeIfPresent(String.self, forKey: .protocolVersion) ?? ""
        serverMode = try c.decodeIfPresent(String.self, forKey: .serverMode) ?? ""
        swConnected = try c.decodeIfPresent(Bool.self, forKey: .swConnected) ?? false
        swMessage = try c.decodeIfPresent(String.self, forKey: .swMessage) ?? ""
        busy = try c.decodeIfPresent(Bool.self, forKey: .busy) ?? false
        parallel = try c.decodeIfPresent(Bool.self, forKey: .parallel) ?? false
        queuedJobs = try c.decodeIfPresent(Int.self, forKey: .queuedJobs) ?? 0
        runningJobs = try c.decodeIfPresent(Int.self, forKey: .runningJobs) ?? 0
        hostname = try c.decodeIfPresent(String.self, forKey: .hostname) ?? ""
        capabilities = try c.decodeIfPresent(RemoteCapabilitiesDTO.self, forKey: .capabilities)
    }
}

public struct RemoteProbeResponse: Codable, Equatable, Sendable {
    public let ok: Bool
    public let url: String
    public let latencyMs: Double?
    public let health: RemoteHealthDTO?
    public let error: String

    enum CodingKeys: String, CodingKey {
        case ok
        case url
        case latencyMs = "latency_ms"
        case health
        case error
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        url = try c.decodeIfPresent(String.self, forKey: .url) ?? ""
        latencyMs = try c.decodeIfPresent(Double.self, forKey: .latencyMs)
        health = try c.decodeIfPresent(RemoteHealthDTO.self, forKey: .health)
        error = try c.decodeIfPresent(String.self, forKey: .error) ?? ""
    }
}

// MARK: - QA & Tasks

public struct QAIssueDTO: Codable, Equatable, Identifiable, Sendable {
    public var id: String { "\(severity)|\(category)|\(description)|\(suggestedFix)" }
    public let severity: String
    public let category: String
    public let description: String
    public let suggestedFix: String

    enum CodingKeys: String, CodingKey {
        case severity
        case category
        case description
        case suggestedFix = "suggested_fix"
    }

    public init(
        severity: String = "info",
        category: String = "",
        description: String = "",
        suggestedFix: String = ""
    ) {
        self.severity = severity
        self.category = category
        self.description = description
        self.suggestedFix = suggestedFix
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        severity = try c.decodeIfPresent(String.self, forKey: .severity) ?? "info"
        category = try c.decodeIfPresent(String.self, forKey: .category) ?? ""
        description = try c.decodeIfPresent(String.self, forKey: .description) ?? ""
        suggestedFix = try c.decodeIfPresent(String.self, forKey: .suggestedFix) ?? ""
    }
}

public struct TaskItem: Codable, Equatable, Identifiable, Sendable {
    public let id: String
    public let sourcePath: String
    public let filename: String
    public let drawingNumber: String
    public let partName: String
    public let material: String
    public let sourceKind: String
    public let status: String
    public let freshness: String
    public let rotationDeg: Int
    public let isNonPart: Bool
    public let outputLayout: String
    public let outputDir: String
    public let sidecarPath: String
    public let previewBlueprintPath: String
    public let preview3DPath: String
    public let preview3DBackPath: String
    public let previewDrwPath: String
    public let stlPreviewPath: String
    public let pdfPath: String
    public let partPath: String
    public let stepPath: String
    public let drawingPath: String
    public let dwgPath: String
    public let theoreticalMassKg: Double?
    public let calculatedMassKg: Double?
    public let massDiffPct: Double?
    public let warnings: [String]
    public let specJson: String
    public let customScript: String
    public let qaStatus: String
    public let qaScore: Int?
    public let qa3DScore: Int?
    public let qa2DScore: Int?
    public let qaSummary: String
    public let qaIssues: [QAIssueDTO]
    public let notes: String
    public let updatedAt: String

    enum CodingKeys: String, CodingKey {
        case id
        case sourcePath = "source_path"
        case filename
        case drawingNumber = "drawing_number"
        case partName = "part_name"
        case material
        case sourceKind = "source_kind"
        case status
        case freshness
        case rotationDeg = "rotation_deg"
        case isNonPart = "is_non_part"
        case outputLayout = "output_layout"
        case outputDir = "output_dir"
        case sidecarPath = "sidecar_path"
        case previewBlueprintPath = "preview_blueprint_path"
        case preview3DPath = "preview_3d_path"
        case preview3DBackPath = "preview_3d_back_path"
        case previewDrwPath = "preview_drw_path"
        case stlPreviewPath = "stl_preview_path"
        case pdfPath = "pdf_path"
        case partPath = "part_path"
        case stepPath = "step_path"
        case drawingPath = "drawing_path"
        case dwgPath = "dwg_path"
        case theoreticalMassKg = "theoretical_mass_kg"
        case calculatedMassKg = "calculated_mass_kg"
        case massDiffPct = "mass_diff_pct"
        case warnings
        case specJson = "spec_json"
        case customScript = "custom_script"
        case qaStatus = "qa_status"
        case qaScore = "qa_score"
        case qa3DScore = "qa_3d_score"
        case qa2DScore = "qa_2d_score"
        case qaSummary = "qa_summary"
        case qaIssues = "qa_issues"
        case notes
        case updatedAt = "updated_at"
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        sourcePath = try c.decodeIfPresent(String.self, forKey: .sourcePath) ?? ""
        id = try c.decodeIfPresent(String.self, forKey: .id) ?? sourcePath
        filename = try c.decodeIfPresent(String.self, forKey: .filename) ?? URL(fileURLWithPath: sourcePath).lastPathComponent
        drawingNumber = try c.decodeIfPresent(String.self, forKey: .drawingNumber) ?? ""
        partName = try c.decodeIfPresent(String.self, forKey: .partName) ?? ""
        material = try c.decodeIfPresent(String.self, forKey: .material) ?? ""
        sourceKind = try c.decodeIfPresent(String.self, forKey: .sourceKind) ?? ""
        status = try c.decodeIfPresent(String.self, forKey: .status) ?? "pending"
        freshness = try c.decodeIfPresent(String.self, forKey: .freshness) ?? ""
        rotationDeg = try c.decodeIfPresent(Int.self, forKey: .rotationDeg) ?? 0
        isNonPart = try c.decodeIfPresent(Bool.self, forKey: .isNonPart) ?? false
        outputLayout = try c.decodeIfPresent(String.self, forKey: .outputLayout) ?? OutputLayout.perFileFolder.rawValue
        outputDir = try c.decodeIfPresent(String.self, forKey: .outputDir) ?? ""
        sidecarPath = try c.decodeIfPresent(String.self, forKey: .sidecarPath) ?? ""
        previewBlueprintPath = try c.decodeIfPresent(String.self, forKey: .previewBlueprintPath) ?? ""
        preview3DPath = try c.decodeIfPresent(String.self, forKey: .preview3DPath) ?? ""
        preview3DBackPath = try c.decodeIfPresent(String.self, forKey: .preview3DBackPath) ?? ""
        previewDrwPath = try c.decodeIfPresent(String.self, forKey: .previewDrwPath) ?? ""
        stlPreviewPath = try c.decodeIfPresent(String.self, forKey: .stlPreviewPath) ?? ""
        pdfPath = try c.decodeIfPresent(String.self, forKey: .pdfPath) ?? ""
        partPath = try c.decodeIfPresent(String.self, forKey: .partPath) ?? ""
        stepPath = try c.decodeIfPresent(String.self, forKey: .stepPath) ?? ""
        drawingPath = try c.decodeIfPresent(String.self, forKey: .drawingPath) ?? ""
        dwgPath = try c.decodeIfPresent(String.self, forKey: .dwgPath) ?? ""
        theoreticalMassKg = try c.decodeIfPresent(Double.self, forKey: .theoreticalMassKg)
        calculatedMassKg = try c.decodeIfPresent(Double.self, forKey: .calculatedMassKg)
        massDiffPct = try c.decodeIfPresent(Double.self, forKey: .massDiffPct)
        warnings = try c.decodeIfPresent([String].self, forKey: .warnings) ?? []
        specJson = try c.decodeIfPresent(String.self, forKey: .specJson) ?? ""
        customScript = try c.decodeIfPresent(String.self, forKey: .customScript) ?? ""
        qaStatus = try c.decodeIfPresent(String.self, forKey: .qaStatus) ?? ""
        qaScore = try c.decodeIfPresent(Int.self, forKey: .qaScore)
        qa3DScore = try c.decodeIfPresent(Int.self, forKey: .qa3DScore)
        qa2DScore = try c.decodeIfPresent(Int.self, forKey: .qa2DScore)
        qaSummary = try c.decodeIfPresent(String.self, forKey: .qaSummary) ?? ""
        qaIssues = try c.decodeIfPresent([QAIssueDTO].self, forKey: .qaIssues) ?? []
        notes = try c.decodeIfPresent(String.self, forKey: .notes) ?? ""
        updatedAt = try c.decodeIfPresent(String.self, forKey: .updatedAt) ?? ""
    }

    public var displayTitle: String {
        if !partName.isEmpty {
            return partName
        }
        return filename
    }

    public var effectiveBlueprintPath: String {
        previewBlueprintPath.isEmpty ? sourcePath : previewBlueprintPath
    }

    public var has3DPreview: Bool {
        !stlPreviewPath.isEmpty || !preview3DPath.isEmpty
    }

    public var has2DPreview: Bool {
        !pdfPath.isEmpty || !previewDrwPath.isEmpty
    }

    public var hasAnyArtifact: Bool {
        !partPath.isEmpty || !stepPath.isEmpty || !drawingPath.isEmpty || !pdfPath.isEmpty || !dwgPath.isEmpty || !outputDir.isEmpty
    }
}

public struct WorkspaceScanResponse: Codable, Equatable, Sendable {
    public let tasks: [TaskItem]
}

public struct TaskMutationResponse: Codable, Equatable, Sendable {
    public let ok: Bool
    public let task: TaskItem?
    public let theoreticalMassKg: Double?
    public let warnings: [String]

    enum CodingKeys: String, CodingKey {
        case ok
        case task
        case theoreticalMassKg = "theoretical_mass_kg"
        case warnings
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        task = try c.decodeIfPresent(TaskItem.self, forKey: .task)
        theoreticalMassKg = try c.decodeIfPresent(Double.self, forKey: .theoreticalMassKg)
        warnings = try c.decodeIfPresent([String].self, forKey: .warnings) ?? []
    }
}

// MARK: - Async Jobs

public struct JobEnqueueResponse: Codable, Equatable, Sendable {
    public let jobId: String

    enum CodingKeys: String, CodingKey {
        case jobId = "job_id"
    }
}

public struct JobCancelResponse: Codable, Equatable, Sendable {
    public let jobId: String
    public let status: String

    enum CodingKeys: String, CodingKey {
        case jobId = "job_id"
        case status
    }
}

public struct JobStatusDTO: Codable, Equatable, Sendable {
    public let jobId: String
    public let kind: String
    public let sourcePath: String
    public let status: String
    public let logs: [String]
    public let nextLogOffset: Int
    public let error: String
    public let task: TaskItem?

    enum CodingKeys: String, CodingKey {
        case jobId = "job_id"
        case kind
        case sourcePath = "source_path"
        case status
        case logs
        case nextLogOffset = "next_log_offset"
        case error
        case task
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        jobId = try c.decodeIfPresent(String.self, forKey: .jobId) ?? ""
        kind = try c.decodeIfPresent(String.self, forKey: .kind) ?? ""
        sourcePath = try c.decodeIfPresent(String.self, forKey: .sourcePath) ?? ""
        status = try c.decodeIfPresent(String.self, forKey: .status) ?? "running"
        logs = try c.decodeIfPresent([String].self, forKey: .logs) ?? []
        nextLogOffset = try c.decodeIfPresent(Int.self, forKey: .nextLogOffset) ?? 0
        error = try c.decodeIfPresent(String.self, forKey: .error) ?? ""
        task = try c.decodeIfPresent(TaskItem.self, forKey: .task)
    }

    public var isTerminal: Bool {
        switch status.lowercased() {
        case "completed", "done", "succeeded", "failed", "error", "cancelled", "canceled":
            return true
        default:
            return false
        }
    }
}

// MARK: - Request Payloads

struct RemotePairRequest: Codable {
    let pairing: String
}

struct RemoteTestRequest: Codable {
    let url: String?
    let token: String?
}

struct WorkspaceScanRequest: Codable {
    let paths: [String]
    let recursive: Bool
}

struct TaskRotateRequest: Codable {
    let sourcePath: String
    let deltaDeg: Int

    enum CodingKeys: String, CodingKey {
        case sourcePath = "source_path"
        case deltaDeg = "delta_deg"
    }
}

struct TaskSpecRequest: Codable {
    let sourcePath: String
    let specJson: String
    let customScript: String
    let notes: String

    enum CodingKeys: String, CodingKey {
        case sourcePath = "source_path"
        case specJson = "spec_json"
        case customScript = "custom_script"
        case notes
    }
}

struct TaskAnalyzeRequest: Codable {
    let sourcePath: String
    let repairFeedback: String

    enum CodingKeys: String, CodingKey {
        case sourcePath = "source_path"
        case repairFeedback = "repair_feedback"
    }
}

struct TaskBuildRequest: Codable {
    let sourcePath: String
    let repairMode: String

    enum CodingKeys: String, CodingKey {
        case sourcePath = "source_path"
        case repairMode = "repair_mode"
    }
}

struct TaskQARequest: Codable {
    let sourcePath: String

    enum CodingKeys: String, CodingKey {
        case sourcePath = "source_path"
    }
}
