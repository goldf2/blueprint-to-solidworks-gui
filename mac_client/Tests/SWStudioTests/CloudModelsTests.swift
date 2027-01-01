import Foundation
import XCTest
@testable import SWStudioCore

private final class CloudMockURLProtocol: URLProtocol {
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

final class CloudModelsTests: XCTestCase {
    override func tearDown() {
        CloudMockURLProtocol.requestHandler = nil
        super.tearDown()
    }

    func testBridgeConfigBackwardCompatDefaultsAndOmitsAccessTokenOnEncode() throws {
        let legacyJSON = """
        {
          "sw_remote_url": "http://192.168.1.50:8765",
          "output_layout": "sidecar",
          "ai_engine": "antigravity_cli",
          "cloud_access_token": "secret-token-must-not-be-encoded"
        }
        """
        let decoded = try JSONDecoder().decode(BridgeConfigDTO.self, from: Data(legacyJSON.utf8))
        XCTAssertEqual(decoded.swExecutionMode, "remote")
        XCTAssertEqual(decoded.cloudRelayUrl, "https://sw.oaktechz.com")
        XCTAssertEqual(decoded.cloudUserId, "")
        XCTAssertEqual(decoded.cloudUserName, "")
        XCTAssertEqual(decoded.cloudUserEmail, "")
        XCTAssertEqual(decoded.cloudNodeId, "")
        XCTAssertEqual(decoded.swRemoteUrl, "http://192.168.1.50:8765")

        let encodedData = try JSONEncoder().encode(decoded)
        let dict = try XCTUnwrap(JSONSerialization.jsonObject(with: encodedData) as? [String: Any])
        XCTAssertNil(dict["cloud_access_token"])
        XCTAssertEqual(dict["sw_execution_mode"] as? String, "remote")
        XCTAssertEqual(dict["cloud_relay_url"] as? String, "https://sw.oaktechz.com")
        XCTAssertEqual(dict["cloud_node_id"] as? String, "")
    }

    func testCloudStatusResponseDecodingLoggedInAndLoggedOut() throws {
        let loggedInJSON = """
        {
          "logged_in": true,
          "relay_url": "https://sw.oaktechz.com",
          "user": {
            "user_id": "oaktech/alice",
            "display_name": "Alice",
            "email": "alice@example.com",
            "owner": "oaktech",
            "name": "alice",
            "avatar": "https://cdn.example.com/a.png"
          },
          "selected_node_id": "win-workstation-01",
          "share_local_sw": true,
          "share_supported": true,
          "share_status": {
            "running": true,
            "connected": true,
            "node_id": "win-workstation-01",
            "display_name": "Office PC",
            "last_error": "",
            "running_jobs": 1,
            "completed_jobs": 4,
            "failed_jobs": 0
          }
        }
        """
        let status = try JSONDecoder().decode(CloudStatusResponse.self, from: Data(loggedInJSON.utf8))
        XCTAssertTrue(status.loggedIn)
        XCTAssertEqual(status.relayUrl, "https://sw.oaktechz.com")
        XCTAssertEqual(status.user?.userId, "oaktech/alice")
        XCTAssertEqual(status.user?.displayName, "Alice")
        XCTAssertEqual(status.user?.email, "alice@example.com")
        XCTAssertEqual(status.user?.owner, "oaktech")
        XCTAssertEqual(status.user?.name, "alice")
        XCTAssertEqual(status.user?.avatar, "https://cdn.example.com/a.png")
        XCTAssertEqual(status.selectedNodeId, "win-workstation-01")
        XCTAssertTrue(status.shareLocalSw)
        XCTAssertTrue(status.shareSupported)
        XCTAssertEqual(status.shareStatus?.running, true)
        XCTAssertEqual(status.shareStatus?.connected, true)
        XCTAssertEqual(status.shareStatus?.completedJobs, 4)

        let loggedOutJSON = """
        {
          "logged_in": false,
          "relay_url": "https://sw.oaktechz.com",
          "user": null,
          "selected_node_id": ""
        }
        """
        let outStatus = try JSONDecoder().decode(CloudStatusResponse.self, from: Data(loggedOutJSON.utf8))
        XCTAssertFalse(outStatus.loggedIn)
        XCTAssertNil(outStatus.user)
        XCTAssertFalse(outStatus.shareLocalSw)
        XCTAssertNil(outStatus.shareStatus)
    }

    func testCloudNodeDTODecodingAndLabelFallback() throws {
        let fullNodeJSON = """
        {
          "node_id": "sw-win-01",
          "hostname": "WIN-CAD-01",
          "display_name": "Design Station",
          "platform": "windows",
          "app_version": "1.4.0",
          "protocol_version": "1.1",
          "sw_connected": true,
          "sw_message": "SOLIDWORKS 2024",
          "parallel": 2,
          "running_jobs": 1,
          "queued_jobs": 3,
          "online": true,
          "last_seen_at": 1735776000.5,
          "capabilities": {
            "stl_preview": true,
            "dwg_ingest": true,
            "parallel_max": 2,
            "relay_ready": true
          }
        }
        """
        let node = try JSONDecoder().decode(CloudNodeDTO.self, from: Data(fullNodeJSON.utf8))
        XCTAssertEqual(node.id, "sw-win-01")
        XCTAssertEqual(node.label, "Design Station")
        XCTAssertEqual(node.hostname, "WIN-CAD-01")
        XCTAssertEqual(node.platform, "windows")
        XCTAssertEqual(node.appVersion, "1.4.0")
        XCTAssertEqual(node.protocolVersion, "1.1")
        XCTAssertTrue(node.swConnected)
        XCTAssertEqual(node.swMessage, "SOLIDWORKS 2024")
        XCTAssertEqual(node.parallel, 2)
        XCTAssertEqual(node.runningJobs, 1)
        XCTAssertEqual(node.queuedJobs, 3)
        XCTAssertTrue(node.online)
        XCTAssertEqual(node.lastSeenAt, 1735776000.5)
        XCTAssertEqual(node.capabilities?.stlPreview, true)
        XCTAssertEqual(node.capabilities?.parallelMax, 2)

        let minimalNode = try JSONDecoder().decode(
            CloudNodeDTO.self,
            from: Data(#"{"node_id":"sw-fallback","hostname":"CAD-HOST"}"#.utf8)
        )
        XCTAssertEqual(minimalNode.label, "CAD-HOST")
        XCTAssertFalse(minimalNode.online)
        XCTAssertEqual(minimalNode.parallel, 1)
    }

    func testCloudLoginStartAndPollDecoding() throws {
        let startJSON = """
        {
          "login_id": "login_123",
          "poll_secret": "sec_abc",
          "auth_url": "https://auth.example.com/login/oauth/authorize?client_id=x",
          "expires_in": 300,
          "relay_url": "https://sw.oaktechz.com"
        }
        """
        let start = try JSONDecoder().decode(CloudLoginStartResponse.self, from: Data(startJSON.utf8))
        XCTAssertEqual(start.loginId, "login_123")
        XCTAssertEqual(start.pollSecret, "sec_abc")
        XCTAssertEqual(start.authUrl, "https://auth.example.com/login/oauth/authorize?client_id=x")
        XCTAssertEqual(start.expiresIn, 300)
        XCTAssertEqual(start.relayUrl, "https://sw.oaktechz.com")

        let pendingJSON = #"{"status":"pending","user":null,"nodes":[],"selected_node_id":""}"#
        let pending = try JSONDecoder().decode(CloudLoginPollResponse.self, from: Data(pendingJSON.utf8))
        XCTAssertEqual(pending.status, "pending")
        XCTAssertNil(pending.user)
        XCTAssertTrue(pending.nodes.isEmpty)
        XCTAssertEqual(pending.error, "")

        let completedJSON = """
        {
          "status": "completed",
          "user": {
            "user_id": "oaktech/bob",
            "display_name": "Bob",
            "email": "bob@example.com"
          },
          "nodes": [
            {
              "node_id": "win-bob-1",
              "hostname": "BOB-PC",
              "display_name": "Bob CAD",
              "online": true,
              "sw_connected": true
            }
          ],
          "selected_node_id": "win-bob-1",
          "config": {
            "sw_execution_mode": "cloud",
            "cloud_relay_url": "https://sw.oaktechz.com",
            "cloud_user_id": "oaktech/bob",
            "cloud_user_name": "Bob",
            "cloud_user_email": "bob@example.com",
            "cloud_node_id": "win-bob-1"
          }
        }
        """
        let completed = try JSONDecoder().decode(CloudLoginPollResponse.self, from: Data(completedJSON.utf8))
        XCTAssertEqual(completed.status, "completed")
        XCTAssertEqual(completed.user?.displayName, "Bob")
        XCTAssertEqual(completed.nodes.count, 1)
        XCTAssertEqual(completed.selectedNodeId, "win-bob-1")
        XCTAssertEqual(completed.config?.swExecutionMode, "cloud")
        XCTAssertEqual(completed.config?.cloudNodeId, "win-bob-1")

        let failedJSON = #"{"status":"expired","error":"session expired"}"#
        let failed = try JSONDecoder().decode(CloudLoginPollResponse.self, from: Data(failedJSON.utf8))
        XCTAssertEqual(failed.status, "expired")
        XCTAssertEqual(failed.error, "session expired")
    }

    func testCloudNodesSelectAndLogoutResponses() throws {
        let nodesJSON = """
        {
          "ok": true,
          "nodes": [{"node_id": "win-01", "display_name": "Node 1", "online": true}],
          "selected_node_id": "win-01",
          "error": ""
        }
        """
        let nodesResp = try JSONDecoder().decode(CloudNodesResponse.self, from: Data(nodesJSON.utf8))
        XCTAssertTrue(nodesResp.ok)
        XCTAssertEqual(nodesResp.nodes.count, 1)
        XCTAssertEqual(nodesResp.selectedNodeId, "win-01")

        let selectJSON = """
        {
          "ok": true,
          "config": {
            "sw_execution_mode": "cloud",
            "cloud_node_id": "win-01"
          },
          "probe": {
            "ok": true,
            "url": "https://sw.oaktechz.com/relay/v1/nodes/win-01",
            "latency_ms": 42.5,
            "health": {
              "ok": true,
              "sw_connected": true,
              "hostname": "WIN-01"
            },
            "error": ""
          }
        }
        """
        let selectResp = try JSONDecoder().decode(CloudSelectNodeResponse.self, from: Data(selectJSON.utf8))
        XCTAssertTrue(selectResp.ok)
        XCTAssertEqual(selectResp.config?.cloudNodeId, "win-01")
        XCTAssertEqual(selectResp.probe?.latencyMs, 42.5)
        XCTAssertEqual(selectResp.probe?.health?.swConnected, true)

        let logoutJSON = """
        {
          "ok": true,
          "status": {
            "logged_in": false,
            "relay_url": "https://sw.oaktechz.com",
            "user": null,
            "selected_node_id": ""
          },
          "config": {
            "sw_execution_mode": "cloud",
            "cloud_user_id": "",
            "cloud_node_id": ""
          }
        }
        """
        let logoutResp = try JSONDecoder().decode(CloudLogoutResponse.self, from: Data(logoutJSON.utf8))
        XCTAssertTrue(logoutResp.ok)
        XCTAssertEqual(logoutResp.status?.loggedIn, false)
        XCTAssertEqual(logoutResp.config?.cloudNodeId, "")
    }

    func testBridgeClientCloudEndpoints() async throws {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [CloudMockURLProtocol.self]
        let session = URLSession(configuration: config)
        let client = try BridgeClient(port: 54322, token: "cloud-tok", session: session)

        var seenPaths: [String] = []
        CloudMockURLProtocol.requestHandler = { request in
            XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer cloud-tok")
            let path = request.url?.path ?? ""
            seenPaths.append("\(request.httpMethod ?? "") \(path)")
            let body: Data
            switch path {
            case "/local/cloud/status":
                body = Data(#"{"logged_in":false,"relay_url":"https://sw.oaktechz.com","user":null,"selected_node_id":""}"#.utf8)
            case "/local/cloud/login/start":
                body = Data(#"{"login_id":"l1","poll_secret":"s1","auth_url":"https://sw.oaktechz.com/auth","expires_in":300,"relay_url":"https://sw.oaktechz.com"}"#.utf8)
            case "/local/cloud/login/poll":
                body = Data(#"{"status":"pending","nodes":[],"selected_node_id":""}"#.utf8)
            case "/local/cloud/nodes":
                body = Data(#"{"ok":true,"nodes":[],"selected_node_id":"","error":""}"#.utf8)
            case "/local/cloud/nodes/select":
                body = Data(#"{"ok":true,"config":{"sw_execution_mode":"cloud","cloud_node_id":"win-1"},"probe":{"ok":true,"url":"https://sw.oaktechz.com","error":""}}"#.utf8)
            case "/local/cloud/logout":
                body = Data(#"{"ok":true}"#.utf8)
            default:
                body = Data(#"{"error":"unexpected"}"#.utf8)
            }
            let resp = HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
            return (resp, body)
        }

        let st = try await client.cloudStatus()
        XCTAssertFalse(st.loggedIn)
        let start = try await client.startCloudLogin(relayUrl: "https://sw.oaktechz.com")
        XCTAssertEqual(start.loginId, "l1")
        let poll = try await client.pollCloudLogin(loginId: "l1", pollSecret: "s1", relayUrl: "https://sw.oaktechz.com")
        XCTAssertEqual(poll.status, "pending")
        let nodes = try await client.listCloudNodes()
        XCTAssertTrue(nodes.ok)
        let selected = try await client.selectCloudNode(nodeId: "win-1")
        XCTAssertTrue(selected.ok)
        let logout = try await client.logoutCloud()
        XCTAssertTrue(logout.ok)

        XCTAssertEqual(seenPaths, [
            "GET /local/cloud/status",
            "POST /local/cloud/login/start",
            "POST /local/cloud/login/poll",
            "GET /local/cloud/nodes",
            "POST /local/cloud/nodes/select",
            "POST /local/cloud/logout"
        ])
    }
}
