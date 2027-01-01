import Foundation
import SceneKit
import simd

public struct STLMeshData {
    public let geometry: SCNGeometry
    public let boundsMin: SIMD3<Float>
    public let boundsMax: SIMD3<Float>
    public let originalCenter: SIMD3<Float>
    public let triangleCount: Int

    public var extents: SIMD3<Float> {
        boundsMax - boundsMin
    }

    public var boundingRadius: Float {
        let half = extents * 0.5
        return simd_length(half)
    }
}

public enum STLLoadError: Error, LocalizedError, Equatable {
    case fileReadFailed(String)
    case emptyFile
    case truncatedHeader
    case tooManyTriangles(count: Int, maxAllowed: Int)
    case invalidBinaryLength(expected: Int, actual: Int)
    case nonFiniteCoordinate
    case invalidASCIIFormat(String)
    case noTriangles

    public var errorDescription: String? {
        switch self {
        case .fileReadFailed(let msg):
            return "读取 STL 文件失败：\(msg)"
        case .emptyFile:
            return "STL 文件为空"
        case .truncatedHeader:
            return "STL 文件头不完整"
        case .tooManyTriangles(let count, let maxAllowed):
            return "STL 三角面片数量 (\(count)) 超出安全上限 (\(maxAllowed))"
        case .invalidBinaryLength(let expected, let actual):
            return "二进制 STL 长度不匹配（期望 \(expected) 字节，实际 \(actual) 字节）"
        case .nonFiniteCoordinate:
            return "STL 包含无效的非有限浮点坐标 (NaN/Inf)"
        case .invalidASCIIFormat(let msg):
            return "ASCII STL 格式无效：\(msg)"
        case .noTriangles:
            return "STL 文件不包含任何有效三角面片"
        }
    }
}

public enum STLMeshLoader {
    public static let maxTriangleCount: Int = 2_000_000
    private static let binaryHeaderSize = 80
    private static let binaryHeaderAndCountSize = 84
    private static let binaryTriangleStride = 50

    public static func load(contentsOf url: URL, maxTriangles: Int = maxTriangleCount) throws -> STLMeshData {
        let data: Data
        do {
            data = try Data(contentsOf: url, options: .mappedIfSafe)
        } catch {
            throw STLLoadError.fileReadFailed(error.localizedDescription)
        }
        return try load(data: data, maxTriangles: maxTriangles)
    }

    public static func load(data: Data, maxTriangles: Int = maxTriangleCount) throws -> STLMeshData {
        guard !data.isEmpty else {
            throw STLLoadError.emptyFile
        }
        guard maxTriangles > 0 else {
            throw STLLoadError.tooManyTriangles(count: 1, maxAllowed: maxTriangles)
        }

        // Check if binary length matches header triangle count first because some binary STLs start with "solid".
        if isExactBinarySTL(data: data) {
            return try parseBinary(data: data, maxTriangles: maxTriangles)
        }

        if looksLikeASCIISTL(data: data) {
            return try parseASCII(data: data, maxTriangles: maxTriangles)
        }

        if data.count < binaryHeaderAndCountSize {
            throw STLLoadError.truncatedHeader
        }
        return try parseBinary(data: data, maxTriangles: maxTriangles)
    }

    private static func isExactBinarySTL(data: Data) -> Bool {
        guard data.count >= binaryHeaderAndCountSize else {
            return false
        }
        let triCount = readUInt32LE(data: data, offset: binaryHeaderSize)
        let (expectedBody, overflow) = Int(triCount).multipliedReportingOverflow(by: binaryTriangleStride)
        guard !overflow else {
            return false
        }
        let (expectedTotal, addOverflow) = expectedBody.addingReportingOverflow(binaryHeaderAndCountSize)
        guard !addOverflow else {
            return false
        }
        return expectedTotal == data.count
    }

    private static func looksLikeASCIISTL(data: Data) -> Bool {
        let sampleLength = min(data.count, 512)
        guard let prefix = String(data: data.prefix(sampleLength), encoding: .utf8) else {
            return false
        }
        let trimmed = prefix.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard trimmed.hasPrefix("solid") else {
            return false
        }
        return trimmed.contains("facet") || trimmed.contains("endsolid")
    }

    private static func parseBinary(data: Data, maxTriangles: Int) throws -> STLMeshData {
        guard data.count >= binaryHeaderAndCountSize else {
            throw STLLoadError.truncatedHeader
        }
        let rawCount = readUInt32LE(data: data, offset: binaryHeaderSize)
        let count = Int(rawCount)
        if count > maxTriangles {
            throw STLLoadError.tooManyTriangles(count: count, maxAllowed: maxTriangles)
        }
        if count == 0 {
            throw STLLoadError.noTriangles
        }

        let (bodyBytes, mulOverflow) = count.multipliedReportingOverflow(by: binaryTriangleStride)
        guard !mulOverflow else {
            throw STLLoadError.tooManyTriangles(count: count, maxAllowed: maxTriangles)
        }
        let (expectedLength, addOverflow) = bodyBytes.addingReportingOverflow(binaryHeaderAndCountSize)
        guard !addOverflow else {
            throw STLLoadError.tooManyTriangles(count: count, maxAllowed: maxTriangles)
        }
        guard data.count == expectedLength else {
            throw STLLoadError.invalidBinaryLength(expected: expectedLength, actual: data.count)
        }

        let vertexCount = count * 3
        var vertices: [SIMD3<Float>] = []
        var normals: [SIMD3<Float>] = []
        vertices.reserveCapacity(vertexCount)
        normals.reserveCapacity(vertexCount)

        var minPt = SIMD3<Float>(repeating: .greatestFiniteMagnitude)
        var maxPt = SIMD3<Float>(repeating: -.greatestFiniteMagnitude)

        try data.withUnsafeBytes { rawBuffer in
            guard let base = rawBuffer.baseAddress else {
                throw STLLoadError.emptyFile
            }
            var offset = binaryHeaderAndCountSize
            for _ in 0..<count {
                let n = readVec3LE(base: base, offset: offset)
                let v0 = readVec3LE(base: base, offset: offset + 12)
                let v1 = readVec3LE(base: base, offset: offset + 24)
                let v2 = readVec3LE(base: base, offset: offset + 36)
                offset += binaryTriangleStride

                guard isFinite(n), isFinite(v0), isFinite(v1), isFinite(v2) else {
                    throw STLLoadError.nonFiniteCoordinate
                }

                let resolvedNormal = resolveUnitNormal(facetNormal: n, v0: v0, v1: v1, v2: v2)
                vertices.append(v0)
                vertices.append(v1)
                vertices.append(v2)
                normals.append(resolvedNormal)
                normals.append(resolvedNormal)
                normals.append(resolvedNormal)

                minPt = simd_min(minPt, simd_min(v0, simd_min(v1, v2)))
                maxPt = simd_max(maxPt, simd_max(v0, simd_max(v1, v2)))
            }
        }

        return buildMeshData(vertices: &vertices, normals: &normals, minPt: minPt, maxPt: maxPt, triangleCount: count)
    }

    private static func parseASCII(data: Data, maxTriangles: Int) throws -> STLMeshData {
        guard let text = String(data: data, encoding: .utf8) ?? String(data: data, encoding: .ascii) else {
            throw STLLoadError.invalidASCIIFormat("无法按文本解码")
        }

        var vertices: [SIMD3<Float>] = []
        var normals: [SIMD3<Float>] = []
        var currentNormal = SIMD3<Float>(0, 0, 0)
        var facetVertices: [SIMD3<Float>] = []
        facetVertices.reserveCapacity(3)
        var triangleCount = 0

        var minPt = SIMD3<Float>(repeating: .greatestFiniteMagnitude)
        var maxPt = SIMD3<Float>(repeating: -.greatestFiniteMagnitude)

        for rawLine in text.split(whereSeparator: \.isNewline) {
            let line = rawLine.trimmingCharacters(in: .whitespaces)
            if line.isEmpty { continue }
            let parts = line.split(whereSeparator: { $0 == " " || $0 == "\t" })
            guard let keyword = parts.first?.lowercased() else { continue }

            switch keyword {
            case "facet":
                if parts.count >= 5 && parts[1].lowercased() == "normal" {
                    guard let nx = Float(parts[2]),
                          let ny = Float(parts[3]),
                          let nz = Float(parts[4]) else {
                        throw STLLoadError.invalidASCIIFormat("无法解析 facet normal")
                    }
                    let n = SIMD3<Float>(nx, ny, nz)
                    guard isFinite(n) else {
                        throw STLLoadError.nonFiniteCoordinate
                    }
                    currentNormal = n
                } else {
                    currentNormal = SIMD3<Float>(0, 0, 0)
                }
                facetVertices.removeAll(keepingCapacity: true)

            case "vertex":
                guard parts.count >= 4,
                      let vx = Float(parts[1]),
                      let vy = Float(parts[2]),
                      let vz = Float(parts[3]) else {
                    throw STLLoadError.invalidASCIIFormat("无法解析 vertex 坐标")
                }
                let v = SIMD3<Float>(vx, vy, vz)
                guard isFinite(v) else {
                    throw STLLoadError.nonFiniteCoordinate
                }
                facetVertices.append(v)

            case "endfacet":
                guard facetVertices.count == 3 else {
                    throw STLLoadError.invalidASCIIFormat("facet 必须包含恰好 3 个顶点")
                }
                triangleCount += 1
                if triangleCount > maxTriangles {
                    throw STLLoadError.tooManyTriangles(count: triangleCount, maxAllowed: maxTriangles)
                }
                let v0 = facetVertices[0]
                let v1 = facetVertices[1]
                let v2 = facetVertices[2]
                let resolvedNormal = resolveUnitNormal(facetNormal: currentNormal, v0: v0, v1: v1, v2: v2)

                vertices.append(v0)
                vertices.append(v1)
                vertices.append(v2)
                normals.append(resolvedNormal)
                normals.append(resolvedNormal)
                normals.append(resolvedNormal)

                minPt = simd_min(minPt, simd_min(v0, simd_min(v1, v2)))
                maxPt = simd_max(maxPt, simd_max(v0, simd_max(v1, v2)))
                facetVertices.removeAll(keepingCapacity: true)
                currentNormal = SIMD3<Float>(0, 0, 0)

            default:
                continue
            }
        }

        guard facetVertices.isEmpty else {
            throw STLLoadError.invalidASCIIFormat("存在未闭合的 facet")
        }
        guard triangleCount > 0 else {
            throw STLLoadError.noTriangles
        }

        return buildMeshData(vertices: &vertices, normals: &normals, minPt: minPt, maxPt: maxPt, triangleCount: triangleCount)
    }

    private static func buildMeshData(
        vertices: inout [SIMD3<Float>],
        normals: inout [SIMD3<Float>],
        minPt: SIMD3<Float>,
        maxPt: SIMD3<Float>,
        triangleCount: Int
    ) -> STLMeshData {
        let originalCenter = (minPt + maxPt) * 0.5
        for idx in vertices.indices {
            vertices[idx] -= originalCenter
        }
        let centeredMin = minPt - originalCenter
        let centeredMax = maxPt - originalCenter

        let vertexCount = vertices.count
        var packedVertices: [Float] = []
        var packedNormals: [Float] = []
        packedVertices.reserveCapacity(vertexCount * 3)
        packedNormals.reserveCapacity(vertexCount * 3)
        for idx in 0..<vertexCount {
            let v = vertices[idx]
            packedVertices.append(v.x)
            packedVertices.append(v.y)
            packedVertices.append(v.z)
            let n = normals[idx]
            packedNormals.append(n.x)
            packedNormals.append(n.y)
            packedNormals.append(n.z)
        }

        let vertexData = packedVertices.withUnsafeBufferPointer { Data(buffer: $0) }
        let normalData = packedNormals.withUnsafeBufferPointer { Data(buffer: $0) }

        let vertexSource = SCNGeometrySource(
            data: vertexData,
            semantic: .vertex,
            vectorCount: vertexCount,
            usesFloatComponents: true,
            componentsPerVector: 3,
            bytesPerComponent: MemoryLayout<Float>.size,
            dataOffset: 0,
            dataStride: MemoryLayout<Float>.size * 3
        )
        let normalSource = SCNGeometrySource(
            data: normalData,
            semantic: .normal,
            vectorCount: vertexCount,
            usesFloatComponents: true,
            componentsPerVector: 3,
            bytesPerComponent: MemoryLayout<Float>.size,
            dataOffset: 0,
            dataStride: MemoryLayout<Float>.size * 3
        )

        var indices: [UInt32] = []
        indices.reserveCapacity(vertexCount)
        for idx in 0..<UInt32(vertexCount) {
            indices.append(idx)
        }
        let indexData = indices.withUnsafeBufferPointer { Data(buffer: $0) }
        let element = SCNGeometryElement(
            data: indexData,
            primitiveType: .triangles,
            primitiveCount: triangleCount,
            bytesPerIndex: MemoryLayout<UInt32>.size
        )

        let geometry = SCNGeometry(sources: [vertexSource, normalSource], elements: [element])
        return STLMeshData(
            geometry: geometry,
            boundsMin: centeredMin,
            boundsMax: centeredMax,
            originalCenter: originalCenter,
            triangleCount: triangleCount
        )
    }

    private static func readUInt32LE(data: Data, offset: Int) -> UInt32 {
        let b0 = UInt32(data[data.startIndex + offset])
        let b1 = UInt32(data[data.startIndex + offset + 1]) << 8
        let b2 = UInt32(data[data.startIndex + offset + 2]) << 16
        let b3 = UInt32(data[data.startIndex + offset + 3]) << 24
        return b0 | b1 | b2 | b3
    }

    private static func readFloatLE(base: UnsafeRawPointer, offset: Int) -> Float {
        let bits = base.loadUnaligned(fromByteOffset: offset, as: UInt32.self).littleEndian
        return Float(bitPattern: bits)
    }

    private static func readVec3LE(base: UnsafeRawPointer, offset: Int) -> SIMD3<Float> {
        SIMD3<Float>(
            readFloatLE(base: base, offset: offset),
            readFloatLE(base: base, offset: offset + 4),
            readFloatLE(base: base, offset: offset + 8)
        )
    }

    private static func isFinite(_ v: SIMD3<Float>) -> Bool {
        v.x.isFinite && v.y.isFinite && v.z.isFinite
    }

    private static func resolveUnitNormal(
        facetNormal: SIMD3<Float>,
        v0: SIMD3<Float>,
        v1: SIMD3<Float>,
        v2: SIMD3<Float>
    ) -> SIMD3<Float> {
        let nLen = simd_length(facetNormal)
        if nLen.isFinite && nLen > 1e-6 {
            return facetNormal / nLen
        }
        let cross = simd_cross(v1 - v0, v2 - v0)
        let cLen = simd_length(cross)
        if cLen.isFinite && cLen > 1e-9 {
            return cross / cLen
        }
        return SIMD3<Float>(0, 0, 1)
    }
}
