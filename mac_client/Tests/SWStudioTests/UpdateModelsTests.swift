import Foundation
import XCTest
@testable import SWStudioCore

private final class UpdateMockURLProtocol: URLProtocol {
    static var requestHandler: ((URLRequest) throws -> (HTTPURLResponse, Data))?

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        guard let handler = Self.requestHandler else {
            client?.urlProtocol(self, didFailWithError: URLError(.badServerResponse))
            return
        }
        do {
            let (response, data) = try handler(request)
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data)
            client?.urlProtocolDidFinishLoading(self)
        } catch {
            client?.urlProtocol(self, didFailWithError: error)
        }
    }

    override func stopLoading() {}
}

final class UpdateModelsTests: XCTestCase {
    override func tearDown() {
        UpdateMockURLProtocol.requestHandler = nil
        super.tearDown()
    }

    private func readRequestBody(_ request: URLRequest) -> Data? {
        if let body = request.httpBody {
            return body
        }
        guard let stream = request.httpBodyStream else { return nil }
        stream.open()
        defer { stream.close() }
        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        while stream.hasBytesAvailable {
            let read = stream.read(&buffer, maxLength: buffer.count)
            if read > 0 {
                data.append(buffer, count: read)
            } else {
                break
            }
        }
        return data
    }

    func testBridgeConfigUpdateFieldsDefaultsAndOmitsAccessToken() throws {
        let legacyJSON = """
        {
          "sw_remote_url": "http://192.168.1.50:8765",
          "cloud_access_token": "secret-token-must-not-be-encoded"
        }
        """
        let decoded = try JSONDecoder().decode(BridgeConfigDTO.self, from: Data(legacyJSON.utf8))
        XCTAssertEqual(decoded.updateSource, "auto")
        XCTAssertTrue(decoded.autoCheckUpdates)
        XCTAssertFalse(decoded.includePrereleases)
        XCTAssertEqual(decoded.ignoredUpdateVersion, "")

        var updated = decoded
        updated.updateSource = "github"
        updated.autoCheckUpdates = false
        updated.includePrereleases = true
        updated.ignoredUpdateVersion = "1.5.0"

        let encodedData = try JSONEncoder().encode(updated)
        let dict = try XCTUnwrap(JSONSerialization.jsonObject(with: encodedData) as? [String: Any])
        XCTAssertNil(dict["cloud_access_token"])
        XCTAssertEqual(dict["update_source"] as? String, "github")
        XCTAssertEqual(dict["auto_check_updates"] as? Bool, false)
        XCTAssertEqual(dict["include_prereleases"] as? Bool, true)
        XCTAssertEqual(dict["ignored_update_version"] as? String, "1.5.0")
    }

    func testUpdateCheckResponseAndReleaseDecoding() throws {
        let json = """
        {
          "ok": true,
          "has_update": true,
          "ignored": false,
          "current_version": "1.2.0",
          "source_used": "github",
          "fallback_used": true,
          "message": "发现新版本 1.3.0（当前 1.2.0）。",
          "latest": {
            "version": "1.3.0",
            "tag_name": "sw-studio-v1.3.0",
            "name": "SWStudio 1.3.0",
            "published_at": "2027-01-01T10:00:00Z",
            "is_prerelease": false,
            "release_notes": "Added dual-source auto update.",
            "html_url": "https://github.com/example/repo/releases/tag/sw-studio-v1.3.0",
            "asset_name": "SWStudio-1.3.0-macos-arm64.zip",
            "asset_size": 52428800,
            "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
            "download_url": "https://sw.oaktechz.com/updates/v1/download/1.3.0",
            "github_download_url": "https://github.com/example/repo/releases/download/sw-studio-v1.3.0/SWStudio-1.3.0-macos-arm64.zip",
            "sha256_url": "https://github.com/example/repo/releases/download/sw-studio-v1.3.0/SWStudio-1.3.0-macos-arm64.zip.sha256",
            "app": "sw-studio",
            "platform": "macos-arm64",
            "source": "github"
          }
        }
        """
        let resp = try JSONDecoder().decode(UpdateCheckResponse.self, from: Data(json.utf8))
        XCTAssertTrue(resp.ok)
        XCTAssertTrue(resp.hasUpdate)
        XCTAssertFalse(resp.ignored)
        XCTAssertEqual(resp.currentVersion, "1.2.0")
        XCTAssertEqual(resp.sourceUsed, "github")
        XCTAssertTrue(resp.fallbackUsed)
        XCTAssertEqual(resp.latest?.version, "1.3.0")
        XCTAssertEqual(resp.latest?.tagName, "sw-studio-v1.3.0")
        XCTAssertEqual(resp.latest?.name, "SWStudio 1.3.0")
        XCTAssertEqual(resp.latest?.publishedAt, "2027-01-01T10:00:00Z")
        XCTAssertEqual(resp.latest?.isPrerelease, false)
        XCTAssertEqual(resp.latest?.releaseNotes, "Added dual-source auto update.")
        XCTAssertEqual(resp.latest?.assetName, "SWStudio-1.3.0-macos-arm64.zip")
        XCTAssertEqual(resp.latest?.assetSize, 52428800)
        XCTAssertEqual(resp.latest?.app, "sw-studio")
        XCTAssertEqual(resp.latest?.platform, "macos-arm64")
        XCTAssertEqual(resp.latest?.source, "github")

        let minimal = try JSONDecoder().decode(UpdateCheckResponse.self, from: Data("{}".utf8))
        XCTAssertFalse(minimal.ok)
        XCTAssertFalse(minimal.hasUpdate)
        XCTAssertFalse(minimal.ignored)
        XCTAssertNil(minimal.latest)
    }

    func testUpdateStatusAndApplyResponseDecoding() throws {
        let statusJSON = """
        {
          "status": "downloading",
          "progress_pct": 45.5,
          "downloaded_bytes": 1024,
          "total_bytes": 2048,
          "stage": "downloading",
          "error": "",
          "target_version": "1.3.0",
          "can_auto_apply": false,
          "staged_file": ""
        }
        """
        let status = try JSONDecoder().decode(UpdateStatusResponse.self, from: Data(statusJSON.utf8))
        XCTAssertEqual(status.status, "downloading")
        XCTAssertEqual(status.progressPct, 45.5)
        XCTAssertEqual(status.downloadedBytes, 1024)
        XCTAssertEqual(status.totalBytes, 2048)
        XCTAssertEqual(status.stage, "downloading")
        XCTAssertEqual(status.targetVersion, "1.3.0")
        XCTAssertFalse(status.canAutoApply)
        XCTAssertFalse(status.isTerminal)

        let readyStatus = try JSONDecoder().decode(
            UpdateStatusResponse.self,
            from: Data(#"{"status":"ready","progress_pct":100.0,"can_auto_apply":true,"staged_file":"/tmp/a.zip"}"#.utf8)
        )
        XCTAssertTrue(readyStatus.isTerminal)
        XCTAssertTrue(readyStatus.canAutoApply)
        XCTAssertEqual(readyStatus.stagedFile, "/tmp/a.zip")

        let minimalStatus = try JSONDecoder().decode(UpdateStatusResponse.self, from: Data("{}".utf8))
        XCTAssertEqual(minimalStatus.status, "idle")
        XCTAssertTrue(minimalStatus.isTerminal)

        let autoApplyJSON = """
        {
          "ok": true,
          "should_quit": true,
          "mode": "macos_app",
          "message": "更新脚本已启动"
        }
        """
        let autoApply = try JSONDecoder().decode(UpdateApplyResponse.self, from: Data(autoApplyJSON.utf8))
        XCTAssertTrue(autoApply.ok)
        XCTAssertTrue(autoApply.shouldQuit)
        XCTAssertEqual(autoApply.mode, "macos_app")
        XCTAssertEqual(autoApply.stagedFile, "")

        let manualApplyJSON = """
        {
          "ok": true,
          "should_quit": false,
          "mode": "manual",
          "staged_file": "/tmp/sw_studio_dl_1/SWStudio-1.3.0-macos-arm64.zip",
          "message": "请手动打开更新包"
        }
        """
        let manualApply = try JSONDecoder().decode(UpdateApplyResponse.self, from: Data(manualApplyJSON.utf8))
        XCTAssertTrue(manualApply.ok)
        XCTAssertFalse(manualApply.shouldQuit)
        XCTAssertEqual(manualApply.mode, "manual")
        XCTAssertEqual(manualApply.stagedFile, "/tmp/sw_studio_dl_1/SWStudio-1.3.0-macos-arm64.zip")
    }

    func testBridgeClientUpdateEndpoints() async throws {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [UpdateMockURLProtocol.self]
        let session = URLSession(configuration: config)
        let client = try BridgeClient(port: 54323, token: "upd-tok", session: session)

        var seenRoutes: [String] = []
        var capturedCheckBodies: [[String: Any]] = []
        var capturedApplyBody: [String: Any]?

        UpdateMockURLProtocol.requestHandler = { [self] request in
            XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer upd-tok")
            let method = request.httpMethod ?? ""
            let path = request.url?.path ?? ""
            seenRoutes.append("\(method) \(path)")

            let responseBody: Data
            let statusCode: Int
            switch path {
            case "/local/updates/check":
                if let raw = self.readRequestBody(request),
                   let obj = try? JSONSerialization.jsonObject(with: raw) as? [String: Any] {
                    capturedCheckBodies.append(obj)
                }
                statusCode = 200
                responseBody = Data(#"{"ok":true,"has_update":true,"ignored":false,"current_version":"1.0.0","source_used":"relay","fallback_used":false,"message":"update available","latest":{"version":"1.1.0","asset_name":"SWStudio-1.1.0-macos-arm64.zip"}}"#.utf8)
            case "/local/updates/download":
                statusCode = 202
                responseBody = Data(#"{"status":"downloading","progress_pct":0.0,"downloaded_bytes":0,"total_bytes":100,"stage":"downloading","target_version":"1.1.0"}"#.utf8)
            case "/local/updates/status":
                statusCode = 200
                responseBody = Data(#"{"status":"ready","progress_pct":100.0,"downloaded_bytes":100,"total_bytes":100,"stage":"ready","target_version":"1.1.0","can_auto_apply":true,"staged_file":"/tmp/upd.zip"}"#.utf8)
            case "/local/updates/cancel":
                statusCode = 200
                responseBody = Data(#"{"status":"cancelled","error":"下载已取消"}"#.utf8)
            case "/local/updates/apply":
                if let raw = self.readRequestBody(request),
                   let obj = try? JSONSerialization.jsonObject(with: raw) as? [String: Any] {
                    capturedApplyBody = obj
                }
                statusCode = 200
                responseBody = Data(#"{"ok":true,"should_quit":false,"mode":"manual","staged_file":"/tmp/upd.zip","message":"manual"}"#.utf8)
            default:
                statusCode = 404
                responseBody = Data(#"{"error":"unexpected"}"#.utf8)
            }
            let resp = HTTPURLResponse(url: request.url!, statusCode: statusCode, httpVersion: nil, headerFields: nil)!
            return (resp, responseBody)
        }

        let defaultCheck = try await client.checkUpdates()
        XCTAssertTrue(defaultCheck.hasUpdate)
        let customCheck = try await client.checkUpdates(source: "github", includePrereleases: true, ignoreSkipped: true)
        XCTAssertEqual(customCheck.latest?.version, "1.1.0")
        let dl = try await client.startUpdateDownload()
        XCTAssertEqual(dl.status, "downloading")
        let st = try await client.updateStatus()
        XCTAssertEqual(st.status, "ready")
        let cancel = try await client.cancelUpdateDownload()
        XCTAssertEqual(cancel.status, "cancelled")
        let apply = try await client.applyUpdate(hostPid: 12345, appBundlePath: "/Applications/SWStudio.app", hostExePath: "")
        XCTAssertEqual(apply.mode, "manual")

        XCTAssertEqual(seenRoutes, [
            "POST /local/updates/check",
            "POST /local/updates/check",
            "POST /local/updates/download",
            "GET /local/updates/status",
            "POST /local/updates/cancel",
            "POST /local/updates/apply"
        ])

        XCTAssertEqual(capturedCheckBodies.count, 2)
        XCTAssertNil(capturedCheckBodies[0]["source"])
        XCTAssertNil(capturedCheckBodies[0]["include_prereleases"])
        XCTAssertEqual(capturedCheckBodies[0]["ignore_skipped"] as? Bool, false)

        XCTAssertEqual(capturedCheckBodies[1]["source"] as? String, "github")
        XCTAssertEqual(capturedCheckBodies[1]["include_prereleases"] as? Bool, true)
        XCTAssertEqual(capturedCheckBodies[1]["ignore_skipped"] as? Bool, true)

        XCTAssertEqual(capturedApplyBody?["host_pid"] as? Int, 12345)
        XCTAssertEqual(capturedApplyBody?["app_bundle_path"] as? String, "/Applications/SWStudio.app")
        XCTAssertEqual(capturedApplyBody?["host_exe_path"] as? String, "")
    }
}
