import Foundation

public enum BridgeError: Error, LocalizedError, Equatable {
    case invalidURL(String)
    case httpError(statusCode: Int, message: String)
    case decodingError(String)
    case transportError(String)

    public var errorDescription: String? {
        switch self {
        case .invalidURL(let raw):
            return "无效的本地桥接地址：\(raw)"
        case .httpError(let statusCode, let message):
            if message.isEmpty {
                return "桥接服务请求失败 (HTTP \(statusCode))"
            }
            return "桥接服务请求失败 (HTTP \(statusCode))：\(message)"
        case .decodingError(let msg):
            return "解析桥接服务响应失败：\(msg)"
        case .transportError(let msg):
            return "连接本地桥接服务失败：\(msg)"
        }
    }
}

public final class BridgeClient: Sendable {
    public let baseURL: URL
    public let token: String
    private let session: URLSession
    private let timeoutSeconds: TimeInterval

    public init(
        port: Int,
        token: String,
        timeoutSeconds: TimeInterval = 30,
        session: URLSession? = nil
    ) throws {
        guard let url = URL(string: "http://127.0.0.1:\(port)") else {
            throw BridgeError.invalidURL("http://127.0.0.1:\(port)")
        }
        self.baseURL = url
        self.token = token
        self.timeoutSeconds = timeoutSeconds
        if let session {
            self.session = session
        } else {
            let config = URLSessionConfiguration.ephemeral
            config.timeoutIntervalForRequest = timeoutSeconds
            config.timeoutIntervalForResource = max(timeoutSeconds * 2, 60)
            self.session = URLSession(configuration: config)
        }
    }

    public init(
        baseURL: URL,
        token: String,
        timeoutSeconds: TimeInterval = 30,
        session: URLSession? = nil
    ) {
        self.baseURL = baseURL
        self.token = token
        self.timeoutSeconds = timeoutSeconds
        if let session {
            self.session = session
        } else {
            let config = URLSessionConfiguration.ephemeral
            config.timeoutIntervalForRequest = timeoutSeconds
            config.timeoutIntervalForResource = max(timeoutSeconds * 2, 60)
            self.session = URLSession(configuration: config)
        }
    }

    // MARK: - Endpoints

    public func health() async throws -> LocalHealthDTO {
        try await send(path: "/local/health", method: "GET")
    }

    public func getConfig() async throws -> BridgeConfigDTO {
        try await send(path: "/local/config", method: "GET")
    }

    public func saveConfig(_ config: BridgeConfigDTO) async throws -> BridgeConfigDTO {
        try await send(path: "/local/config", method: "POST", body: config)
    }

    public func pairRemote(pairingPayload: String) async throws -> RemoteProbeResponse {
        try await send(
            path: "/local/remote/pair",
            method: "POST",
            body: RemotePairRequest(pairing: pairingPayload),
            timeoutOverride: 20
        )
    }

    public func testRemote(url: String? = nil, token: String? = nil) async throws -> RemoteProbeResponse {
        try await send(
            path: "/local/remote/test",
            method: "POST",
            body: RemoteTestRequest(url: url, token: token),
            timeoutOverride: 20
        )
    }

    public func cloudStatus() async throws -> CloudStatusResponse {
        try await send(
            path: "/local/cloud/status",
            method: "GET",
            timeoutOverride: 15
        )
    }

    public func startCloudLogin(relayUrl: String? = nil) async throws -> CloudLoginStartResponse {
        try await send(
            path: "/local/cloud/login/start",
            method: "POST",
            body: CloudLoginStartRequest(relayUrl: relayUrl),
            timeoutOverride: 25
        )
    }

    public func pollCloudLogin(
        loginId: String,
        pollSecret: String,
        relayUrl: String? = nil
    ) async throws -> CloudLoginPollResponse {
        try await send(
            path: "/local/cloud/login/poll",
            method: "POST",
            body: CloudLoginPollRequest(
                loginId: loginId,
                pollSecret: pollSecret,
                relayUrl: relayUrl
            ),
            timeoutOverride: 25
        )
    }

    public func logoutCloud() async throws -> CloudLogoutResponse {
        try await send(
            path: "/local/cloud/logout",
            method: "POST",
            timeoutOverride: 20
        )
    }

    public func listCloudNodes() async throws -> CloudNodesResponse {
        try await send(
            path: "/local/cloud/nodes",
            method: "GET",
            timeoutOverride: 25
        )
    }

    public func selectCloudNode(nodeId: String) async throws -> CloudSelectNodeResponse {
        try await send(
            path: "/local/cloud/nodes/select",
            method: "POST",
            body: CloudSelectNodeRequest(nodeId: nodeId),
            timeoutOverride: 25
        )
    }

    public func checkUpdates(
        source: String? = nil,
        includePrereleases: Bool? = nil,
        ignoreSkipped: Bool = false
    ) async throws -> UpdateCheckResponse {
        try await send(
            path: "/local/updates/check",
            method: "POST",
            body: UpdateCheckRequest(
                source: source,
                includePrereleases: includePrereleases,
                ignoreSkipped: ignoreSkipped
            ),
            timeoutOverride: 25
        )
    }

    public func startUpdateDownload() async throws -> UpdateStatusResponse {
        try await send(
            path: "/local/updates/download",
            method: "POST",
            timeoutOverride: 20
        )
    }

    public func updateStatus() async throws -> UpdateStatusResponse {
        try await send(
            path: "/local/updates/status",
            method: "GET",
            timeoutOverride: 15
        )
    }

    public func cancelUpdateDownload() async throws -> UpdateStatusResponse {
        try await send(
            path: "/local/updates/cancel",
            method: "POST",
            timeoutOverride: 15
        )
    }

    public func applyUpdate(
        hostPid: Int,
        appBundlePath: String = "",
        hostExePath: String = ""
    ) async throws -> UpdateApplyResponse {
        try await send(
            path: "/local/updates/apply",
            method: "POST",
            body: UpdateApplyRequest(
                hostPid: hostPid,
                appBundlePath: appBundlePath,
                hostExePath: hostExePath
            ),
            timeoutOverride: 30
        )
    }

    public func scanWorkspace(paths: [String], recursive: Bool = true) async throws -> [TaskItem] {
        let resp: WorkspaceScanResponse = try await send(
            path: "/local/workspace/scan",
            method: "POST",
            body: WorkspaceScanRequest(paths: paths, recursive: recursive),
            timeoutOverride: 60
        )
        return resp.tasks
    }

    public func rotateTask(sourcePath: String, deltaDeg: Int = 90) async throws -> TaskMutationResponse {
        try await send(
            path: "/local/tasks/rotate",
            method: "POST",
            body: TaskRotateRequest(sourcePath: sourcePath, deltaDeg: deltaDeg)
        )
    }

    public func saveTaskSpec(
        sourcePath: String,
        specJson: String,
        customScript: String,
        notes: String
    ) async throws -> TaskMutationResponse {
        try await send(
            path: "/local/tasks/spec",
            method: "POST",
            body: TaskSpecRequest(
                sourcePath: sourcePath,
                specJson: specJson,
                customScript: customScript,
                notes: notes
            )
        )
    }

    public func enqueueAnalyze(sourcePath: String, repairFeedback: String = "") async throws -> String {
        let resp: JobEnqueueResponse = try await send(
            path: "/local/tasks/analyze",
            method: "POST",
            body: TaskAnalyzeRequest(sourcePath: sourcePath, repairFeedback: repairFeedback)
        )
        return resp.jobId
    }

    public func enqueueBuild(sourcePath: String, repairMode: RepairMode = .rebuild3D) async throws -> String {
        let resp: JobEnqueueResponse = try await send(
            path: "/local/tasks/build",
            method: "POST",
            body: TaskBuildRequest(sourcePath: sourcePath, repairMode: repairMode.rawValue)
        )
        return resp.jobId
    }

    public func enqueueQA(sourcePath: String) async throws -> String {
        let resp: JobEnqueueResponse = try await send(
            path: "/local/tasks/qa",
            method: "POST",
            body: TaskQARequest(sourcePath: sourcePath)
        )
        return resp.jobId
    }

    public func pollJob(jobId: String, logOffset: Int = 0) async throws -> JobStatusDTO {
        let encodedId = jobId.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? jobId
        return try await send(
            path: "/local/jobs/\(encodedId)",
            method: "GET",
            queryItems: [URLQueryItem(name: "log_offset", value: String(max(0, logOffset)))]
        )
    }

    public func cancelJob(jobId: String) async throws -> JobCancelResponse {
        let encodedId = jobId.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? jobId
        return try await send(
            path: "/local/jobs/\(encodedId)/cancel",
            method: "POST"
        )
    }

    // MARK: - Core HTTP

    private func send<Response: Decodable>(
        path: String,
        method: String,
        queryItems: [URLQueryItem]? = nil,
        timeoutOverride: TimeInterval? = nil
    ) async throws -> Response {
        let request = try makeRequest(path: path, method: method, queryItems: queryItems, bodyData: nil, timeoutOverride: timeoutOverride)
        return try await execute(request)
    }

    private func send<Body: Encodable, Response: Decodable>(
        path: String,
        method: String,
        body: Body,
        queryItems: [URLQueryItem]? = nil,
        timeoutOverride: TimeInterval? = nil
    ) async throws -> Response {
        let encoder = JSONEncoder()
        let bodyData = try encoder.encode(body)
        let request = try makeRequest(path: path, method: method, queryItems: queryItems, bodyData: bodyData, timeoutOverride: timeoutOverride)
        return try await execute(request)
    }

    private func makeRequest(
        path: String,
        method: String,
        queryItems: [URLQueryItem]?,
        bodyData: Data?,
        timeoutOverride: TimeInterval?
    ) throws -> URLRequest {
        guard var components = URLComponents(url: baseURL, resolvingAgainstBaseURL: false) else {
            throw BridgeError.invalidURL(baseURL.absoluteString)
        }
        let normalizedPath = path.hasPrefix("/") ? path : "/\(path)"
        let existingPath = components.path.hasSuffix("/") ? String(components.path.dropLast()) : components.path
        components.path = existingPath + normalizedPath
        components.queryItems = queryItems
        guard let finalURL = components.url else {
            throw BridgeError.invalidURL(components.string ?? path)
        }

        var request = URLRequest(url: finalURL)
        request.httpMethod = method
        request.timeoutInterval = timeoutOverride ?? timeoutSeconds
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        if let bodyData {
            request.httpBody = bodyData
            request.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
        }
        return request
    }

    private func execute<Response: Decodable>(_ request: URLRequest) async throws -> Response {
        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await session.data(for: request)
        } catch {
            throw BridgeError.transportError(error.localizedDescription)
        }

        guard let http = response as? HTTPURLResponse else {
            throw BridgeError.transportError("收到非 HTTP 响应")
        }

        guard (200...299).contains(http.statusCode) else {
            let message = Self.extractErrorMessage(from: data)
            throw BridgeError.httpError(statusCode: http.statusCode, message: message)
        }

        do {
            return try JSONDecoder().decode(Response.self, from: data)
        } catch {
            throw BridgeError.decodingError(error.localizedDescription)
        }
    }

    private static func extractErrorMessage(from data: Data) -> String {
        guard !data.isEmpty else { return "" }
        if let dict = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            if let err = dict["error"] as? String, !err.isEmpty { return err }
            if let detail = dict["detail"] as? String, !detail.isEmpty { return detail }
            if let message = dict["message"] as? String, !message.isEmpty { return message }
        }
        return String(data: data.prefix(500), encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
    }
}
