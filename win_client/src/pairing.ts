export interface PairingCredentials {
  url: string;
  token: string;
}

export class PairingError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "PairingError";
  }
}

function hasControlChars(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code < 32 || code === 127) {
      return true;
    }
  }
  return false;
}

function hasWhitespaceOrControl(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code < 32 || code === 127) {
      return true;
    }
    const ch = value[i];
    if (ch === " " || ch === "\t" || ch === "\r" || ch === "\n") {
      return true;
    }
  }
  return false;
}

function extractAuthority(urlString: string): string | null {
  const idx = urlString.indexOf("://");
  if (idx < 0) return null;
  const rest = urlString.slice(idx + 3);
  let end = rest.length;
  for (const sep of ["/", "?", "#"]) {
    const pos = rest.indexOf(sep);
    if (pos >= 0 && pos < end) {
      end = pos;
    }
  }
  const authority = rest.slice(0, end);
  const atPos = authority.lastIndexOf("@");
  return atPos >= 0 ? authority.slice(atPos + 1) : authority;
}

function extractPortSubstring(hostPort: string): string | null {
  if (hostPort.startsWith("[")) {
    const close = hostPort.indexOf("]");
    if (close < 0) return "invalid";
    const after = hostPort.slice(close + 1);
    if (!after) return null;
    if (!after.startsWith(":")) return "invalid";
    return after.slice(1);
  }
  const colon = hostPort.lastIndexOf(":");
  if (colon < 0) return null;
  if (hostPort.indexOf(":") !== colon) return "invalid";
  return hostPort.slice(colon + 1);
}

export function validateRemoteUrl(rawUrl: string): string {
  let cleaned = rawUrl.trim();
  while (cleaned.endsWith("/")) {
    cleaned = cleaned.slice(0, -1);
  }
  if (!cleaned) {
    throw new PairingError("远程 SW 建模机地址不能为空，请填写 http://<IP>:8765");
  }
  if (hasWhitespaceOrControl(cleaned)) {
    throw new PairingError("远程 SW 建模机地址包含非法空白或控制字符");
  }

  const authority = extractAuthority(cleaned);
  if (authority !== null) {
    const portText = extractPortSubstring(authority);
    if (portText !== null) {
      if (!/^\d+$/.test(portText)) {
        throw new PairingError("远程 SW 建模机端口格式无效");
      }
      const parsedPort = Number(portText);
      if (!Number.isInteger(parsedPort) || parsedPort < 1 || parsedPort > 65535) {
        throw new PairingError("远程 SW 建模机端口超出有效范围 (1-65535)");
      }
    }
  }

  let parsed: URL;
  try {
    parsed = new URL(cleaned);
  } catch {
    throw new PairingError("无效的远程 SW 建模机地址（仅支持 http:// 或 https:// 且须包含主机名）");
  }

  const scheme = parsed.protocol.toLowerCase();
  if (scheme !== "http:" && scheme !== "https:") {
    throw new PairingError("无效的远程 SW 建模机地址（仅支持 http:// 或 https://）");
  }
  if (!parsed.hostname) {
    throw new PairingError("远程 SW 建模机地址缺少主机名");
  }
  if (parsed.port) {
    const portNum = Number(parsed.port);
    if (!Number.isInteger(portNum) || portNum < 1 || portNum > 65535) {
      throw new PairingError("远程 SW 建模机端口超出有效范围 (1-65535)");
    }
  }
  return cleaned;
}

export function parsePairingPayload(rawText: string): PairingCredentials {
  const stripped = rawText.trim();
  if (!stripped) {
    throw new PairingError("配对配置不能为空");
  }

  let rawUrl = "";
  let rawToken = "";

  if (stripped.toLowerCase().startsWith("bp2sw://")) {
    if (hasControlChars(stripped)) {
      throw new PairingError("配对链接包含非法控制字符或换行符");
    }
    if (hasWhitespaceOrControl(stripped)) {
      throw new PairingError("配对链接包含非法空白字符");
    }
    const schemeEnd = stripped.indexOf("://");
    const rest = stripped.slice(schemeEnd + 3);
    const qPos = rest.indexOf("?");
    const hashPos = rest.indexOf("#");
    const pathEnd =
      qPos >= 0 && hashPos >= 0
        ? Math.min(qPos, hashPos)
        : qPos >= 0
          ? qPos
          : hashPos >= 0
            ? hashPos
            : rest.length;
    const hostAndPath = rest.slice(0, pathEnd);
    const slashPos = hostAndPath.indexOf("/");
    const host = (slashPos >= 0 ? hostAndPath.slice(0, slashPos) : hostAndPath).toLowerCase();
    const path = slashPos >= 0 ? hostAndPath.slice(slashPos) : "";

    if (host !== "remote" || (path !== "" && path !== "/")) {
      throw new PairingError("无法识别的配对链接，须为 bp2sw://remote?url=...&token=...");
    }

    const queryPart =
      qPos >= 0 ? rest.slice(qPos + 1, hashPos >= 0 ? hashPos : rest.length) : "";
    const params = new URLSearchParams(queryPart);
    const urlValues = params.getAll("url");
    const tokenValues = params.getAll("token");

    if (urlValues.length === 0) {
      throw new PairingError("配对链接缺少必填参数 url");
    }
    if (urlValues.length > 1) {
      throw new PairingError("配对链接包含重复的 url 参数");
    }
    if (tokenValues.length > 1) {
      throw new PairingError("配对链接包含重复的 token 参数");
    }

    rawUrl = urlValues[0];
    rawToken = tokenValues[0] ?? "";
  } else if (stripped.startsWith("{")) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(stripped);
    } catch {
      throw new PairingError("配对配置不是有效的 JSON 对象");
    }
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      throw new PairingError("配对配置不是有效的 JSON 对象");
    }
    const dict = parsed as Record<string, unknown>;
    if (typeof dict.url !== "string") {
      throw new PairingError("配对配置字段 url 必须是字符串");
    }
    rawUrl = dict.url;
    if ("token" in dict && dict.token !== undefined) {
      if (typeof dict.token !== "string") {
        throw new PairingError("配对配置字段 token 必须是字符串");
      }
      rawToken = dict.token;
    }
  } else {
    throw new PairingError("无法识别的配对格式，请提供 JSON 对象或 bp2sw://remote?url=...&token=... 链接");
  }

  if (hasControlChars(rawUrl)) {
    throw new PairingError("远程 SW 建模机地址包含非法控制字符或换行符");
  }
  if (hasControlChars(rawToken)) {
    throw new PairingError("访问密钥 (Token) 包含非法控制字符或换行符");
  }

  const cleanUrl = validateRemoteUrl(rawUrl);
  return { url: cleanUrl, token: rawToken.trim() };
}
