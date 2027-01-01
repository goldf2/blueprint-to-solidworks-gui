import Foundation
import simd
import XCTest
@testable import SWStudioCore

final class STLMeshLoaderTests: XCTestCase {
    private struct TestTriangle {
        let normal: SIMD3<Float>
        let v0: SIMD3<Float>
        let v1: SIMD3<Float>
        let v2: SIMD3<Float>
    }

    private func makeBinarySTL(
        headerText: String = "SWStudio binary STL",
        triangles: [TestTriangle]
    ) -> Data {
        var data = Data()
        var headerBytes = Array(headerText.utf8.prefix(80))
        if headerBytes.count < 80 {
            headerBytes.append(contentsOf: repeatElement(0, count: 80 - headerBytes.count))
        }
        data.append(contentsOf: headerBytes)

        var countLE = UInt32(triangles.count).littleEndian
        withUnsafeBytes(of: &countLE) { data.append(contentsOf: $0) }

        for tri in triangles {
            for vec in [tri.normal, tri.v0, tri.v1, tri.v2] {
                for comp in [vec.x, vec.y, vec.z] {
                    var bits = comp.bitPattern.littleEndian
                    withUnsafeBytes(of: &bits) { data.append(contentsOf: $0) }
                }
            }
            data.append(contentsOf: [0, 0])
        }
        return data
    }

    func testLoadValidBinarySTLCentersMeshAndComputesNormal() throws {
        let tri = TestTriangle(
            normal: SIMD3<Float>(0, 0, 0),
            v0: SIMD3<Float>(10, 20, 30),
            v1: SIMD3<Float>(20, 20, 30),
            v2: SIMD3<Float>(10, 30, 30)
        )
        let data = makeBinarySTL(triangles: [tri])
        let mesh = try STLMeshLoader.load(data: data)

        XCTAssertEqual(mesh.triangleCount, 1)
        XCTAssertEqual(mesh.originalCenter, SIMD3<Float>(15, 25, 30))
        XCTAssertEqual(mesh.boundsMin, SIMD3<Float>(-5, -5, 0))
        XCTAssertEqual(mesh.boundsMax, SIMD3<Float>(5, 5, 0))
        XCTAssertEqual(mesh.geometry.sources(for: .vertex).first?.vectorCount, 3)

        let normalSource = try XCTUnwrap(mesh.geometry.sources(for: .normal).first)
        let normals = normalSource.data.withUnsafeBytes { raw in
            Array(raw.bindMemory(to: Float.self))
        }
        XCTAssertEqual(normals.count, 9)
        XCTAssertEqual(normals[0], 0, accuracy: 1e-5)
        XCTAssertEqual(normals[1], 0, accuracy: 1e-5)
        XCTAssertEqual(normals[2], 1, accuracy: 1e-5)
    }

    func testBinarySTLWithSolidHeaderStillLoadsAsBinary() throws {
        let tri = TestTriangle(
            normal: SIMD3<Float>(0, 0, 1),
            v0: SIMD3<Float>(0, 0, 0),
            v1: SIMD3<Float>(1, 0, 0),
            v2: SIMD3<Float>(0, 1, 0)
        )
        let data = makeBinarySTL(headerText: "solid binary facet trick", triangles: [tri])
        let mesh = try STLMeshLoader.load(data: data)
        XCTAssertEqual(mesh.triangleCount, 1)
    }

    func testBinarySTLRejectsEmptyAndTruncated() {
        XCTAssertThrowsError(try STLMeshLoader.load(data: Data())) { error in
            XCTAssertEqual(error as? STLLoadError, .emptyFile)
        }
        XCTAssertThrowsError(try STLMeshLoader.load(data: Data(repeating: 0, count: 40))) { error in
            XCTAssertEqual(error as? STLLoadError, .truncatedHeader)
        }
    }

    func testBinarySTLRejectsInvalidLengthAndZeroTriangles() {
        let zeroData = makeBinarySTL(triangles: [])
        XCTAssertThrowsError(try STLMeshLoader.load(data: zeroData)) { error in
            XCTAssertEqual(error as? STLLoadError, .noTriangles)
        }

        let tri = TestTriangle(
            normal: SIMD3<Float>(0, 0, 1),
            v0: SIMD3<Float>(0, 0, 0),
            v1: SIMD3<Float>(1, 0, 0),
            v2: SIMD3<Float>(0, 1, 0)
        )
        var corrupted = makeBinarySTL(triangles: [tri])
        corrupted.removeLast(5)
        XCTAssertThrowsError(try STLMeshLoader.load(data: corrupted)) { error in
            guard case .invalidBinaryLength(let expected, let actual) = error as? STLLoadError else {
                return XCTFail("Expected invalidBinaryLength, got \(error)")
            }
            XCTAssertEqual(expected, 134)
            XCTAssertEqual(actual, 129)
        }
    }

    func testBinarySTLRejectsExcessTrianglesAndNonFiniteCoordinates() {
        let tri = TestTriangle(
            normal: SIMD3<Float>(0, 0, 1),
            v0: SIMD3<Float>(0, 0, 0),
            v1: SIMD3<Float>(1, 0, 0),
            v2: SIMD3<Float>(0, 1, 0)
        )
        let twoTris = makeBinarySTL(triangles: [tri, tri])
        XCTAssertThrowsError(try STLMeshLoader.load(data: twoTris, maxTriangles: 1)) { error in
            XCTAssertEqual(error as? STLLoadError, .tooManyTriangles(count: 2, maxAllowed: 1))
        }

        let nanTri = TestTriangle(
            normal: SIMD3<Float>(0, 0, 1),
            v0: SIMD3<Float>(.nan, 0, 0),
            v1: SIMD3<Float>(1, 0, 0),
            v2: SIMD3<Float>(0, 1, 0)
        )
        XCTAssertThrowsError(try STLMeshLoader.load(data: makeBinarySTL(triangles: [nanTri]))) { error in
            XCTAssertEqual(error as? STLLoadError, .nonFiniteCoordinate)
        }
    }

    func testLoadValidASCIISTL() throws {
        let ascii = """
        solid bracket
          facet normal 0 0 0
            outer loop
              vertex 0 0 0
              vertex 10 0 0
              vertex 0 20 0
            endloop
          endfacet
          facet normal 0 1 0
            outer loop
              vertex 0 0 0
              vertex 0 0 5
              vertex 10 0 0
            endloop
          endfacet
        endsolid bracket
        """
        let mesh = try STLMeshLoader.load(data: Data(ascii.utf8))
        XCTAssertEqual(mesh.triangleCount, 2)
        XCTAssertEqual(mesh.originalCenter, SIMD3<Float>(5, 10, 2.5))
        XCTAssertEqual(mesh.geometry.sources(for: .vertex).first?.vectorCount, 6)
    }

    func testASCIISTLRejectsEmptyAndCorrupt() {
        let emptySolid = Data("solid empty\nendsolid empty\n".utf8)
        XCTAssertThrowsError(try STLMeshLoader.load(data: emptySolid)) { error in
            XCTAssertEqual(error as? STLLoadError, .noTriangles)
        }

        let unclosed = Data("""
        solid broken
          facet normal 0 0 1
            outer loop
              vertex 0 0 0
              vertex 1 0 0
            endloop
          endfacet
        endsolid broken
        """.utf8)
        XCTAssertThrowsError(try STLMeshLoader.load(data: unclosed)) { error in
            guard case .invalidASCIIFormat = error as? STLLoadError else {
                return XCTFail("Expected invalidASCIIFormat, got \(error)")
            }
        }
    }
}
