export const MAX_TRIANGLES = 2_000_000;
const BINARY_HEADER_SIZE = 80;
const BINARY_HEADER_AND_COUNT_SIZE = 84;
const BINARY_TRIANGLE_STRIDE = 50;

export interface ParsedSTL {
  positions: Float32Array;
  normals: Float32Array;
  triangleCount: number;
  boundsMin: [number, number, number];
  boundsMax: [number, number, number];
  originalCenter: [number, number, number];
  boundingRadius: number;
}

export class STLParseError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "STLParseError";
  }
}

function isExactBinarySTL(view: DataView, byteLength: number): boolean {
  if (byteLength < BINARY_HEADER_AND_COUNT_SIZE) {
    return false;
  }
  const triCount = view.getUint32(BINARY_HEADER_SIZE, true);
  const expected = BINARY_HEADER_AND_COUNT_SIZE + triCount * BINARY_TRIANGLE_STRIDE;
  return Number.isSafeInteger(expected) && expected === byteLength;
}

function looksLikeASCIISTL(bytes: Uint8Array): boolean {
  const sampleLen = Math.min(bytes.byteLength, 512);
  let prefix = "";
  try {
    prefix = new TextDecoder("utf-8", { fatal: false }).decode(bytes.subarray(0, sampleLen));
  } catch {
    return false;
  }
  const trimmed = prefix.trimStart().toLowerCase();
  if (!trimmed.startsWith("solid")) {
    return false;
  }
  return trimmed.includes("facet") || trimmed.includes("endsolid");
}

function resolveUnitNormal(
  nx: number,
  ny: number,
  nz: number,
  ax: number,
  ay: number,
  az: number,
  bx: number,
  by: number,
  bz: number,
  cx: number,
  cy: number,
  cz: number
): [number, number, number] {
  const nLen = Math.hypot(nx, ny, nz);
  if (Number.isFinite(nLen) && nLen > 1e-6) {
    return [nx / nLen, ny / nLen, nz / nLen];
  }
  const e1x = bx - ax;
  const e1y = by - ay;
  const e1z = bz - az;
  const e2x = cx - ax;
  const e2y = cy - ay;
  const e2z = cz - az;
  const rx = e1y * e2z - e1z * e2y;
  const ry = e1z * e2x - e1x * e2z;
  const rz = e1x * e2y - e1y * e2x;
  const rLen = Math.hypot(rx, ry, rz);
  if (Number.isFinite(rLen) && rLen > 1e-9) {
    return [rx / rLen, ry / rLen, rz / rLen];
  }
  return [0, 0, 1];
}

function centerGeometry(
  positions: Float32Array,
  minX: number,
  minY: number,
  minZ: number,
  maxX: number,
  maxY: number,
  maxZ: number
): {
  boundsMin: [number, number, number];
  boundsMax: [number, number, number];
  originalCenter: [number, number, number];
  boundingRadius: number;
} {
  const cx = (minX + maxX) * 0.5;
  const cy = (minY + maxY) * 0.5;
  const cz = (minZ + maxZ) * 0.5;
  for (let i = 0; i < positions.length; i += 3) {
    positions[i] -= cx;
    positions[i + 1] -= cy;
    positions[i + 2] -= cz;
  }
  const halfX = (maxX - minX) * 0.5;
  const halfY = (maxY - minY) * 0.5;
  const halfZ = (maxZ - minZ) * 0.5;
  return {
    boundsMin: [minX - cx, minY - cy, minZ - cz],
    boundsMax: [maxX - cx, maxY - cy, maxZ - cz],
    originalCenter: [cx, cy, cz],
    boundingRadius: Math.hypot(halfX, halfY, halfZ),
  };
}

function parseBinarySTL(view: DataView, byteLength: number, maxTriangles: number): ParsedSTL {
  if (byteLength < BINARY_HEADER_AND_COUNT_SIZE) {
    throw new STLParseError("STL 文件头不完整");
  }
  const triCount = view.getUint32(BINARY_HEADER_SIZE, true);
  if (triCount > maxTriangles) {
    throw new STLParseError(`STL 三角面片数量 (${triCount}) 超出安全上限 (${maxTriangles})`);
  }
  if (triCount === 0) {
    throw new STLParseError("STL 文件不包含任何有效三角面片");
  }
  const expected = BINARY_HEADER_AND_COUNT_SIZE + triCount * BINARY_TRIANGLE_STRIDE;
  if (byteLength !== expected) {
    throw new STLParseError(`二进制 STL 长度不匹配（期望 ${expected} 字节，实际 ${byteLength} 字节）`);
  }

  const positions = new Float32Array(triCount * 9);
  const normals = new Float32Array(triCount * 9);

  let minX = Number.POSITIVE_INFINITY;
  let minY = Number.POSITIVE_INFINITY;
  let minZ = Number.POSITIVE_INFINITY;
  let maxX = Number.NEGATIVE_INFINITY;
  let maxY = Number.NEGATIVE_INFINITY;
  let maxZ = Number.NEGATIVE_INFINITY;

  let offset = BINARY_HEADER_AND_COUNT_SIZE;
  for (let t = 0; t < triCount; t += 1) {
    const nx = view.getFloat32(offset, true);
    const ny = view.getFloat32(offset + 4, true);
    const nz = view.getFloat32(offset + 8, true);

    const ax = view.getFloat32(offset + 12, true);
    const ay = view.getFloat32(offset + 16, true);
    const az = view.getFloat32(offset + 20, true);

    const bx = view.getFloat32(offset + 24, true);
    const by = view.getFloat32(offset + 28, true);
    const bz = view.getFloat32(offset + 32, true);

    const cx = view.getFloat32(offset + 36, true);
    const cy = view.getFloat32(offset + 40, true);
    const cz = view.getFloat32(offset + 44, true);

    offset += BINARY_TRIANGLE_STRIDE;

    if (
      !Number.isFinite(nx) || !Number.isFinite(ny) || !Number.isFinite(nz) ||
      !Number.isFinite(ax) || !Number.isFinite(ay) || !Number.isFinite(az) ||
      !Number.isFinite(bx) || !Number.isFinite(by) || !Number.isFinite(bz) ||
      !Number.isFinite(cx) || !Number.isFinite(cy) || !Number.isFinite(cz)
    ) {
      throw new STLParseError("STL 包含无效的非有限浮点坐标 (NaN/Inf)");
    }

    const [ux, uy, uz] = resolveUnitNormal(nx, ny, nz, ax, ay, az, bx, by, bz, cx, cy, cz);
    const base = t * 9;
    positions[base] = ax;
    positions[base + 1] = ay;
    positions[base + 2] = az;
    positions[base + 3] = bx;
    positions[base + 4] = by;
    positions[base + 5] = bz;
    positions[base + 6] = cx;
    positions[base + 7] = cy;
    positions[base + 8] = cz;

    normals[base] = ux;
    normals[base + 1] = uy;
    normals[base + 2] = uz;
    normals[base + 3] = ux;
    normals[base + 4] = uy;
    normals[base + 5] = uz;
    normals[base + 6] = ux;
    normals[base + 7] = uy;
    normals[base + 8] = uz;

    if (ax < minX) minX = ax;
    if (bx < minX) minX = bx;
    if (cx < minX) minX = cx;
    if (ay < minY) minY = ay;
    if (by < minY) minY = by;
    if (cy < minY) minY = cy;
    if (az < minZ) minZ = az;
    if (bz < minZ) minZ = bz;
    if (cz < minZ) minZ = cz;

    if (ax > maxX) maxX = ax;
    if (bx > maxX) maxX = bx;
    if (cx > maxX) maxX = cx;
    if (ay > maxY) maxY = ay;
    if (by > maxY) maxY = by;
    if (cy > maxY) maxY = cy;
    if (az > maxZ) maxZ = az;
    if (bz > maxZ) maxZ = bz;
    if (cz > maxZ) maxZ = cz;
  }

  const bounds = centerGeometry(positions, minX, minY, minZ, maxX, maxY, maxZ);
  return {
    positions,
    normals,
    triangleCount: triCount,
    ...bounds,
  };
}

function parseASCIISTL(bytes: Uint8Array, maxTriangles: number): ParsedSTL {
  let text: string;
  try {
    text = new TextDecoder("utf-8", { fatal: false }).decode(bytes);
  } catch {
    throw new STLParseError("ASCII STL 无法按文本解码");
  }

  const posList: number[] = [];
  const normList: number[] = [];
  let curNormal: [number, number, number] = [0, 0, 0];
  let facetVerts: [number, number, number][] = [];
  let triCount = 0;

  let minX = Number.POSITIVE_INFINITY;
  let minY = Number.POSITIVE_INFINITY;
  let minZ = Number.POSITIVE_INFINITY;
  let maxX = Number.NEGATIVE_INFINITY;
  let maxY = Number.NEGATIVE_INFINITY;
  let maxZ = Number.NEGATIVE_INFINITY;

  const lines = text.split(/\r?\n/);
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i].trim();
    if (!line) continue;
    const parts = line.split(/\s+/);
    const keyword = parts[0].toLowerCase();

    if (keyword === "facet") {
      if (parts.length >= 5 && parts[1].toLowerCase() === "normal") {
        const nx = Number(parts[2]);
        const ny = Number(parts[3]);
        const nz = Number(parts[4]);
        if (!Number.isFinite(nx) || !Number.isFinite(ny) || !Number.isFinite(nz)) {
          throw new STLParseError("ASCII STL facet normal 包含无效数值");
        }
        curNormal = [nx, ny, nz];
      } else {
        curNormal = [0, 0, 0];
      }
      facetVerts = [];
    } else if (keyword === "vertex") {
      if (parts.length < 4) {
        throw new STLParseError("ASCII STL vertex 坐标不完整");
      }
      const vx = Number(parts[1]);
      const vy = Number(parts[2]);
      const vz = Number(parts[3]);
      if (!Number.isFinite(vx) || !Number.isFinite(vy) || !Number.isFinite(vz)) {
        throw new STLParseError("STL 包含无效的非有限浮点坐标 (NaN/Inf)");
      }
      facetVerts.push([vx, vy, vz]);
    } else if (keyword === "endfacet") {
      if (facetVerts.length !== 3) {
        throw new STLParseError("ASCII STL facet 必须包含恰好 3 个顶点");
      }
      triCount += 1;
      if (triCount > maxTriangles) {
        throw new STLParseError(`STL 三角面片数量 (${triCount}) 超出安全上限 (${maxTriangles})`);
      }
      const [a, b, c] = facetVerts;
      const [ux, uy, uz] = resolveUnitNormal(
        curNormal[0], curNormal[1], curNormal[2],
        a[0], a[1], a[2],
        b[0], b[1], b[2],
        c[0], c[1], c[2]
      );
      posList.push(a[0], a[1], a[2], b[0], b[1], b[2], c[0], c[1], c[2]);
      normList.push(ux, uy, uz, ux, uy, uz, ux, uy, uz);

      for (const v of facetVerts) {
        if (v[0] < minX) minX = v[0];
        if (v[1] < minY) minY = v[1];
        if (v[2] < minZ) minZ = v[2];
        if (v[0] > maxX) maxX = v[0];
        if (v[1] > maxY) maxY = v[1];
        if (v[2] > maxZ) maxZ = v[2];
      }
      facetVerts = [];
      curNormal = [0, 0, 0];
    }
  }

  if (facetVerts.length > 0) {
    throw new STLParseError("ASCII STL 存在未闭合的 facet");
  }
  if (triCount === 0) {
    throw new STLParseError("STL 文件不包含任何有效三角面片");
  }

  const positions = new Float32Array(posList);
  const normals = new Float32Array(normList);
  const bounds = centerGeometry(positions, minX, minY, minZ, maxX, maxY, maxZ);
  return {
    positions,
    normals,
    triangleCount: triCount,
    ...bounds,
  };
}

export function parseSTL(buffer: ArrayBuffer | Uint8Array, maxTriangles: number = MAX_TRIANGLES): ParsedSTL {
  const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  if (bytes.byteLength === 0) {
    throw new STLParseError("STL 文件为空");
  }
  if (maxTriangles <= 0) {
    throw new STLParseError(`STL 三角面片数量超出安全上限 (${maxTriangles})`);
  }

  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);

  // Check exact binary length first because some binary STLs begin with "solid".
  if (isExactBinarySTL(view, bytes.byteLength)) {
    return parseBinarySTL(view, bytes.byteLength, maxTriangles);
  }
  if (looksLikeASCIISTL(bytes)) {
    return parseASCIISTL(bytes, maxTriangles);
  }
  if (bytes.byteLength < BINARY_HEADER_AND_COUNT_SIZE) {
    throw new STLParseError("STL 文件头不完整");
  }
  return parseBinarySTL(view, bytes.byteLength, maxTriangles);
}
