import Foundation

public struct PairingCredentials: Equatable, Sendable {
    public let url: String
    public let token: String

    public init(url: String, token: String) {
        self.url = url
        self.token = token
    }
}

public enum PairingError: Error, LocalizedError, Equatable {
    case emptyInput
    case controlCharacters(field: String)
    case invalidSchemeOrFormat
    case duplicateQueryParameter(name: String)
    case missingQueryParameter(name: String)
    case invalidJSON
    case invalidJSONType(field: String)
    case invalidRemoteURL(String)

    public var errorDescription: String? {
        switch self {
        case .emptyInput:
            return "配对配置不能为空"
        case .controlCharacters(let field):
            return "\(field) 包含非法控制字符或换行符"
        case .invalidSchemeOrFormat:
            return "无法识别的配对格式，请提供 JSON 对象或 bp2sw://remote?url=...&token=... 链接"
        case .duplicateQueryParameter(let name):
            return "配对链接包含重复的 \(name) 参数"
        case .missingQueryParameter(let name):
            return "配对链接缺少必填参数 \(name)"
        case .invalidJSON:
            return "配对配置不是有效的 JSON 对象"
        case .invalidJSONType(let field):
            return "配对配置字段 \(field) 必须是字符串"
        case .invalidRemoteURL(let detail):
            return detail
        }
    }
}

public enum PairingParser {
    /// Parses a JSON object (`{"url": "...", "token": "..."}`) or
    /// `bp2sw://remote?url=...&token=...` pairing payload into validated credentials.
    public static func parse(_ rawText: String) throws -> PairingCredentials {
        let stripped = rawText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !stripped.isEmpty else {
            throw PairingError.emptyInput
        }

        let rawURL: String
        let rawToken: String

        if stripped.lowercased().hasPrefix("bp2sw://") {
            try validateNoControlChars(stripped, field: "配对链接")
            guard let components = URLComponents(string: stripped),
                  components.scheme?.lowercased() == "bp2sw",
                  components.host?.lowercased() == "remote",
                  components.path.isEmpty || components.path == "/" else {
                throw PairingError.invalidSchemeOrFormat
            }
            let items = components.queryItems ?? []
            var urlValues: [String] = []
            var tokenValues: [String] = []
            for item in items {
                if item.name == "url" {
                    urlValues.append(item.value ?? "")
                } else if item.name == "token" {
                    tokenValues.append(item.value ?? "")
                }
            }
            guard !urlValues.isEmpty else {
                throw PairingError.missingQueryParameter(name: "url")
            }
            guard urlValues.count == 1 else {
                throw PairingError.duplicateQueryParameter(name: "url")
            }
            if tokenValues.count > 1 {
                throw PairingError.duplicateQueryParameter(name: "token")
            }
            rawURL = urlValues[0]
            rawToken = tokenValues.first ?? ""
        } else if stripped.hasPrefix("{") {
            guard let data = stripped.data(using: .utf8),
                  let object = try? JSONSerialization.jsonObject(with: data, options: []),
                  let dict = object as? [String: Any] else {
                throw PairingError.invalidJSON
            }
            guard let urlValue = dict["url"] else {
                throw PairingError.invalidJSONType(field: "url")
            }
            guard let urlString = urlValue as? String else {
                throw PairingError.invalidJSONType(field: "url")
            }
            if let tokenValue = dict["token"] {
                guard let tokenString = tokenValue as? String else {
                    throw PairingError.invalidJSONType(field: "token")
                }
                rawToken = tokenString
            } else {
                rawToken = ""
            }
            rawURL = urlString
        } else {
            throw PairingError.invalidSchemeOrFormat
        }

        try validateNoControlChars(rawURL, field: "远程 SW 建模机地址")
        try validateNoControlChars(rawToken, field: "访问密钥 (Token)")
        let cleanURL = try validateRemoteURL(rawURL)
        return PairingCredentials(url: cleanURL, token: rawToken.trimmingCharacters(in: .whitespacesAndNewlines))
    }

    public static func validateRemoteURL(_ rawURL: String) throws -> String {
        var cleaned = rawURL.trimmingCharacters(in: .whitespacesAndNewlines)
        while cleaned.hasSuffix("/") {
            cleaned.removeLast()
        }
        guard !cleaned.isEmpty else {
            throw PairingError.invalidRemoteURL("远程 SW 建模机地址不能为空，请填写 http://<IP>:8765")
        }
        if cleaned.unicodeScalars.contains(where: { $0.value < 32 || $0.value == 127 || $0 == " " || $0 == "\t" }) {
            throw PairingError.invalidRemoteURL("远程 SW 建模机地址包含非法空白或控制字符")
        }
        // Validate raw authority/port explicitly because URLComponents can silently reject or normalize oddly.
        guard let components = URLComponents(string: cleaned),
              let scheme = components.scheme?.lowercased(),
              scheme == "http" || scheme == "https",
              let host = components.host,
              !host.isEmpty else {
            throw PairingError.invalidRemoteURL("无效的远程 SW 建模机地址（仅支持 http:// 或 https:// 且须包含主机名）")
        }
        if let port = components.port {
            guard (1...65535).contains(port) else {
                throw PairingError.invalidRemoteURL("远程 SW 建模机端口超出有效范围 (1-65535)")
            }
        }
        // Catch malformed non-numeric ports that URLComponents might fail to parse as Int.
        if let authority = extractAuthority(from: cleaned),
           let portText = extractPortSubstring(from: authority) {
            guard !portText.isEmpty,
                  portText.allSatisfy({ $0.isASCII && $0.isNumber }),
                  let parsedPort = Int(portText),
                  (1...65535).contains(parsedPort) else {
                throw PairingError.invalidRemoteURL("远程 SW 建模机端口格式无效")
            }
        }
        return cleaned
    }

    private static func validateNoControlChars(_ value: String, field: String) throws {
        if value.unicodeScalars.contains(where: { $0.value < 32 || $0.value == 127 }) {
            throw PairingError.controlCharacters(field: field)
        }
    }

    private static func extractAuthority(from urlString: String) -> String? {
        guard let schemeEnd = urlString.range(of: "://") else {
            return nil
        }
        let rest = urlString[schemeEnd.upperBound...]
        let endIdx = rest.firstIndex(where: { $0 == "/" || $0 == "?" || $0 == "#" }) ?? rest.endIndex
        let authority = String(rest[..<endIdx])
        if let atIdx = authority.lastIndex(of: "@") {
            return String(authority[authority.index(after: atIdx)...])
        }
        return authority
    }

    private static func extractPortSubstring(from hostPort: String) -> String? {
        if hostPort.hasPrefix("[") {
            guard let closeBracket = hostPort.firstIndex(of: "]") else {
                return "invalid"
            }
            let after = hostPort[hostPort.index(after: closeBracket)...]
            if after.isEmpty { return nil }
            guard after.hasPrefix(":") else { return "invalid" }
            return String(after.dropFirst())
        }
        guard let colonIdx = hostPort.lastIndex(of: ":") else {
            return nil
        }
        // Multiple colons outside brackets is invalid IPv6 literal formatting.
        if hostPort.firstIndex(of: ":") != colonIdx {
            return "invalid"
        }
        return String(hostPort[hostPort.index(after: colonIdx)...])
    }
}
