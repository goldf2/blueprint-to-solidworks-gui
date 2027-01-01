import Foundation

public enum BridgeProcessError: Error, LocalizedError, Equatable {
    case repoRootNotFound
    case pythonNotFound
    case launchFailed(String)
    case handshakeTimeout(stderrTail: String)
    case exitedEarly(status: Int32, stderrTail: String)
    case invalidReadyLine(String)

    public var errorDescription: String? {
        switch self {
        case .repoRootNotFound:
            return "未找到包含 bp2sw/studio_bridge.py 的仓库根目录（可设置 BP2SW_REPO_ROOT）"
        case .pythonNotFound:
            return "未找到可用的 Python 解释器（可设置 BP2SW_PYTHON 或创建仓库 .venv）"
        case .launchFailed(let msg):
            return "启动本地桥接进程失败：\(msg)"
        case .handshakeTimeout(let stderrTail):
            let extra = stderrTail.isEmpty ? "" : "\n\(stderrTail)"
            return "等待桥接服务 READY 握手超时\(extra)"
        case .exitedEarly(let status, let stderrTail):
            let extra = stderrTail.isEmpty ? "" : "\n\(stderrTail)"
            return "桥接进程提前退出 (exit \(status))\(extra)"
        case .invalidReadyLine(let line):
            return "桥接进程返回了无效的 READY 握手行：\(line)"
        }
    }
}

public final class BridgeProcessManager {
    private let lock = NSLock()
    private var process: Process?
    private var stdinPipe: Pipe?
    private var stdoutPipe: Pipe?
    private var stderrPipe: Pipe?
    private var stderrBuffer = Data()
    private let maxStderrBytes = 16_384

    public private(set) var currentHandshake: ReadyHandshake?
    public private(set) var repoRoot: URL?
    public private(set) var pythonPath: String?
    public private(set) var sidecarPath: String?

    public init() {}

    deinit {
        stop()
    }

    public var isRunning: Bool {
        lock.lock()
        defer { lock.unlock() }
        return process?.isRunning ?? false
    }

    public func start(
        repoRootOverride: URL? = nil,
        pythonPathOverride: String? = nil,
        handshakeTimeout: TimeInterval = 15.0
    ) throws -> ReadyHandshake {
        stop()

        let proc = Process()
        let inPipe = Pipe()
        let outPipe = Pipe()
        let errPipe = Pipe()

        var resolvedRoot: URL?
        var resolvedPython: String?
        var resolvedSidecar: String?

        var env = ProcessInfo.processInfo.environment
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        if repoRootOverride == nil,
           pythonPathOverride == nil,
           let bundledSidecar = Self.discoverBundledSidecar() {
            proc.executableURL = bundledSidecar
            proc.arguments = ["--port", "0", "--exit-on-stdin-eof"]
            proc.currentDirectoryURL = bundledSidecar.deletingLastPathComponent()
            resolvedSidecar = bundledSidecar.path
        } else {
            guard let root = repoRootOverride ?? Self.discoverRepoRoot() else {
                throw BridgeProcessError.repoRootNotFound
            }
            guard let python = pythonPathOverride ?? Self.discoverPython(repoRoot: root) else {
                throw BridgeProcessError.pythonNotFound
            }
            resolvedRoot = root
            resolvedPython = python
            proc.executableURL = URL(fileURLWithPath: python)
            proc.arguments = ["-u", "-m", "bp2sw.studio_bridge", "--port", "0", "--exit-on-stdin-eof"]
            proc.currentDirectoryURL = root
            if let existingPP = env["PYTHONPATH"], !existingPP.isEmpty {
                env["PYTHONPATH"] = "\(root.path):\(existingPP)"
            } else {
                env["PYTHONPATH"] = root.path
            }
        }

        proc.standardInput = inPipe
        proc.standardOutput = outPipe
        proc.standardError = errPipe
        proc.environment = env

        let readyLock = NSCondition()
        var readyResult: Result<ReadyHandshake, BridgeProcessError>?
        var stdoutBuffer = Data()

        // Drain stderr continuously so the child never blocks on a full pipe buffer.
        errPipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let chunk = handle.availableData
            if chunk.isEmpty {
                handle.readabilityHandler = nil
                return
            }
            guard let self else { return }
            self.appendStderr(chunk)
        }

        outPipe.fileHandleForReading.readabilityHandler = { handle in
            let chunk = handle.availableData
            if chunk.isEmpty {
                handle.readabilityHandler = nil
                return
            }
            readyLock.lock()
            let alreadyResolved = readyResult != nil
            if !alreadyResolved {
                stdoutBuffer.append(chunk)
                while let newlineRange = stdoutBuffer.range(of: Data([0x0A])) {
                    let lineData = stdoutBuffer.subdata(in: stdoutBuffer.startIndex..<newlineRange.lowerBound)
                    stdoutBuffer.removeSubrange(stdoutBuffer.startIndex...newlineRange.lowerBound)
                    if let line = String(data: lineData, encoding: .utf8)?
                        .trimmingCharacters(in: .whitespacesAndNewlines),
                       !line.isEmpty,
                       line.hasPrefix("READY ") {
                        do {
                            let handshake = try Self.parseReadyLine(line)
                            readyResult = .success(handshake)
                        } catch let err as BridgeProcessError {
                            readyResult = .failure(err)
                        } catch {
                            readyResult = .failure(.invalidReadyLine(line))
                        }
                        readyLock.signal()
                        break
                    }
                }
            }
            readyLock.unlock()
        }

        proc.terminationHandler = { [weak self] finished in
            readyLock.lock()
            if readyResult == nil {
                let tail = self?.stderrTailString() ?? ""
                readyResult = .failure(.exitedEarly(status: finished.terminationStatus, stderrTail: tail))
                readyLock.signal()
            }
            readyLock.unlock()
        }

        lock.lock()
        stderrBuffer.removeAll(keepingCapacity: false)
        process = proc
        stdinPipe = inPipe
        stdoutPipe = outPipe
        stderrPipe = errPipe
        repoRoot = resolvedRoot
        pythonPath = resolvedPython
        sidecarPath = resolvedSidecar
        lock.unlock()

        do {
            try proc.run()
        } catch {
            stop()
            throw BridgeProcessError.launchFailed(error.localizedDescription)
        }

        let deadline = Date().addingTimeInterval(handshakeTimeout)
        readyLock.lock()
        while readyResult == nil {
            if !readyLock.wait(until: deadline) {
                break
            }
        }
        let outcome = readyResult
        readyLock.unlock()

        switch outcome {
        case .success(let handshake):
            lock.lock()
            currentHandshake = handshake
            lock.unlock()
            return handshake
        case .failure(let error):
            stop()
            throw error
        case .none:
            let tail = stderrTailString()
            stop()
            throw BridgeProcessError.handshakeTimeout(stderrTail: tail)
        }
    }

    public func stop() {
        lock.lock()
        let proc = process
        let inPipe = stdinPipe
        let outPipe = stdoutPipe
        let errPipe = stderrPipe
        process = nil
        stdinPipe = nil
        stdoutPipe = nil
        stderrPipe = nil
        currentHandshake = nil
        lock.unlock()

        outPipe?.fileHandleForReading.readabilityHandler = nil
        errPipe?.fileHandleForReading.readabilityHandler = nil

        // Close stdin first so --exit-on-stdin-eof triggers graceful shutdown.
        try? inPipe?.fileHandleForWriting.close()

        if let proc, proc.isRunning {
            let gracefulDeadline = Date().addingTimeInterval(1.5)
            while proc.isRunning && Date() < gracefulDeadline {
                Thread.sleep(forTimeInterval: 0.05)
            }
            if proc.isRunning {
                proc.terminate()
                let termDeadline = Date().addingTimeInterval(1.0)
                while proc.isRunning && Date() < termDeadline {
                    Thread.sleep(forTimeInterval: 0.05)
                }
            }
            if proc.isRunning {
                kill(proc.processIdentifier, SIGKILL)
            }
        }

        try? inPipe?.fileHandleForReading.close()
        try? outPipe?.fileHandleForReading.close()
        try? outPipe?.fileHandleForWriting.close()
        try? errPipe?.fileHandleForReading.close()
        try? errPipe?.fileHandleForWriting.close()
    }

    private func appendStderr(_ chunk: Data) {
        lock.lock()
        stderrBuffer.append(chunk)
        if stderrBuffer.count > maxStderrBytes {
            stderrBuffer.removeSubrange(0..<(stderrBuffer.count - maxStderrBytes))
        }
        lock.unlock()
    }

    private func stderrTailString() -> String {
        lock.lock()
        let copy = stderrBuffer
        lock.unlock()
        return String(data: copy, encoding: .utf8)?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
    }

    // MARK: - Discovery & Parsing

    public static func parseReadyLine(_ line: String) throws -> ReadyHandshake {
        let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
        guard trimmed.hasPrefix("READY ") else {
            throw BridgeProcessError.invalidReadyLine(line)
        }
        let jsonPart = String(trimmed.dropFirst("READY ".count)).trimmingCharacters(in: .whitespacesAndNewlines)
        guard let data = jsonPart.data(using: .utf8),
              let handshake = try? JSONDecoder().decode(ReadyHandshake.self, from: data),
              (1...65535).contains(handshake.port),
              !handshake.token.isEmpty else {
            throw BridgeProcessError.invalidReadyLine(line)
        }
        return handshake
    }

    public static func discoverBundledSidecar(
        resourceURL: URL? = Bundle.main.resourceURL,
        executableURL: URL? = Bundle.main.executableURL,
        fileManager: FileManager = .default
    ) -> URL? {
        var candidates: [URL] = []
        if let resourceURL {
            candidates.append(resourceURL.appendingPathComponent("studio_bridge/bp2sw-studio-bridge"))
        }
        if let executableURL {
            let siblingResources = executableURL
                .deletingLastPathComponent()
                .deletingLastPathComponent()
                .appendingPathComponent("Resources/studio_bridge/bp2sw-studio-bridge")
            candidates.append(siblingResources)
        }
        for candidate in candidates where fileManager.isExecutableFile(atPath: candidate.path) {
            return candidate
        }
        return nil
    }

    public static func discoverRepoRoot(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        currentDirectoryPath: String = FileManager.default.currentDirectoryPath,
        executableURL: URL? = Bundle.main.executableURL,
        bundleURL: URL? = Bundle.main.bundleURL,
        fileManager: FileManager = .default
    ) -> URL? {
        if let envRoot = environment["BP2SW_REPO_ROOT"]?.trimmingCharacters(in: .whitespacesAndNewlines),
           !envRoot.isEmpty {
            let candidate = URL(fileURLWithPath: envRoot)
            if isRepoRoot(candidate, fileManager: fileManager) {
                return candidate
            }
        }

        var seeds: [URL] = [URL(fileURLWithPath: currentDirectoryPath)]
        if let executableURL {
            seeds.append(executableURL.deletingLastPathComponent())
        }
        if let bundleURL {
            seeds.append(bundleURL)
        }

        for seed in seeds {
            var current = seed.standardizedFileURL
            for _ in 0..<8 {
                if isRepoRoot(current, fileManager: fileManager) {
                    return current
                }
                let parent = current.deletingLastPathComponent()
                if parent.path == current.path {
                    break
                }
                current = parent
            }
        }
        return nil
    }

    public static func discoverPython(
        repoRoot: URL,
        environment: [String: String] = ProcessInfo.processInfo.environment,
        fileManager: FileManager = .default
    ) -> String? {
        if let envPython = environment["BP2SW_PYTHON"]?.trimmingCharacters(in: .whitespacesAndNewlines),
           !envPython.isEmpty,
           fileManager.isExecutableFile(atPath: envPython) {
            return envPython
        }

        let venvCandidates = [
            repoRoot.appendingPathComponent(".venv/bin/python").path,
            repoRoot.appendingPathComponent(".venv/bin/python3").path
        ]
        for candidate in venvCandidates where fileManager.isExecutableFile(atPath: candidate) {
            return candidate
        }

        let systemCandidates = [
            "/opt/homebrew/bin/python3.12",
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "/usr/bin/python3"
        ]
        for candidate in systemCandidates where fileManager.isExecutableFile(atPath: candidate) {
            return candidate
        }

        return nil
    }

    private static func isRepoRoot(_ dir: URL, fileManager: FileManager) -> Bool {
        let bridgeFile = dir.appendingPathComponent("bp2sw/studio_bridge.py").path
        return fileManager.fileExists(atPath: bridgeFile)
    }
}
