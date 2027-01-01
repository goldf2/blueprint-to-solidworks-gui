import Foundation
import XCTest
@testable import SWStudioCore

private final class MockURLProtocol: URLProtocol {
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

final class ModelsAndBridgeTests: XCTestCase {
    override func tearDown() {
        MockURLProtocol.requestHandler = nil
        super.tearDown()
    }

    func testTaskItemDecodesFullContractAndToleratesMissingOptionals() throws {
        let fullJSON = """
        {
          "id": "task-1",
          "source_path": "/tmp/part.pdf",
          "filename": "part.pdf",
          "drawing_number": "DWG-001",
          "part_name": "支架",
          "material": "Q235B",
          "source_kind": "pdf",
          "status": "built",
          "freshness": "fresh",
          "rotation_deg": 90,
          "is_non_part": false,
          "output_layout": "per_file_folder",
          "output_dir": "/tmp/part",
          "sidecar_path": "/tmp/part/part.bp2sw.json",
          "preview_blueprint_path": "/tmp/part/.preview/bp.png",
          "preview_3d_path": "/tmp/part/.preview/3d.png",
          "preview_3d_back_path": "/tmp/part/.preview/3d_back.png",
          "preview_drw_path": "/tmp/part/.preview/drw.png",
          "stl_preview_path": "/tmp/part/.preview/model.stl",
          "pdf_path": "/tmp/part/part.pdf",
          "part_path": "/tmp/part/part.SLDPRT",
          "step_path": "/tmp/part/part.STEP",
          "drawing_path": "/tmp/part/part.SLDDRW",
          "dwg_path": "/tmp/part/part.dwg",
          "theoretical_mass_kg": 1.25,
          "calculated_mass_kg": 1.22,
          "mass_diff_pct": -2.4,
          "warnings": ["check chamfer"],
          "spec_json": "{}",
          "custom_script": "",
          "qa_status": "pass",
          "qa_score": 92,
          "qa_3d_score": 94,
          "qa_2d_score": 89,
          "qa_summary": "Looks good",
          "qa_issues": [{"description": "Minor text overlap"}],
          "notes": "urgent",
          "updated_at": "2027-01-01T00:00:00Z"
        }
        """
        let task = try JSONDecoder().decode(TaskItem.self, from: Data(fullJSON.utf8))
        XCTAssertEqual(task.id, "task-1")
        XCTAssertEqual(task.drawingNumber, "DWG-001")
        XCTAssertEqual(task.displayTitle, "支架")
        XCTAssertEqual(task.rotationDeg, 90)
        XCTAssertEqual(task.theoreticalMassKg, 1.25)
        XCTAssertEqual(task.calculatedMassKg, 1.22)
        XCTAssertEqual(task.massDiffPct, -2.4)
        XCTAssertEqual(task.qaScore, 92)
        XCTAssertEqual(task.qaIssues.count, 1)
        XCTAssertEqual(task.qaIssues[0].severity, "info")
        XCTAssertEqual(task.qaIssues[0].description, "Minor text overlap")

        let minimalJSON = #"{"source_path": "/tmp/min.png"}"#
        let minTask = try JSONDecoder().decode(TaskItem.self, from: Data(minimalJSON.utf8))
        XCTAssertEqual(minTask.id, "/tmp/min.png")
        XCTAssertEqual(minTask.filename, "min.png")
        XCTAssertEqual(minTask.status, "pending")
        XCTAssertEqual(minTask.outputLayout, "per_file_folder")
    }

    func testRemoteHealthTolerantDecoding() throws {
        let json = """
        {
          "ok": true,
          "url": "http://192.168.1.9:8765",
          "latency_ms": 12.5,
          "health": {
            "ok": true,
            "sw_connected": true,
            "hostname": "WIN-SW01",
            "capabilities": {
              "stl_preview": true,
              "parallel_max": 3
            }
          }
        }
        """
        let probe = try JSONDecoder().decode(RemoteProbeResponse.self, from: Data(json.utf8))
        XCTAssertTrue(probe.ok)
        XCTAssertEqual(probe.latencyMs, 12.5)
        XCTAssertEqual(probe.health?.hostname, "WIN-SW01")
        XCTAssertEqual(probe.health?.swConnected, true)
        XCTAssertEqual(probe.health?.capabilities?.stlPreview, true)
        XCTAssertEqual(probe.health?.capabilities?.dwgIngest, false)
        XCTAssertEqual(probe.health?.capabilities?.parallelMax, 3)
    }

    func testBridgeConfigRoundTripKeys() throws {
        let cfg = BridgeConfigDTO(
            swRemoteUrl: "http://10.0.0.2:8765",
            swRemoteToken: "tok",
            outputLayout: OutputLayout.flatAlongside.rawValue,
            exportDwg: true,
            aiEngine: "codex_cli",
            model: "auto",
            autoQaAfterSw: false
        )
        let data = try JSONEncoder().encode(cfg)
        let dict = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(dict["sw_remote_url"] as? String, "http://10.0.0.2:8765")
        XCTAssertEqual(dict["output_layout"] as? String, "flat_alongside")
        XCTAssertEqual(dict["export_dwg"] as? Bool, true)
        XCTAssertEqual(dict["ai_engine"] as? String, "codex_cli")
        XCTAssertEqual(dict["auto_qa_after_sw"] as? Bool, false)

        let decoded = try JSONDecoder().decode(BridgeConfigDTO.self, from: data)
        XCTAssertEqual(decoded, cfg)
    }

    func testParseReadyLineValidAndInvalid() throws {
        let hs = try BridgeProcessManager.parseReadyLine(#"READY {"port": 51234, "token": "abc-xyz", "pid": 4242}"#)
        XCTAssertEqual(hs, ReadyHandshake(port: 51234, token: "abc-xyz", pid: 4242))

        XCTAssertThrowsError(try BridgeProcessManager.parseReadyLine(#"INFO {"port": 51234}"#))
        XCTAssertThrowsError(try BridgeProcessManager.parseReadyLine(#"READY {"port": 0, "token": "abc", "pid": 1}"#))
        XCTAssertThrowsError(try BridgeProcessManager.parseReadyLine(#"READY {"port": 8080, "token": "", "pid": 1}"#))
    }

    func testDiscoverRepoRootRequiresStudioBridgeFile() throws {
        let fm = FileManager.default
        let tmpRoot = fm.temporaryDirectory.appendingPathComponent("swstudio-root-\(UUID().uuidString)")
        defer { try? fm.removeItem(at: tmpRoot) }

        let bp2swDir = tmpRoot.appendingPathComponent("bp2sw")
        try fm.createDirectory(at: bp2swDir, withIntermediateDirectories: true)
        try Data().write(to: bp2swDir.appendingPathComponent("__init__.py"))

        // Without studio_bridge.py, discovery must return nil.
        XCTAssertNil(
            BridgeProcessManager.discoverRepoRoot(
                environment: ["BP2SW_REPO_ROOT": tmpRoot.path],
                currentDirectoryPath: tmpRoot.path,
                executableURL: nil,
                bundleURL: nil
            )
        )

        // Adding studio_bridge.py makes it a valid repo root.
        try Data().write(to: bp2swDir.appendingPathComponent("studio_bridge.py"))
        let found = BridgeProcessManager.discoverRepoRoot(
            environment: ["BP2SW_REPO_ROOT": tmpRoot.path],
            currentDirectoryPath: tmpRoot.path,
            executableURL: nil,
            bundleURL: nil
        )
        XCTAssertEqual(found?.standardizedFileURL.path, tmpRoot.standardizedFileURL.path)
    }

    func testBridgeClientAuthHeaderQueryAndErrorDecoding() async throws {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [MockURLProtocol.self]
        let session = URLSession(configuration: config)
        let client = try BridgeClient(port: 54321, token: "my-secret", session: session)

        MockURLProtocol.requestHandler = { request in
            XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer my-secret")
            XCTAssertEqual(request.url?.path, "/local/jobs/job-9")
            XCTAssertEqual(request.url?.query, "log_offset=4")
            let body = Data(#"{"job_id":"job-9","kind":"build","source_path":"/a.pdf","status":"running","logs":["hi"],"next_log_offset":5,"error":""}"#.utf8)
            let resp = HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
            return (resp, body)
        }

        let job = try await client.pollJob(jobId: "job-9", logOffset: 4)
        XCTAssertEqual(job.jobId, "job-9")
        XCTAssertEqual(job.nextLogOffset, 5)
        XCTAssertEqual(job.logs, ["hi"])

        MockURLProtocol.requestHandler = { request in
            let body = Data(#"{"error":"remote unavailable"}"#.utf8)
            let resp = HTTPURLResponse(url: request.url!, statusCode: 503, httpVersion: nil, headerFields: nil)!
            return (resp, body)
        }

        do {
            _ = try await client.health()
            XCTFail("Expected HTTP 503 error")
        } catch let error as BridgeError {
            XCTAssertEqual(error, .httpError(statusCode: 503, message: "remote unavailable"))
        }
    }

    func testNormalizedRemoteProbeContractAndSupportedEngines() throws {
        let json = """
        {
          "ok": true,
          "url": "http://127.0.0.1:8765",
          "latency_ms": 1.4,
          "health": {
            "ok": true,
            "app_version": "1.3.3-rc.4",
            "protocol_version": "1.1",
            "server_mode": "standalone",
            "sw_connected": false,
            "sw_message": "SolidWorks not running",
            "busy": false,
            "parallel": true,
            "queued_jobs": 0,
            "running_jobs": 0,
            "hostname": "win-sw",
            "capabilities": {
              "stl_preview": true,
              "dwg_ingest": true,
              "parallel_max": 4,
              "relay_ready": true
            }
          },
          "error": ""
        }
        """
        let probe = try JSONDecoder().decode(RemoteProbeResponse.self, from: Data(json.utf8))
        XCTAssertTrue(probe.ok)
        XCTAssertEqual(probe.url, "http://127.0.0.1:8765")
        XCTAssertEqual(probe.latencyMs, 1.4)
        XCTAssertEqual(probe.error, "")

        let health = try XCTUnwrap(probe.health)
        XCTAssertTrue(health.ok)
        XCTAssertEqual(health.appVersion, "1.3.3-rc.4")
        XCTAssertEqual(health.protocolVersion, "1.1")
        XCTAssertEqual(health.serverMode, "standalone")
        XCTAssertFalse(health.swConnected)
        XCTAssertFalse(health.busy)
        XCTAssertTrue(health.parallel)
        XCTAssertEqual(health.queuedJobs, 0)
        XCTAssertEqual(health.runningJobs, 0)
        XCTAssertEqual(health.hostname, "win-sw")

        let caps = try XCTUnwrap(health.capabilities)
        XCTAssertTrue(caps.stlPreview)
        XCTAssertTrue(caps.dwgIngest)
        XCTAssertEqual(caps.parallelMax, 4)
        XCTAssertTrue(caps.relayReady)

        let engineIDs = AIEngineOption.all.map(\.id)
        XCTAssertEqual(Set(engineIDs), ["antigravity_cli", "codex_cli", "gemini_api", "openai_api"])
        XCTAssertFalse(engineIDs.contains("antigravity_bridge"))
    }

    func testDiscoverBundledSidecarFromResourcesAndExecutableSibling() throws {
        let fm = FileManager.default
        let tmpApp = fm.temporaryDirectory.appendingPathComponent("swstudio-app-\(UUID().uuidString).app")
        defer { try? fm.removeItem(at: tmpApp) }

        let macOSDir = tmpApp.appendingPathComponent("Contents/MacOS")
        let sidecarDir = tmpApp.appendingPathComponent("Contents/Resources/studio_bridge")
        try fm.createDirectory(at: macOSDir, withIntermediateDirectories: true)
        try fm.createDirectory(at: sidecarDir, withIntermediateDirectories: true)

        let fakeExec = macOSDir.appendingPathComponent("SWStudioApp")
        let sidecar = sidecarDir.appendingPathComponent("bp2sw-studio-bridge")
        try Data("#!/bin/sh\n".utf8).write(to: sidecar)

        // Non-executable file must not be picked.
        try fm.setAttributes([.posixPermissions: 0o644], ofItemAtPath: sidecar.path)
        XCTAssertNil(
            BridgeProcessManager.discoverBundledSidecar(
                resourceURL: tmpApp.appendingPathComponent("Contents/Resources"),
                executableURL: fakeExec,
                fileManager: fm
            )
        )

        // Executable sidecar in resourceURL is discovered.
        try fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: sidecar.path)
        let viaResource = BridgeProcessManager.discoverBundledSidecar(
            resourceURL: tmpApp.appendingPathComponent("Contents/Resources"),
            executableURL: nil,
            fileManager: fm
        )
        XCTAssertEqual(viaResource?.standardizedFileURL.path, sidecar.standardizedFileURL.path)

        // Executable sidecar via ../Resources relative to executableURL is discovered.
        let viaSibling = BridgeProcessManager.discoverBundledSidecar(
            resourceURL: nil,
            executableURL: fakeExec,
            fileManager: fm
        )
        XCTAssertEqual(viaSibling?.standardizedFileURL.path, sidecar.standardizedFileURL.path)
    }
}
