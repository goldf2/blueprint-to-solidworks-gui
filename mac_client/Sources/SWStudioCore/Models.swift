import Foundation

// MARK: - Enums

public enum OutputLayout: String, Codable, CaseIterable, Identifiable, Sendable {
    case sidecar = "sidecar"
    case centralized = "centralized"

    public var id: String { rawValue }

    public var displayName: String {
        switch self {
        case .sidecar: return "原图同名子文件夹 (sidecar)"
        case .centralized: return "集中输出目录"
        }
    }

    public var detail: String {
        switch self {
        case .sidecar: return "在原图同级创建同名伴生子文件夹，集中存放模型、图纸与预览缓存"
        case .centralized: return "模型与工程图集中输出到统一输出目录，预览与元信息随原图保留"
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
    public var swExecutionMode: String
    public var swRemoteUrl: String
    public var swRemoteToken: String
    public var swRemoteTimeoutSec: Int
    public var cloudRelayUrl: String
    public var cloudUserId: String
    public var cloudUserName: String
    public var cloudUserEmail: String
    public var cloudNodeId: String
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
    public var updateSource: String
    public var autoCheckUpdates: Bool
    public var includePrereleases: Bool
    public var ignoredUpdateVersion: String

    // Intentionally omit cloud_access_token so saving unrelated settings
    // never overwrites or clears the token stored inside the local bridge.
    enum CodingKeys: String, CodingKey {
        case swExecutionMode = "sw_execution_mode"
        case swRemoteUrl = "sw_remote_url"
        case swRemoteToken = "sw_remote_token"
        case swRemoteTimeoutSec = "sw_remote_timeout_sec"
        case cloudRelayUrl = "cloud_relay_url"
        case cloudUserId = "cloud_user_id"
        case cloudUserName = "cloud_user_name"
        case cloudUserEmail = "cloud_user_email"
        case cloudNodeId = "cloud_node_id"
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
        case updateSource = "update_source"
        case autoCheckUpdates = "auto_check_updates"
        case includePrereleases = "include_prereleases"
        case ignoredUpdateVersion = "ignored_update_version"
    }

    public init(
        swExecutionMode: String = "remote",
        swRemoteUrl: String = "",
        swRemoteToken: String = "",
        swRemoteTimeoutSec: Int = 600,
        cloudRelayUrl: String = "https://sw.oaktechz.com",
        cloudUserId: String = "",
        cloudUserName: String = "",
        cloudUserEmail: String = "",
        cloudNodeId: String = "",
        outputLayout: String = OutputLayout.sidecar.rawValue,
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
        autoQaAfterSw: Bool = true,
        updateSource: String = "auto",
        autoCheckUpdates: Bool = true,
        includePrereleases: Bool = false,
        ignoredUpdateVersion: String = ""
    ) {
        self.swExecutionMode = swExecutionMode
        self.swRemoteUrl = swRemoteUrl
        self.swRemoteToken = swRemoteToken
        self.swRemoteTimeoutSec = swRemoteTimeoutSec
        self.cloudRelayUrl = cloudRelayUrl
        self.cloudUserId = cloudUserId
        self.cloudUserName = cloudUserName
        self.cloudUserEmail = cloudUserEmail
        self.cloudNodeId = cloudNodeId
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
        self.updateSource = updateSource
        self.autoCheckUpdates = autoCheckUpdates
        self.includePrereleases = includePrereleases
        self.ignoredUpdateVersion = ignoredUpdateVersion
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        swExecutionMode = try c.decodeIfPresent(String.self, forKey: .swExecutionMode) ?? "remote"
        swRemoteUrl = try c.decodeIfPresent(String.self, forKey: .swRemoteUrl) ?? ""
        swRemoteToken = try c.decodeIfPresent(String.self, forKey: .swRemoteToken) ?? ""
        swRemoteTimeoutSec = try c.decodeIfPresent(Int.self, forKey: .swRemoteTimeoutSec) ?? 600
        cloudRelayUrl = try c.decodeIfPresent(String.self, forKey: .cloudRelayUrl) ?? "https://sw.oaktechz.com"
        cloudUserId = try c.decodeIfPresent(String.self, forKey: .cloudUserId) ?? ""
        cloudUserName = try c.decodeIfPresent(String.self, forKey: .cloudUserName) ?? ""
        cloudUserEmail = try c.decodeIfPresent(String.self, forKey: .cloudUserEmail) ?? ""
        cloudNodeId = try c.decodeIfPresent(String.self, forKey: .cloudNodeId) ?? ""
        outputLayout = try c.decodeIfPresent(String.self, forKey: .outputLayout) ?? OutputLayout.sidecar.rawValue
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
        updateSource = try c.decodeIfPresent(String.self, forKey: .updateSource) ?? "auto"
        autoCheckUpdates = try c.decodeIfPresent(Bool.self, forKey: .autoCheckUpdates) ?? true
        includePrereleases = try c.decodeIfPresent(Bool.self, forKey: .includePrereleases) ?? false
        ignoredUpdateVersion = try c.decodeIfPresent(String.self, forKey: .ignoredUpdateVersion) ?? ""
    }
}

// MARK: - Cloud Account & Relay Nodes

public struct CloudUserDTO: Codable, Equatable, Sendable {
    public let userId: String
    public let displayName: String
    public let email: String
    public let owner: String?
    public let name: String?
    public let avatar: String?

    enum CodingKeys: String, CodingKey {
        case userId = "user_id"
        case displayName = "display_name"
        case email
        case owner
        case name
        case avatar
    }

    public init(
        userId: String = "",
        displayName: String = "",
        email: String = "",
        owner: String? = nil,
        name: String? = nil,
        avatar: String? = nil
    ) {
        self.userId = userId
        self.displayName = displayName
        self.email = email
        self.owner = owner
        self.name = name
        self.avatar = avatar
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        userId = try c.decodeIfPresent(String.self, forKey: .userId) ?? ""
        displayName = try c.decodeIfPresent(String.self, forKey: .displayName) ?? ""
        email = try c.decodeIfPresent(String.self, forKey: .email) ?? ""
        owner = try c.decodeIfPresent(String.self, forKey: .owner)
        name = try c.decodeIfPresent(String.self, forKey: .name)
        avatar = try c.decodeIfPresent(String.self, forKey: .avatar)
    }
}

public struct CloudNodeDTO: Codable, Equatable, Identifiable, Sendable {
    public var id: String { nodeId }
    public let nodeId: String
    public let hostname: String
    public let displayName: String
    public let platform: String
    public let appVersion: String
    public let protocolVersion: String
    public let swConnected: Bool
    public let swMessage: String
    public let parallel: Int
    public let runningJobs: Int
    public let queuedJobs: Int
    public let online: Bool
    public let lastSeenAt: Double
    public let capabilities: RemoteCapabilitiesDTO?

    enum CodingKeys: String, CodingKey {
        case nodeId = "node_id"
        case hostname
        case displayName = "display_name"
        case platform
        case appVersion = "app_version"
        case protocolVersion = "protocol_version"
        case swConnected = "sw_connected"
        case swMessage = "sw_message"
        case parallel
        case runningJobs = "running_jobs"
        case queuedJobs = "queued_jobs"
        case online
        case lastSeenAt = "last_seen_at"
        case capabilities
    }

    public init(
        nodeId: String = "",
        hostname: String = "",
        displayName: String = "",
        platform: String = "",
        appVersion: String = "",
        protocolVersion: String = "",
        swConnected: Bool = false,
        swMessage: String = "",
        parallel: Int = 1,
        runningJobs: Int = 0,
        queuedJobs: Int = 0,
        online: Bool = false,
        lastSeenAt: Double = 0,
        capabilities: RemoteCapabilitiesDTO? = nil
    ) {
        self.nodeId = nodeId
        self.hostname = hostname
        self.displayName = displayName
        self.platform = platform
        self.appVersion = appVersion
        self.protocolVersion = protocolVersion
        self.swConnected = swConnected
        self.swMessage = swMessage
        self.parallel = parallel
        self.runningJobs = runningJobs
        self.queuedJobs = queuedJobs
        self.online = online
        self.lastSeenAt = lastSeenAt
        self.capabilities = capabilities
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        nodeId = try c.decodeIfPresent(String.self, forKey: .nodeId) ?? ""
        hostname = try c.decodeIfPresent(String.self, forKey: .hostname) ?? ""
        displayName = try c.decodeIfPresent(String.self, forKey: .displayName) ?? ""
        platform = try c.decodeIfPresent(String.self, forKey: .platform) ?? ""
        appVersion = try c.decodeIfPresent(String.self, forKey: .appVersion) ?? ""
        protocolVersion = try c.decodeIfPresent(String.self, forKey: .protocolVersion) ?? ""
        swConnected = try c.decodeIfPresent(Bool.self, forKey: .swConnected) ?? false
        swMessage = try c.decodeIfPresent(String.self, forKey: .swMessage) ?? ""
        parallel = try c.decodeIfPresent(Int.self, forKey: .parallel) ?? 1
        runningJobs = try c.decodeIfPresent(Int.self, forKey: .runningJobs) ?? 0
        queuedJobs = try c.decodeIfPresent(Int.self, forKey: .queuedJobs) ?? 0
        online = try c.decodeIfPresent(Bool.self, forKey: .online) ?? false
        lastSeenAt = try c.decodeIfPresent(Double.self, forKey: .lastSeenAt) ?? 0
        capabilities = try c.decodeIfPresent(RemoteCapabilitiesDTO.self, forKey: .capabilities)
    }

    public var label: String {
        let trimmedDisplay = displayName.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmedDisplay.isEmpty {
            return trimmedDisplay
        }
        let trimmedHost = hostname.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmedHost.isEmpty {
            return trimmedHost
        }
        return nodeId
    }
}

public struct CloudShareStatusDTO: Codable, Equatable, Sendable {
    public let running: Bool
    public let connected: Bool
    public let nodeId: String
    public let displayName: String
    public let lastError: String
    public let runningJobs: Int
    public let completedJobs: Int
    public let failedJobs: Int

    enum CodingKeys: String, CodingKey {
        case running
        case connected
        case nodeId = "node_id"
        case displayName = "display_name"
        case lastError = "last_error"
        case runningJobs = "running_jobs"
        case completedJobs = "completed_jobs"
        case failedJobs = "failed_jobs"
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        running = try c.decodeIfPresent(Bool.self, forKey: .running) ?? false
        connected = try c.decodeIfPresent(Bool.self, forKey: .connected) ?? false
        nodeId = try c.decodeIfPresent(String.self, forKey: .nodeId) ?? ""
        displayName = try c.decodeIfPresent(String.self, forKey: .displayName) ?? ""
        lastError = try c.decodeIfPresent(String.self, forKey: .lastError) ?? ""
        runningJobs = try c.decodeIfPresent(Int.self, forKey: .runningJobs) ?? 0
        completedJobs = try c.decodeIfPresent(Int.self, forKey: .completedJobs) ?? 0
        failedJobs = try c.decodeIfPresent(Int.self, forKey: .failedJobs) ?? 0
    }
}

public struct CloudStatusResponse: Codable, Equatable, Sendable {
    public let loggedIn: Bool
    public let relayUrl: String
    public let user: CloudUserDTO?
    public let selectedNodeId: String
    public let shareLocalSw: Bool
    public let shareSupported: Bool
    public let shareStatus: CloudShareStatusDTO?

    enum CodingKeys: String, CodingKey {
        case loggedIn = "logged_in"
        case relayUrl = "relay_url"
        case user
        case selectedNodeId = "selected_node_id"
        case shareLocalSw = "share_local_sw"
        case shareSupported = "share_supported"
        case shareStatus = "share_status"
    }

    public init(
        loggedIn: Bool = false,
        relayUrl: String = "https://sw.oaktechz.com",
        user: CloudUserDTO? = nil,
        selectedNodeId: String = "",
        shareLocalSw: Bool = false,
        shareSupported: Bool = false,
        shareStatus: CloudShareStatusDTO? = nil
    ) {
        self.loggedIn = loggedIn
        self.relayUrl = relayUrl
        self.user = user
        self.selectedNodeId = selectedNodeId
        self.shareLocalSw = shareLocalSw
        self.shareSupported = shareSupported
        self.shareStatus = shareStatus
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        loggedIn = try c.decodeIfPresent(Bool.self, forKey: .loggedIn) ?? false
        relayUrl = try c.decodeIfPresent(String.self, forKey: .relayUrl) ?? "https://sw.oaktechz.com"
        user = try c.decodeIfPresent(CloudUserDTO.self, forKey: .user)
        selectedNodeId = try c.decodeIfPresent(String.self, forKey: .selectedNodeId) ?? ""
        shareLocalSw = try c.decodeIfPresent(Bool.self, forKey: .shareLocalSw) ?? false
        shareSupported = try c.decodeIfPresent(Bool.self, forKey: .shareSupported) ?? false
        shareStatus = try c.decodeIfPresent(CloudShareStatusDTO.self, forKey: .shareStatus)
    }
}

public struct CloudLoginStartResponse: Codable, Equatable, Sendable {
    public let loginId: String
    public let pollSecret: String
    public let authUrl: String
    public let expiresIn: Int
    public let relayUrl: String

    enum CodingKeys: String, CodingKey {
        case loginId = "login_id"
        case pollSecret = "poll_secret"
        case authUrl = "auth_url"
        case expiresIn = "expires_in"
        case relayUrl = "relay_url"
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        loginId = try c.decodeIfPresent(String.self, forKey: .loginId) ?? ""
        pollSecret = try c.decodeIfPresent(String.self, forKey: .pollSecret) ?? ""
        authUrl = try c.decodeIfPresent(String.self, forKey: .authUrl) ?? ""
        expiresIn = try c.decodeIfPresent(Int.self, forKey: .expiresIn) ?? 300
        relayUrl = try c.decodeIfPresent(String.self, forKey: .relayUrl) ?? "https://sw.oaktechz.com"
    }
}

public struct CloudLoginPollResponse: Codable, Equatable, Sendable {
    public let status: String
    public let user: CloudUserDTO?
    public let nodes: [CloudNodeDTO]
    public let selectedNodeId: String
    public let config: BridgeConfigDTO?
    public let error: String

    enum CodingKeys: String, CodingKey {
        case status
        case user
        case nodes
        case selectedNodeId = "selected_node_id"
        case config
        case error
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        status = try c.decodeIfPresent(String.self, forKey: .status) ?? "pending"
        user = try c.decodeIfPresent(CloudUserDTO.self, forKey: .user)
        nodes = try c.decodeIfPresent([CloudNodeDTO].self, forKey: .nodes) ?? []
        selectedNodeId = try c.decodeIfPresent(String.self, forKey: .selectedNodeId) ?? ""
        config = try c.decodeIfPresent(BridgeConfigDTO.self, forKey: .config)
        error = try c.decodeIfPresent(String.self, forKey: .error) ?? ""
    }
}

public struct CloudNodesResponse: Codable, Equatable, Sendable {
    public let ok: Bool
    public let nodes: [CloudNodeDTO]
    public let selectedNodeId: String
    public let error: String

    enum CodingKeys: String, CodingKey {
        case ok
        case nodes
        case selectedNodeId = "selected_node_id"
        case error
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        nodes = try c.decodeIfPresent([CloudNodeDTO].self, forKey: .nodes) ?? []
        selectedNodeId = try c.decodeIfPresent(String.self, forKey: .selectedNodeId) ?? ""
        error = try c.decodeIfPresent(String.self, forKey: .error) ?? ""
    }
}

public struct CloudSelectNodeResponse: Codable, Equatable, Sendable {
    public let ok: Bool
    public let config: BridgeConfigDTO?
    public let probe: RemoteProbeResponse?

    enum CodingKeys: String, CodingKey {
        case ok
        case config
        case probe
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        config = try c.decodeIfPresent(BridgeConfigDTO.self, forKey: .config)
        probe = try c.decodeIfPresent(RemoteProbeResponse.self, forKey: .probe)
    }
}

public struct CloudLogoutResponse: Codable, Equatable, Sendable {
    public let ok: Bool
    public let status: CloudStatusResponse?
    public let config: BridgeConfigDTO?

    enum CodingKeys: String, CodingKey {
        case ok
        case status
        case config
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        status = try c.decodeIfPresent(CloudStatusResponse.self, forKey: .status)
        config = try c.decodeIfPresent(BridgeConfigDTO.self, forKey: .config)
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
        outputLayout = try c.decodeIfPresent(String.self, forKey: .outputLayout) ?? OutputLayout.sidecar.rawValue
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

// MARK: - Auto Update

public struct UpdateReleaseDTO: Codable, Equatable, Sendable {
    public let version: String
    public let tagName: String
    public let name: String
    public let publishedAt: String
    public let isPrerelease: Bool
    public let releaseNotes: String
    public let htmlUrl: String
    public let assetName: String
    public let assetSize: Int64
    public let sha256: String
    public let downloadUrl: String
    public let githubDownloadUrl: String
    public let sha256Url: String
    public let app: String
    public let platform: String
    public let source: String

    enum CodingKeys: String, CodingKey {
        case version
        case tagName = "tag_name"
        case name
        case publishedAt = "published_at"
        case isPrerelease = "is_prerelease"
        case releaseNotes = "release_notes"
        case htmlUrl = "html_url"
        case assetName = "asset_name"
        case assetSize = "asset_size"
        case sha256
        case downloadUrl = "download_url"
        case githubDownloadUrl = "github_download_url"
        case sha256Url = "sha256_url"
        case app
        case platform
        case source
    }

    public init(
        version: String = "",
        tagName: String = "",
        name: String = "",
        publishedAt: String = "",
        isPrerelease: Bool = false,
        releaseNotes: String = "",
        htmlUrl: String = "",
        assetName: String = "",
        assetSize: Int64 = 0,
        sha256: String = "",
        downloadUrl: String = "",
        githubDownloadUrl: String = "",
        sha256Url: String = "",
        app: String = "",
        platform: String = "",
        source: String = ""
    ) {
        self.version = version
        self.tagName = tagName
        self.name = name
        self.publishedAt = publishedAt
        self.isPrerelease = isPrerelease
        self.releaseNotes = releaseNotes
        self.htmlUrl = htmlUrl
        self.assetName = assetName
        self.assetSize = assetSize
        self.sha256 = sha256
        self.downloadUrl = downloadUrl
        self.githubDownloadUrl = githubDownloadUrl
        self.sha256Url = sha256Url
        self.app = app
        self.platform = platform
        self.source = source
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        version = try c.decodeIfPresent(String.self, forKey: .version) ?? ""
        tagName = try c.decodeIfPresent(String.self, forKey: .tagName) ?? ""
        name = try c.decodeIfPresent(String.self, forKey: .name) ?? ""
        publishedAt = try c.decodeIfPresent(String.self, forKey: .publishedAt) ?? ""
        isPrerelease = try c.decodeIfPresent(Bool.self, forKey: .isPrerelease) ?? false
        releaseNotes = try c.decodeIfPresent(String.self, forKey: .releaseNotes) ?? ""
        htmlUrl = try c.decodeIfPresent(String.self, forKey: .htmlUrl) ?? ""
        assetName = try c.decodeIfPresent(String.self, forKey: .assetName) ?? ""
        assetSize = try c.decodeIfPresent(Int64.self, forKey: .assetSize) ?? 0
        sha256 = try c.decodeIfPresent(String.self, forKey: .sha256) ?? ""
        downloadUrl = try c.decodeIfPresent(String.self, forKey: .downloadUrl) ?? ""
        githubDownloadUrl = try c.decodeIfPresent(String.self, forKey: .githubDownloadUrl) ?? ""
        sha256Url = try c.decodeIfPresent(String.self, forKey: .sha256Url) ?? ""
        app = try c.decodeIfPresent(String.self, forKey: .app) ?? ""
        platform = try c.decodeIfPresent(String.self, forKey: .platform) ?? ""
        source = try c.decodeIfPresent(String.self, forKey: .source) ?? ""
    }
}

public struct UpdateCheckResponse: Codable, Equatable, Sendable {
    public let ok: Bool
    public let hasUpdate: Bool
    public let ignored: Bool
    public let currentVersion: String
    public let sourceUsed: String
    public let fallbackUsed: Bool
    public let message: String
    public let latest: UpdateReleaseDTO?

    enum CodingKeys: String, CodingKey {
        case ok
        case hasUpdate = "has_update"
        case ignored
        case currentVersion = "current_version"
        case sourceUsed = "source_used"
        case fallbackUsed = "fallback_used"
        case message
        case latest
    }

    public init(
        ok: Bool = false,
        hasUpdate: Bool = false,
        ignored: Bool = false,
        currentVersion: String = "",
        sourceUsed: String = "",
        fallbackUsed: Bool = false,
        message: String = "",
        latest: UpdateReleaseDTO? = nil
    ) {
        self.ok = ok
        self.hasUpdate = hasUpdate
        self.ignored = ignored
        self.currentVersion = currentVersion
        self.sourceUsed = sourceUsed
        self.fallbackUsed = fallbackUsed
        self.message = message
        self.latest = latest
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        hasUpdate = try c.decodeIfPresent(Bool.self, forKey: .hasUpdate) ?? false
        ignored = try c.decodeIfPresent(Bool.self, forKey: .ignored) ?? false
        currentVersion = try c.decodeIfPresent(String.self, forKey: .currentVersion) ?? ""
        sourceUsed = try c.decodeIfPresent(String.self, forKey: .sourceUsed) ?? ""
        fallbackUsed = try c.decodeIfPresent(Bool.self, forKey: .fallbackUsed) ?? false
        message = try c.decodeIfPresent(String.self, forKey: .message) ?? ""
        latest = try c.decodeIfPresent(UpdateReleaseDTO.self, forKey: .latest)
    }
}

public struct UpdateStatusResponse: Codable, Equatable, Sendable {
    public let status: String
    public let progressPct: Double
    public let downloadedBytes: Int64
    public let totalBytes: Int64
    public let stage: String
    public let error: String
    public let targetVersion: String
    public let canAutoApply: Bool
    public let stagedFile: String

    enum CodingKeys: String, CodingKey {
        case status
        case progressPct = "progress_pct"
        case downloadedBytes = "downloaded_bytes"
        case totalBytes = "total_bytes"
        case stage
        case error
        case targetVersion = "target_version"
        case canAutoApply = "can_auto_apply"
        case stagedFile = "staged_file"
    }

    public init(
        status: String = "idle",
        progressPct: Double = 0.0,
        downloadedBytes: Int64 = 0,
        totalBytes: Int64 = 0,
        stage: String = "",
        error: String = "",
        targetVersion: String = "",
        canAutoApply: Bool = false,
        stagedFile: String = ""
    ) {
        self.status = status
        self.progressPct = progressPct
        self.downloadedBytes = downloadedBytes
        self.totalBytes = totalBytes
        self.stage = stage
        self.error = error
        self.targetVersion = targetVersion
        self.canAutoApply = canAutoApply
        self.stagedFile = stagedFile
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        status = try c.decodeIfPresent(String.self, forKey: .status) ?? "idle"
        progressPct = try c.decodeIfPresent(Double.self, forKey: .progressPct) ?? 0.0
        downloadedBytes = try c.decodeIfPresent(Int64.self, forKey: .downloadedBytes) ?? 0
        totalBytes = try c.decodeIfPresent(Int64.self, forKey: .totalBytes) ?? 0
        stage = try c.decodeIfPresent(String.self, forKey: .stage) ?? ""
        error = try c.decodeIfPresent(String.self, forKey: .error) ?? ""
        targetVersion = try c.decodeIfPresent(String.self, forKey: .targetVersion) ?? ""
        canAutoApply = try c.decodeIfPresent(Bool.self, forKey: .canAutoApply) ?? false
        stagedFile = try c.decodeIfPresent(String.self, forKey: .stagedFile) ?? ""
    }

    public var isTerminal: Bool {
        switch status.lowercased() {
        case "ready", "error", "cancelled", "idle":
            return true
        default:
            return false
        }
    }
}

public struct UpdateApplyResponse: Codable, Equatable, Sendable {
    public let ok: Bool
    public let shouldQuit: Bool
    public let mode: String
    public let stagedFile: String
    public let message: String

    enum CodingKeys: String, CodingKey {
        case ok
        case shouldQuit = "should_quit"
        case mode
        case stagedFile = "staged_file"
        case message
    }

    public init(
        ok: Bool = false,
        shouldQuit: Bool = false,
        mode: String = "",
        stagedFile: String = "",
        message: String = ""
    ) {
        self.ok = ok
        self.shouldQuit = shouldQuit
        self.mode = mode
        self.stagedFile = stagedFile
        self.message = message
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        shouldQuit = try c.decodeIfPresent(Bool.self, forKey: .shouldQuit) ?? false
        mode = try c.decodeIfPresent(String.self, forKey: .mode) ?? ""
        stagedFile = try c.decodeIfPresent(String.self, forKey: .stagedFile) ?? ""
        message = try c.decodeIfPresent(String.self, forKey: .message) ?? ""
    }
}

// MARK: - Request Payloads

struct UpdateCheckRequest: Codable {
    let source: String?
    let includePrereleases: Bool?
    let ignoreSkipped: Bool

    enum CodingKeys: String, CodingKey {
        case source
        case includePrereleases = "include_prereleases"
        case ignoreSkipped = "ignore_skipped"
    }
}

struct UpdateApplyRequest: Codable {
    let hostPid: Int
    let appBundlePath: String
    let hostExePath: String

    enum CodingKeys: String, CodingKey {
        case hostPid = "host_pid"
        case appBundlePath = "app_bundle_path"
        case hostExePath = "host_exe_path"
    }
}

struct RemotePairRequest: Codable {
    let pairing: String
}

struct RemoteTestRequest: Codable {
    let url: String?
    let token: String?
}

struct CloudLoginStartRequest: Codable {
    let relayUrl: String?

    enum CodingKeys: String, CodingKey {
        case relayUrl = "relay_url"
    }
}

struct CloudLoginPollRequest: Codable {
    let loginId: String
    let pollSecret: String
    let relayUrl: String?

    enum CodingKeys: String, CodingKey {
        case loginId = "login_id"
        case pollSecret = "poll_secret"
        case relayUrl = "relay_url"
    }
}

struct CloudSelectNodeRequest: Codable {
    let nodeId: String

    enum CodingKeys: String, CodingKey {
        case nodeId = "node_id"
    }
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
