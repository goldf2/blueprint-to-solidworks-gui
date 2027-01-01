import XCTest
@testable import SWStudioCore

final class PairingParserTests: XCTestCase {
    func testParseValidJSONPayload() throws {
        let payload = #"  {"url": "http://192.168.1.50:8765/", "token": "  secret-tok-123  "}  "#
        let creds = try PairingParser.parse(payload)
        XCTAssertEqual(creds.url, "http://192.168.1.50:8765")
        XCTAssertEqual(creds.token, "secret-tok-123")
    }

    func testParseValidJSONWithoutToken() throws {
        let creds = try PairingParser.parse(#"{"url": "https://sw.example.com"}"#)
        XCTAssertEqual(creds.url, "https://sw.example.com")
        XCTAssertEqual(creds.token, "")
    }

    func testParseValidDeepLinkPayload() throws {
        let payload = "bp2sw://remote?url=http%3A%2F%2F10.0.0.8%3A8765%2F&token=abc%2B123%3D"
        let creds = try PairingParser.parse(payload)
        XCTAssertEqual(creds.url, "http://10.0.0.8:8765")
        XCTAssertEqual(creds.token, "abc+123=")
    }

    func testParseValidIPv6URLs() throws {
        let withPort = try PairingParser.parse(#"{"url": "http://[2001:db8::1]:8765", "token": "t"}"#)
        XCTAssertEqual(withPort.url, "http://[2001:db8::1]:8765")

        let withoutPort = try PairingParser.parse(#"{"url": "https://[2001:db8::1]/", "token": "t"}"#)
        XCTAssertEqual(withoutPort.url, "https://[2001:db8::1]")
    }

    func testRejectsEmptyAndControlCharacters() {
        XCTAssertThrowsError(try PairingParser.parse("   ")) { error in
            XCTAssertEqual(error as? PairingError, .emptyInput)
        }
        XCTAssertThrowsError(try PairingParser.parse("bp2sw://remote?url=http://127.0.0.1:8765\n&token=a")) { error in
            guard case .controlCharacters = error as? PairingError else {
                return XCTFail("Expected controlCharacters, got \(error)")
            }
        }
        XCTAssertThrowsError(try PairingParser.parse("{\"url\": \"http://127.0.0.1:8765\", \"token\": \"a\\r\\nb\"}")) { error in
            guard case .controlCharacters = error as? PairingError else {
                return XCTFail("Expected controlCharacters, got \(error)")
            }
        }
    }

    func testRejectsInvalidURLsAndPorts() {
        let badPayloads = [
            #"{"url": "ftp://127.0.0.1:8765", "token": "t"}"#,
            #"{"url": "http://", "token": "t"}"#,
            #"{"url": "http://127.0.0.1:8765 bad", "token": "t"}"#,
            #"{"url": "http://127.0.0.1:abc", "token": "t"}"#,
            #"{"url": "http://127.0.0.1:99999", "token": "t"}"#,
            #"{"url": "http://127.0.0.1:", "token": "t"}"#
        ]
        for payload in badPayloads {
            XCTAssertThrowsError(try PairingParser.parse(payload), "Should reject \(payload)")
        }
    }

    func testRejectsDuplicateParamsAndBadDeepLink() {
        XCTAssertThrowsError(
            try PairingParser.parse("bp2sw://remote?url=http://a:1&url=http://b:2&token=x")
        ) { error in
            XCTAssertEqual(error as? PairingError, .duplicateQueryParameter(name: "url"))
        }

        XCTAssertThrowsError(
            try PairingParser.parse("bp2sw://remote?url=http://a:1&token=x&token=y")
        ) { error in
            XCTAssertEqual(error as? PairingError, .duplicateQueryParameter(name: "token"))
        }

        XCTAssertThrowsError(
            try PairingParser.parse("bp2sw://remote?token=x")
        ) { error in
            XCTAssertEqual(error as? PairingError, .missingQueryParameter(name: "url"))
        }

        XCTAssertThrowsError(
            try PairingParser.parse("bp2sw://other?url=http://a:1")
        ) { error in
            XCTAssertEqual(error as? PairingError, .invalidSchemeOrFormat)
        }
    }

    func testRejectsNonStringJSONFields() {
        XCTAssertThrowsError(try PairingParser.parse(#"{"url": 123, "token": "t"}"#)) { error in
            XCTAssertEqual(error as? PairingError, .invalidJSONType(field: "url"))
        }
        XCTAssertThrowsError(try PairingParser.parse(#"{"url": "http://127.0.0.1:8765", "token": 456}"#)) { error in
            XCTAssertEqual(error as? PairingError, .invalidJSONType(field: "token"))
        }
    }
}
