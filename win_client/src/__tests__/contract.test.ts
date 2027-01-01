import { describe, expect, it } from "vitest";
import { inferMimeFromPath, parseBridgeError, parseFramedBinary } from "../api";
import {
  AI_ENGINE_OPTIONS,
  DEFAULT_BRIDGE_CONFIG,
  isTerminalJobStatus,
  resolveTaskStatusMeta,
  TASK_ITEM_KEYS,
} from "../types";

describe("studio bridge contract", () => {
  it("keeps exact 38-key TaskItem contract aligned with mac_client", () => {
    expect(TASK_ITEM_KEYS.length).toBe(38);
    expect(new Set(TASK_ITEM_KEYS).size).toBe(38);
    expect(TASK_ITEM_KEYS).toContain("stl_preview_path");
    expect(TASK_ITEM_KEYS).toContain("freshness");
    expect(TASK_ITEM_KEYS).toContain("qa_3d_score");
    expect(TASK_ITEM_KEYS).toContain("qa_2d_score");
    expect(TASK_ITEM_KEYS).toContain("updated_at");
  });

  it("defaults output_layout to sidecar", () => {
    expect(DEFAULT_BRIDGE_CONFIG.output_layout).toBe("sidecar");
  });

  it("supports the 4 canonical AI engines", () => {
    expect(AI_ENGINE_OPTIONS.map((o) => o.id)).toEqual([
      "antigravity_cli",
      "codex_cli",
      "gemini_api",
      "openai_api",
    ]);
  });

  it("classifies HTTP client errors as non-retriable", () => {
    const err404 = parseBridgeError("HTTP 404: job not found");
    expect(err404.statusCode).toBe(404);
    expect(err404.isNonRetriableClientError).toBe(true);

    const err429 = parseBridgeError("HTTP 429: rate limited");
    expect(err429.statusCode).toBe(429);
    expect(err429.isNonRetriableClientError).toBe(false);

    const err503 = parseBridgeError("HTTP 503: remote offline");
    expect(err503.statusCode).toBe(503);
    expect(err503.isNonRetriableClientError).toBe(false);
  });

  it("parses framed binary response preserving content type", () => {
    const ct = new TextEncoder().encode("model/stl");
    const payload = new Uint8Array([10, 20, 30, 40]);
    const buf = new ArrayBuffer(4 + ct.length + payload.length);
    const view = new DataView(buf);
    view.setUint32(0, ct.length, true);
    new Uint8Array(buf, 4, ct.length).set(ct);
    new Uint8Array(buf, 4 + ct.length, payload.length).set(payload);

    const parsed = parseFramedBinary(buf);
    expect(parsed.contentType).toBe("model/stl");
    expect(Array.from(parsed.bytes)).toEqual([10, 20, 30, 40]);
  });

  it("infers fallback MIME types from extension and detects terminal job status", () => {
    expect(inferMimeFromPath("/tmp/a.stl", "application/octet-stream")).toBe("model/stl");
    expect(inferMimeFromPath("/tmp/a.pdf", "application/octet-stream")).toBe("application/pdf");
    expect(inferMimeFromPath("/tmp/a.png", "image/png")).toBe("image/png");

    expect(isTerminalJobStatus("completed")).toBe(true);
    expect(isTerminalJobStatus("failed")).toBe(true);
    expect(isTerminalJobStatus("cancelled")).toBe(true);
    expect(isTerminalJobStatus("running")).toBe(false);
  });

  it("maps all 9 Chinese task statuses, Chinese QA statuses, and English aliases", () => {
    const chineseCases: Array<[string, string, string]> = [
      ["待识图", "待识图", "badge-pending"],
      ["识图中", "识图中", "badge-running"],
      ["已识图", "已识图", "badge-analyzed"],
      ["建模中", "建模中", "badge-running"],
      ["已完成", "已完成", "badge-done"],
      ["质检通过", "质检通过", "badge-qa-pass"],
      ["质检未通过", "质检未通过", "badge-qa-fail"],
      ["失败", "失败", "badge-error"],
      ["非零件图", "非零件图", "badge-nonpart"],
    ];
    for (const [status, expectedLabel, expectedClass] of chineseCases) {
      expect(resolveTaskStatusMeta({ status, qa_status: "", is_non_part: false })).toEqual({
        label: expectedLabel,
        className: expectedClass,
      });
    }

    expect(resolveTaskStatusMeta({ status: "已完成", qa_status: "质检通过", is_non_part: false })).toEqual({
      label: "质检通过",
      className: "badge-qa-pass",
    });
    expect(resolveTaskStatusMeta({ status: "已完成", qa_status: "质检未通过", is_non_part: false })).toEqual({
      label: "质检未通过",
      className: "badge-qa-fail",
    });
    expect(resolveTaskStatusMeta({ status: "built", qa_status: "passed", is_non_part: false })).toEqual({
      label: "质检通过",
      className: "badge-qa-pass",
    });
    expect(resolveTaskStatusMeta({ status: "spec_ready", qa_status: "", is_non_part: false })).toEqual({
      label: "已识图",
      className: "badge-analyzed",
    });
    expect(resolveTaskStatusMeta({ status: "qa_running", qa_status: "", is_non_part: false })).toEqual({
      label: "质检中",
      className: "badge-running",
    });
    expect(resolveTaskStatusMeta({ status: "待识图", qa_status: "", is_non_part: true })).toEqual({
      label: "非零件图",
      className: "badge-nonpart",
    });
  });
});
