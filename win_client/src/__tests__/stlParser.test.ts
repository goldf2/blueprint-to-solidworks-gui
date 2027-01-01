import { describe, expect, it } from "vitest";
import { parseSTL, STLParseError } from "../stlParser";

function buildBinarySTL(
  triangles: Array<{
    normal: [number, number, number];
    a: [number, number, number];
    b: [number, number, number];
    c: [number, number, number];
  }>,
  headerText = "binary test stl"
): ArrayBuffer {
  const buf = new ArrayBuffer(84 + triangles.length * 50);
  const bytes = new Uint8Array(buf);
  for (let i = 0; i < Math.min(headerText.length, 80); i += 1) {
    bytes[i] = headerText.charCodeAt(i);
  }
  const view = new DataView(buf);
  view.setUint32(80, triangles.length, true);

  let offset = 84;
  for (const t of triangles) {
    const vals = [...t.normal, ...t.a, ...t.b, ...t.c];
    for (const v of vals) {
      view.setFloat32(offset, v, true);
      offset += 4;
    }
    view.setUint16(offset, 0, true);
    offset += 2;
  }
  return buf;
}

describe("stl parser", () => {
  it("parses binary STL, centers bounding box, and handles zero normal fallback", () => {
    const buf = buildBinarySTL([
      {
        normal: [0, 0, 0],
        a: [10, 0, 0],
        b: [20, 0, 0],
        c: [10, 10, 0],
      },
    ]);
    const mesh = parseSTL(buf);
    expect(mesh.triangleCount).toBe(1);
    expect(mesh.positions.length).toBe(9);
    expect(mesh.normals.length).toBe(9);
    expect(mesh.originalCenter).toEqual([15, 5, 0]);
    expect(mesh.boundsMin).toEqual([-5, -5, 0]);
    expect(mesh.boundsMax).toEqual([5, 5, 0]);
    // Cross product of (10,0,0) x (0,10,0) normalized is (0,0,1).
    expect(mesh.normals[0]).toBeCloseTo(0);
    expect(mesh.normals[1]).toBeCloseTo(0);
    expect(mesh.normals[2]).toBeCloseTo(1);
  });

  it("treats binary STL starting with 'solid' header as binary when byte length matches", () => {
    const buf = buildBinarySTL(
      [
        {
          normal: [0, 0, 1],
          a: [0, 0, 0],
          b: [1, 0, 0],
          c: [0, 1, 0],
        },
      ],
      "solid binary-disguised"
    );
    const mesh = parseSTL(buf);
    expect(mesh.triangleCount).toBe(1);
    expect(mesh.positions.length).toBe(9);
  });

  it("parses ASCII STL", () => {
    const ascii = `solid tri
  facet normal 0 0 0
    outer loop
      vertex 0 0 0
      vertex 2 0 0
      vertex 0 2 0
    endloop
  endfacet
endsolid tri
`;
    const bytes = new TextEncoder().encode(ascii);
    const mesh = parseSTL(bytes);
    expect(mesh.triangleCount).toBe(1);
    expect(mesh.originalCenter).toEqual([1, 1, 0]);
    expect(mesh.normals[2]).toBeCloseTo(1);
  });

  it("rejects empty buffer, length mismatch, non-finite coords, and max triangle limit", () => {
    expect(() => parseSTL(new Uint8Array(0))).toThrow(STLParseError);

    const truncated = new Uint8Array(90);
    const view = new DataView(truncated.buffer);
    view.setUint32(80, 1, true);
    expect(() => parseSTL(truncated)).toThrow(STLParseError);

    const nanBuf = buildBinarySTL([
      {
        normal: [0, 0, 1],
        a: [Number.NaN, 0, 0],
        b: [1, 0, 0],
        c: [0, 1, 0],
      },
    ]);
    expect(() => parseSTL(nanBuf)).toThrow(STLParseError);

    const twoTris = buildBinarySTL([
      { normal: [0, 0, 1], a: [0, 0, 0], b: [1, 0, 0], c: [0, 1, 0] },
      { normal: [0, 0, 1], a: [1, 1, 0], b: [2, 1, 0], c: [1, 2, 0] },
    ]);
    expect(() => parseSTL(twoTris, 1)).toThrow(STLParseError);
  });
});
