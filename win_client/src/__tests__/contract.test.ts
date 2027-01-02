import { describe, expect, it } from "vitest";
import { inferMimeFromPath, parseBridgeError, parseFramedBinary } from "../api";
import {
  AI_ENGINE_OPTIONS,
  cloudNodeDisplayName,
  DEFAULT_BRIDGE_CONFIG,
  ENGINE_MODEL_PRESETS,
  formatCloudShareStatus,
  formatUpdateSourceLabel,
  isNonRasterBlueprintPath,
  isTerminalJobStatus,
  resolveTaskStatusMeta,
  resolveTopNodePill,
  sanitizeBridgeConfig,
  TASK_ITEM_KEYS,
  type CloudNode,
  type CloudStatusResponse,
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

  it("defaults new workspace and concurrency config fields and sanitizes them", () => {
    expect(DEFAULT_BRIDGE_CONFIG.output_dir).toBe("");
    expect(DEFAULT_BRIDGE_CONFIG.max_ai_workers).toBe(3);
    expect(DEFAULT_BRIDGE_CONFIG.recent_input_dirs).toEqual([]);
    expect(DEFAULT_BRIDGE_CONFIG.last_workspace_paths).toEqual([]);

    const sanitized = sanitizeBridgeConfig({
      output_dir: "  D:\\SWOut  ",
      max_ai_workers: 99,
      recent_input_dirs: [
        "C:\\a",
        "C:\\a",
        "",
        123 as unknown as string,
        ...Array.from({ length: 15 }, (_, i) => `C:\\dir${i}`),
      ],
      last_workspace_paths: [
        "  D:\\p1.wmf  ",
        "D:\\p1.wmf",
        null as unknown as string,
        ...Array.from({ length: 210 }, (_, i) => `D:\\f${i}.pdf`),
      ],
    });
    expect(sanitized.output_dir).toBe("D:\\SWOut");
    expect(sanitized.max_ai_workers).toBe(6);
    expect(sanitized.recent_input_dirs.length).toBe(10);
    expect(sanitized.recent_input_dirs[0]).toBe("C:\\a");
    expect(sanitized.last_workspace_paths.length).toBe(200);
    expect(sanitized.last_workspace_paths[0]).toBe("D:\\p1.wmf");

    expect(sanitizeBridgeConfig({ max_ai_workers: 0 }).max_ai_workers).toBe(1);
    expect(sanitizeBridgeConfig({ max_ai_workers: Number.NaN }).max_ai_workers).toBe(3);
    expect(sanitizeBridgeConfig({ max_ai_workers: 2.6 }).max_ai_workers).toBe(3);
    expect(
      sanitizeBridgeConfig({
        recent_input_dirs: "invalid" as unknown as string[],
        last_workspace_paths: {} as unknown as string[],
      }).recent_input_dirs
    ).toEqual([]);
    expect(
      sanitizeBridgeConfig({
        last_workspace_paths: {} as unknown as string[],
      }).last_workspace_paths
    ).toEqual([]);
  });

  it("detects non-raster blueprint formats accurately", () => {
    expect(isNonRasterBlueprintPath("C:\\parts\\shaft.wmf")).toBe(true);
    expect(isNonRasterBlueprintPath("C:\\parts\\SHAFT.WMF")).toBe(true);
    expect(isNonRasterBlueprintPath("/tmp/a.emf")).toBe(true);
    expect(isNonRasterBlueprintPath("/tmp/a.pdf")).toBe(true);
    expect(isNonRasterBlueprintPath("/tmp/a.dwg")).toBe(true);
    expect(isNonRasterBlueprintPath("/tmp/a.dxf")).toBe(true);
    expect(isNonRasterBlueprintPath("/tmp/a.dwf")).toBe(true);
    expect(isNonRasterBlueprintPath("/tmp/a.dwfx?v=2#page=1")).toBe(true);

    expect(isNonRasterBlueprintPath("C:\\parts\\photo.png")).toBe(false);
    expect(isNonRasterBlueprintPath("C:\\parts\\photo.JPG")).toBe(false);
    expect(isNonRasterBlueprintPath("C:\\parts\\photo.jpeg")).toBe(false);
    expect(isNonRasterBlueprintPath("C:\\parts\\photo.webp")).toBe(false);
    expect(isNonRasterBlueprintPath("C:\\folder.pdf\\photo.png")).toBe(false);
    expect(isNonRasterBlueprintPath("C:\\folder.pdf\\noext")).toBe(false);
    expect(isNonRasterBlueprintPath("")).toBe(false);
  });

  it("supports the 4 canonical AI engines", () => {
    expect(AI_ENGINE_OPTIONS.map((o) => o.id)).toEqual([
      "antigravity_cli",
      "codex_cli",
      "gemini_api",
      "openai_api",
    ]);
  });

  it("provides per-engine model presets starting with auto and sanitizes stage model fields", () => {
    expect(DEFAULT_BRIDGE_CONFIG.script_model).toBe("");
    expect(DEFAULT_BRIDGE_CONFIG.qa_model).toBe("");

    const engines = ["antigravity_cli", "codex_cli", "gemini_api", "openai_api"] as const;
    for (const engine of engines) {
      const presets = ENGINE_MODEL_PRESETS[engine];
      expect(presets.length).toBeGreaterThan(0);
      expect(presets[0].value).toBe("auto");
      const values = presets.map((p) => p.value);
      expect(new Set(values).size).toBe(values.length);
    }

    const trimmed = sanitizeBridgeConfig({
      script_model: "  gpt-5.4  ",
      qa_model: "  gemini-4-neon-high  ",
    });
    expect(trimmed.script_model).toBe("gpt-5.4");
    expect(trimmed.qa_model).toBe("gemini-4-neon-high");

    const fallback = sanitizeBridgeConfig({
      script_model: 42 as unknown as string,
      qa_model: null as unknown as string,
    });
    expect(fallback.script_model).toBe("");
    expect(fallback.qa_model).toBe("");

    const absent = sanitizeBridgeConfig({});
    expect(absent.script_model).toBe("");
    expect(absent.qa_model).toBe("");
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

  it("includes cloud config defaults and omits cloud_access_token", () => {
    expect(DEFAULT_BRIDGE_CONFIG.cloud_relay_url).toBe("https://sw.oaktechz.com");
    expect(DEFAULT_BRIDGE_CONFIG.cloud_user_id).toBe("");
    expect(DEFAULT_BRIDGE_CONFIG.cloud_user_name).toBe("");
    expect(DEFAULT_BRIDGE_CONFIG.cloud_user_email).toBe("");
    expect(DEFAULT_BRIDGE_CONFIG.cloud_node_id).toBe("");
    expect(DEFAULT_BRIDGE_CONFIG.cloud_share_local_sw).toBe(false);
    expect(DEFAULT_BRIDGE_CONFIG.cloud_local_node_id).toBe("");
    expect("cloud_access_token" in DEFAULT_BRIDGE_CONFIG).toBe(false);

    const sanitized = sanitizeBridgeConfig({
      cloud_relay_url: "https://sw.example.com",
      cloud_access_token: "secret-should-not-persist",
    } as Record<string, unknown>);
    expect("cloud_access_token" in sanitized).toBe(false);
    expect(sanitized.cloud_relay_url).toBe("https://sw.example.com");
  });

  it("formats cloud node names, share status, and top node pill", () => {
    const sampleNode: CloudNode = {
      node_id: "win-node-01",
      user_id: "u1",
      hostname: "OFFICE-PC",
      display_name: "办公室建模机",
      platform: "win32",
      app_version: "1.3.3",
      protocol_version: "1.0",
      sw_connected: true,
      sw_message: "ready",
      parallel: 1,
      capabilities: {},
      running_jobs: 0,
      queued_jobs: 0,
      last_seen_at: 0,
      online_flag: true,
      online: true,
      updated_at: 0,
    };

    expect(cloudNodeDisplayName(sampleNode)).toBe("办公室建模机");
    expect(cloudNodeDisplayName({ display_name: "", hostname: "OFFICE-PC", node_id: "n1" })).toBe(
      "OFFICE-PC"
    );
    expect(cloudNodeDisplayName({ display_name: "", hostname: "", node_id: "n1" })).toBe("n1");

    expect(formatCloudShareStatus(false, null)).toEqual({
      state: "off",
      label: "未开启共享",
      detail: "",
    });
    expect(
      formatCloudShareStatus(true, {
        running: true,
        connected: false,
        node_id: "win-node-01",
        display_name: "",
        last_error: "",
        running_jobs: 0,
        completed_jobs: 0,
        failed_jobs: 0,
      })
    ).toEqual({
      state: "connecting",
      label: "连接中...",
      detail: "",
    });
    expect(
      formatCloudShareStatus(true, {
        running: true,
        connected: true,
        node_id: "win-node-01",
        display_name: "",
        last_error: "",
        running_jobs: 0,
        completed_jobs: 0,
        failed_jobs: 0,
      })
    ).toEqual({
      state: "online",
      label: "已在线共享: win-node-01",
      detail: "",
    });
    expect(
      formatCloudShareStatus(true, {
        running: true,
        connected: false,
        node_id: "win-node-01",
        display_name: "",
        last_error: "relay timeout",
        running_jobs: 0,
        completed_jobs: 0,
        failed_jobs: 0,
      })
    ).toEqual({
      state: "error",
      label: "连接异常，重试中...",
      detail: "relay timeout",
    });

    const loggedInStatus: CloudStatusResponse = {
      logged_in: true,
      relay_url: "https://sw.oaktechz.com",
      user: { user_id: "u1", display_name: "Tester", email: "t@example.com" },
      selected_node_id: "win-node-01",
      share_local_sw: true,
      share_supported: true,
      share_status: {
        running: true,
        connected: true,
        node_id: "win-node-01",
        display_name: "办公室建模机",
        last_error: "",
        running_jobs: 0,
        completed_jobs: 0,
        failed_jobs: 0,
      },
    };

    expect(
      resolveTopNodePill({
        config: { sw_execution_mode: "cloud", sw_remote_url: "", cloud_node_id: "win-node-01" },
        localTest: null,
        remoteProbe: null,
        cloudStatus: loggedInStatus,
        cloudNodes: [sampleNode],
      })
    ).toEqual({
      connected: true,
      label: "云端: 办公室建模机",
      sharing: true,
    });

    expect(
      resolveTopNodePill({
        config: { sw_execution_mode: "cloud", sw_remote_url: "", cloud_node_id: "" },
        localTest: null,
        remoteProbe: null,
        cloudStatus: null,
        cloudNodes: [],
      })
    ).toEqual({
      connected: false,
      label: "云端: 未登录",
      sharing: false,
    });

    expect(
      resolveTopNodePill({
        config: { sw_execution_mode: "local", sw_remote_url: "", cloud_node_id: "" },
        localTest: { ok: true, supported: true, version: "2024", message: "ok" },
        remoteProbe: null,
        cloudStatus: loggedInStatus,
        cloudNodes: [],
      })
    ).toEqual({
      connected: true,
      label: "本机 SW 2024",
      sharing: true,
    });

    expect(
      resolveTopNodePill({
        config: { sw_execution_mode: "remote", sw_remote_url: "http://192.168.1.20:8765", cloud_node_id: "" },
        localTest: null,
        remoteProbe: null,
        cloudStatus: null,
        cloudNodes: [],
      })
    ).toEqual({
      connected: false,
      label: "远程 SW 未连通",
      sharing: false,
    });
  });

  it("includes update config defaults and formats update source labels", () => {
    expect(DEFAULT_BRIDGE_CONFIG.update_source).toBe("auto");
    expect(DEFAULT_BRIDGE_CONFIG.auto_check_updates).toBe(true);
    expect(DEFAULT_BRIDGE_CONFIG.include_prereleases).toBe(false);
    expect(DEFAULT_BRIDGE_CONFIG.ignored_update_version).toBe("");

    expect(formatUpdateSourceLabel("relay")).toBe("Con01 加速源");
    expect(formatUpdateSourceLabel("RELAY")).toBe("Con01 加速源");
    expect(formatUpdateSourceLabel("github")).toBe("GitHub Releases");
    expect(formatUpdateSourceLabel(" GitHub ")).toBe("GitHub Releases");
    expect(formatUpdateSourceLabel("custom")).toBe("custom");
    expect(formatUpdateSourceLabel("")).toBe("未知来源");
  });
});
