// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "SWStudioApp",
    defaultLocalization: "zh-Hans",
    platforms: [
        .macOS(.v14)
    ],
    products: [
        .library(
            name: "SWStudioCore",
            targets: ["SWStudioCore"]
        ),
        .executable(
            name: "SWStudioApp",
            targets: ["SWStudioApp"]
        )
    ],
    targets: [
        .target(
            name: "SWStudioCore",
            path: "Sources/SWStudioCore",
            linkerSettings: [
                .linkedFramework("Foundation"),
                .linkedFramework("AppKit"),
                .linkedFramework("SceneKit")
            ]
        ),
        .executableTarget(
            name: "SWStudioApp",
            dependencies: ["SWStudioCore"],
            path: "Sources/SWStudioApp",
            linkerSettings: [
                .linkedFramework("SwiftUI"),
                .linkedFramework("AppKit"),
                .linkedFramework("SceneKit"),
                .linkedFramework("PDFKit"),
                .linkedFramework("UniformTypeIdentifiers")
            ]
        ),
        .testTarget(
            name: "SWStudioTests",
            dependencies: ["SWStudioCore"],
            path: "Tests/SWStudioTests"
        )
    ],
    swiftLanguageVersions: [.v5]
)
