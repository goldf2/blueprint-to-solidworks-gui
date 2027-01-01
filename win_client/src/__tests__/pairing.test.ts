import { describe, expect, it } from "vitest";
import { PairingError, parsePairingPayload, validateRemoteUrl } from "../pairing";

describe("pairing parser", () => {
  it("parses valid JSON pairing payload", () => {
    const res = parsePairingPayload('{"url": "http://192.168.1.20:8765/", "token": "abc-123"}');
    expect(res).toEqual({ url: "http://192.168.1.20:8765", token: "abc-123" });
  });

  it("parses valid bp2sw://remote deep link", () => {
    const res = parsePairingPayload(
      "bp2sw://remote?url=https%3A%2F%2Fsw.example.com%3A9443%2F&token=tok_xyz"
    );
    expect(res).toEqual({ url: "https://sw.example.com:9443", token: "tok_xyz" });
  });

  it("allows missing token in JSON and deep link", () => {
    expect(parsePairingPayload('{"url": "http://10.0.0.2:8765"}')).toEqual({
      url: "http://10.0.0.2:8765",
      token: "",
    });
    expect(parsePairingPayload("bp2sw://remote?url=http%3A%2F%2F10.0.0.2%3A8765")).toEqual({
      url: "http://10.0.0.2:8765",
      token: "",
    });
  });

  it("rejects empty input, non-http schemes, missing host, bad ports", () => {
    expect(() => parsePairingPayload("   ")).toThrow(PairingError);
    expect(() => validateRemoteUrl("ftp://192.168.1.1:21")).toThrow(PairingError);
    expect(() => validateRemoteUrl("http://")).toThrow(PairingError);
    expect(() => validateRemoteUrl("http://192.168.1.1:99999")).toThrow(PairingError);
    expect(() => validateRemoteUrl("http://192.168.1.1:0")).toThrow(PairingError);
    expect(() => validateRemoteUrl("http://192.168.1.1:abc")).toThrow(PairingError);
  });

  it("rejects control chars, whitespace, duplicate params, and non-string fields", () => {
    expect(() => validateRemoteUrl("http://192.168.1.1:8765/a b")).toThrow(PairingError);
    expect(() => parsePairingPayload('{"url":"http://10.0.0.1:8765\\n","token":"x"}')).toThrow(
      PairingError
    );
    expect(() => parsePairingPayload('{"url":"http://10.0.0.1:8765","token":"bad\\u0007"}')).toThrow(
      PairingError
    );
    expect(() => parsePairingPayload('{"url": 123, "token": "ok"}')).toThrow(PairingError);
    expect(() => parsePairingPayload('{"url": "http://10.0.0.1:8765", "token": 99}')).toThrow(
      PairingError
    );
    expect(() =>
      parsePairingPayload("bp2sw://remote?url=http%3A%2F%2Fa%3A8765&url=http%3A%2F%2Fb%3A8765")
    ).toThrow(PairingError);
    expect(() =>
      parsePairingPayload("bp2sw://remote?url=http%3A%2F%2Fa%3A8765&token=1&token=2")
    ).toThrow(PairingError);
  });

  it("rejects wrong bp2sw host/path and non-object JSON", () => {
    expect(() => parsePairingPayload("bp2sw://other?url=http://10.0.0.1")).toThrow(PairingError);
    expect(() => parsePairingPayload("bp2sw://remote/extra?url=http://10.0.0.1")).toThrow(
      PairingError
    );
    expect(() => parsePairingPayload("[1,2,3]")).toThrow(PairingError);
  });
});
