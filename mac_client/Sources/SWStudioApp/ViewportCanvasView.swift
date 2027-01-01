import AppKit
import PDFKit
import SWStudioCore
import SceneKit
import SwiftUI

struct ViewportCanvasView: View {
    @EnvironmentObject private var appState: AppState
    @State private var isDropTargeted: Bool = false

    var body: some View {
        VStack(spacing: 0) {
            if let task = appState.selectedTask {
                mainCanvas(for: task)
                Divider()
                logDrawerBar(for: task)
                if appState.showLogDrawer {
                    LogDrawerContent(task: task)
                        .frame(height: 170)
                }
            } else {
                emptyCanvas
            }
        }
        .background(Color(nsColor: .windowBackgroundColor))
        .overlay {
            if isDropTargeted {
                RoundedRectangle(cornerRadius: 12)
                    .strokeBorder(Color.accentColor, style: StrokeStyle(lineWidth: 2, dash: [8, 5]))
                    .background(Color.accentColor.opacity(0.06).clipShape(RoundedRectangle(cornerRadius: 12)))
                    .padding(10)
                    .allowsHitTesting(false)
            }
        }
        .onDrop(of: [.fileURL], isTargeted: $isDropTargeted) { providers in
            FileDropHelper.extractFileURLs(from: providers) { urls in
                appState.handleDroppedURLs(urls)
            }
        }
    }

    @ViewBuilder
    private func mainCanvas(for task: TaskItem) -> some View {
        switch appState.viewportMode {
        case .blueprint:
            BlueprintImageView(
                path: task.effectiveBlueprintPath,
                rotationDeg: task.rotationDeg,
                onRotateCW: {
                    Task { await appState.rotateTask(sourcePath: task.sourcePath, deltaDeg: 90) }
                }
            )
        case .preview3D:
            STLSceneContainerView(
                stlPath: task.stlPreviewPath,
                fallbackImagePath: task.preview3DPath
            )
        case .drawing2D:
            DrawingPDFContainerView(
                pdfPath: task.pdfPath,
                fallbackImagePath: task.previewDrwPath
            )
        case .split:
            HSplitView {
                BlueprintImageView(
                    path: task.effectiveBlueprintPath,
                    rotationDeg: task.rotationDeg,
                    onRotateCW: {
                        Task { await appState.rotateTask(sourcePath: task.sourcePath, deltaDeg: 90) }
                    }
                )
                .frame(minWidth: 220)

                STLSceneContainerView(
                    stlPath: task.stlPreviewPath,
                    fallbackImagePath: task.preview3DPath
                )
                .frame(minWidth: 220)
            }
        }
    }

    private var emptyCanvas: some View {
        VStack(spacing: 14) {
            Image(systemName: "cube.transparent")
                .font(.system(size: 48))
                .foregroundStyle(.secondary)
            Text("SolidWorks 建模工作台")
                .font(.title2.weight(.semibold))
            Text("拖入工程蓝图文件或文件夹开始解析、远程建模与 3D/2D 质检对照")
                .font(.callout)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .frame(maxWidth: 420)
            HStack(spacing: 10) {
                Button("导入蓝图或文件夹...") {
                    appState.promptImportFiles()
                }
                .buttonStyle(.borderedProminent)

                Button("配置远程 SW 节点...") {
                    appState.showRemoteSheet = true
                }
                .buttonStyle(.bordered)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .padding(32)
    }

    private func logDrawerBar(for task: TaskItem) -> some View {
        HStack(spacing: 8) {
            Button {
                withAnimation(.easeInOut(duration: 0.16)) {
                    appState.showLogDrawer.toggle()
                }
            } label: {
                HStack(spacing: 6) {
                    Image(systemName: appState.showLogDrawer ? "chevron.down" : "chevron.right")
                        .font(.caption.weight(.semibold))
                    Text("任务日志")
                        .font(.caption.weight(.semibold))
                    let count = appState.logsForSelectedTask.count
                    if count > 0 {
                        Text("\(count) 行")
                            .font(.caption2.monospacedDigit())
                            .foregroundStyle(.secondary)
                    }
                }
            }
            .buttonStyle(.plain)

            if let job = appState.activeJobForSelectedTask {
                ProgressView()
                    .controlSize(.mini)
                Text("正在执行 \(job.kind)...")
                    .font(.caption2)
                    .foregroundStyle(.orange)
                Button("停止") {
                    Task { await appState.cancelActiveJob(for: task) }
                }
                .font(.caption2)
                .buttonStyle(.bordered)
                .controlSize(.mini)
            }

            Spacer()

            if appState.showLogDrawer && !appState.logsForSelectedTask.isEmpty {
                Button("清空") {
                    appState.clearLogs(for: task)
                }
                .font(.caption2)
                .buttonStyle(.plain)
                .foregroundStyle(.secondary)
            }
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 6)
        .background(Color(nsColor: .controlBackgroundColor))
    }
}

private struct LogDrawerContent: View {
    @EnvironmentObject private var appState: AppState
    let task: TaskItem

    var body: some View {
        let lines = appState.logsForSelectedTask
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 2) {
                    if lines.isEmpty {
                        Text("暂无运行日志")
                            .font(.system(size: 11, design: .monospaced))
                            .foregroundStyle(.secondary)
                            .padding(.vertical, 8)
                    } else {
                        ForEach(Array(lines.enumerated()), id: \.offset) { idx, line in
                            Text(line)
                                .font(.system(size: 11, design: .monospaced))
                                .textSelection(.enabled)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .id(idx)
                        }
                    }
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 8)
            }
            .background(Color(nsColor: .textBackgroundColor))
            .onChange(of: lines.count) { _, newCount in
                if newCount > 0 {
                    withAnimation {
                        proxy.scrollTo(newCount - 1, anchor: .bottom)
                    }
                }
            }
        }
    }
}

// MARK: - Blueprint Image Viewer

struct BlueprintImageView: View {
    let path: String
    let rotationDeg: Int
    let onRotateCW: () -> Void

    @State private var cachedImage: NSImage?
    @State private var scale: CGFloat = 1.0
    @State private var zoomStart: CGFloat = 1.0
    @State private var offset: CGSize = .zero
    @State private var dragStart: CGSize = .zero

    var body: some View {
        ZStack(alignment: .topTrailing) {
            if let nsImage = cachedImage {
                GeometryReader { _ in
                    Image(nsImage: nsImage)
                        .resizable()
                        .aspectRatio(contentMode: .fit)
                        .scaleEffect(scale)
                        .offset(offset)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .simultaneousGesture(
                            DragGesture()
                                .onChanged { value in
                                    offset = CGSize(
                                        width: dragStart.width + value.translation.width,
                                        height: dragStart.height + value.translation.height
                                    )
                                }
                                .onEnded { _ in
                                    dragStart = offset
                                }
                        )
                        .simultaneousGesture(
                            MagnificationGesture()
                                .onChanged { value in
                                    scale = min(max(zoomStart * value, 0.25), 8.0)
                                }
                                .onEnded { _ in
                                    zoomStart = scale
                                }
                        )
                }
                .background(Color(nsColor: .underPageBackgroundColor))
                .clipped()
            } else if path.lowercased().hasSuffix(".pdf"),
                      FileManager.default.fileExists(atPath: path) {
                PDFKitRepresentable(url: URL(fileURLWithPath: path))
            } else {
                ViewportPlaceholder(
                    systemImage: "doc.text.image",
                    title: "暂无可预览的原蓝图",
                    subtitle: path.isEmpty ? "请先导入蓝图文件" : "文件不存在或格式需先解析生成预览图"
                )
            }

            HStack(spacing: 6) {
                Button {
                    scale = max(scale / 1.25, 0.25)
                    zoomStart = scale
                } label: {
                    Image(systemName: "minus.magnifyingglass")
                }
                .help("缩小")

                Button {
                    scale = 1.0
                    zoomStart = 1.0
                    offset = .zero
                    dragStart = .zero
                } label: {
                    Text(String(format: "%.0f%%", scale * 100))
                        .font(.caption2.monospacedDigit())
                        .frame(minWidth: 36)
                }
                .help("适应窗口")

                Button {
                    scale = min(scale * 1.25, 8.0)
                    zoomStart = scale
                } label: {
                    Image(systemName: "plus.magnifyingglass")
                }
                .help("放大")

                Divider()
                    .frame(height: 14)

                Button {
                    onRotateCW()
                } label: {
                    Label("\(rotationDeg)°", systemImage: "rotate.right")
                        .font(.caption2.monospacedDigit())
                }
                .help("顺时针旋转 90 度")
            }
            .buttonStyle(.borderless)
            .padding(.horizontal, 10)
            .padding(.vertical, 6)
            .background(.regularMaterial, in: Capsule())
            .padding(12)
        }
        .task(id: "\(path)|\(rotationDeg)") {
            await reloadImage()
        }
        .onChange(of: path) { _, _ in
            scale = 1.0
            zoomStart = 1.0
            offset = .zero
            dragStart = .zero
        }
    }

    private func reloadImage() async {
        guard !path.isEmpty, FileManager.default.fileExists(atPath: path) else {
            cachedImage = nil
            return
        }
        let targetPath = path
        let loaded = await Task.detached(priority: .userInitiated) { () -> NSImage? in
            NSImage(contentsOfFile: targetPath)
        }.value
        if !Task.isCancelled {
            cachedImage = loaded
        }
    }
}

// MARK: - SceneKit 3D STL Viewer

struct STLSceneContainerView: View {
    let stlPath: String
    let fallbackImagePath: String

    @State private var loadResult: STLLoadAttempt = .idle
    @State private var cameraResetToken: Int = 0

    private enum STLLoadAttempt {
        case idle
        case loaded(STLMeshData)
        case failed(String)
    }

    var body: some View {
        ZStack(alignment: .topTrailing) {
            switch loadResult {
            case .loaded(let mesh):
                STLSceneRepresentable(mesh: mesh, cameraResetToken: cameraResetToken)
                HStack(spacing: 8) {
                    Text("\(mesh.triangleCount) 三角面")
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.secondary)
                    Divider()
                        .frame(height: 14)
                    Button {
                        cameraResetToken &+= 1
                    } label: {
                        Label("等轴测", systemImage: "arrow.counterclockwise")
                            .font(.caption2)
                    }
                    .buttonStyle(.borderless)
                    .help("重置到等轴测视角")
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 6)
                .background(.regularMaterial, in: Capsule())
                .padding(12)

            case .failed(let message):
                if let fallback = loadImage(at: fallbackImagePath) {
                    VStack(spacing: 0) {
                        Image(nsImage: fallback)
                            .resizable()
                            .aspectRatio(contentMode: .fit)
                            .frame(maxWidth: .infinity, maxHeight: .infinity)
                            .background(Color(nsColor: .underPageBackgroundColor))
                        Text("STL 预览不可用（\(message)），已回退到 3D 渲染图")
                            .font(.caption2)
                            .foregroundStyle(.secondary)
                            .padding(.vertical, 6)
                    }
                } else {
                    ViewportPlaceholder(
                        systemImage: "cube",
                        title: "暂无 3D 预览",
                        subtitle: message
                    )
                }

            case .idle:
                if let fallback = loadImage(at: fallbackImagePath) {
                    Image(nsImage: fallback)
                        .resizable()
                        .aspectRatio(contentMode: .fit)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .background(Color(nsColor: .underPageBackgroundColor))
                } else {
                    ViewportPlaceholder(
                        systemImage: "cube",
                        title: "暂无 3D 模型预览",
                        subtitle: "完成远程 SolidWorks 建模后可在此旋转缩放检查 STL 模型"
                    )
                }
            }
        }
        .task(id: stlPath) {
            await reloadSTL()
        }
    }

    private func reloadSTL() async {
        guard !stlPath.isEmpty else {
            loadResult = .idle
            return
        }
        let url = URL(fileURLWithPath: stlPath)
        guard FileManager.default.fileExists(atPath: url.path) else {
            loadResult = .failed("STL 文件尚未生成")
            return
        }
        let result = await Task.detached(priority: .userInitiated) { () -> Result<STLMeshData, Error> in
            Result { try STLMeshLoader.load(contentsOf: url) }
        }.value

        switch result {
        case .success(let mesh):
            loadResult = .loaded(mesh)
            cameraResetToken &+= 1
        case .failure(let error):
            loadResult = .failed(error.localizedDescription)
        }
    }

    private func loadImage(at path: String) -> NSImage? {
        guard !path.isEmpty, FileManager.default.fileExists(atPath: path) else { return nil }
        return NSImage(contentsOfFile: path)
    }
}

private struct STLSceneRepresentable: NSViewRepresentable {
    let mesh: STLMeshData
    let cameraResetToken: Int

    final class Coordinator {
        var lastGeometryID: ObjectIdentifier?
        var lastResetToken: Int = -1
        weak var cameraNode: SCNNode?
    }

    func makeCoordinator() -> Coordinator {
        Coordinator()
    }

    func makeNSView(context: Context) -> SCNView {
        let view = SCNView()
        view.allowsCameraControl = true
        view.autoenablesDefaultLighting = false
        view.antialiasingMode = .multisampling4X
        view.backgroundColor = NSColor.underPageBackgroundColor
        view.scene = buildScene(mesh: mesh, coordinator: context.coordinator)
        context.coordinator.lastResetToken = cameraResetToken
        context.coordinator.lastGeometryID = ObjectIdentifier(mesh.geometry)
        return view
    }

    func updateNSView(_ view: SCNView, context: Context) {
        let currentGeometryID = ObjectIdentifier(mesh.geometry)
        if context.coordinator.lastGeometryID != currentGeometryID {
            view.scene = buildScene(mesh: mesh, coordinator: context.coordinator)
            context.coordinator.lastGeometryID = currentGeometryID
            context.coordinator.lastResetToken = cameraResetToken
        } else if context.coordinator.lastResetToken != cameraResetToken,
                  let cameraNode = context.coordinator.cameraNode {
            positionIsometricCamera(cameraNode, radius: max(mesh.boundingRadius, 1.0))
            context.coordinator.lastResetToken = cameraResetToken
        }
    }

    private func buildScene(mesh: STLMeshData, coordinator: Coordinator) -> SCNScene {
        let scene = SCNScene()

        let material = SCNMaterial()
        material.lightingModel = .physicallyBased
        material.diffuse.contents = NSColor(calibratedRed: 0.72, green: 0.77, blue: 0.83, alpha: 1.0)
        material.metalness.contents = 0.42
        material.roughness.contents = 0.36
        material.isDoubleSided = true
        mesh.geometry.materials = [material]

        let modelNode = SCNNode(geometry: mesh.geometry)
        modelNode.name = "cad_part"
        scene.rootNode.addChildNode(modelNode)

        let radius = max(mesh.boundingRadius, 1.0)

        let camera = SCNCamera()
        camera.automaticallyAdjustsZRange = true
        camera.fieldOfView = 38
        let cameraNode = SCNNode()
        cameraNode.camera = camera
        positionIsometricCamera(cameraNode, radius: radius)
        scene.rootNode.addChildNode(cameraNode)
        coordinator.cameraNode = cameraNode

        // Studio 3-point lighting tailored for CAD metal surfaces.
        let ambient = SCNLight()
        ambient.type = .ambient
        ambient.intensity = 320
        ambient.color = NSColor(calibratedWhite: 0.94, alpha: 1.0)
        let ambientNode = SCNNode()
        ambientNode.light = ambient
        scene.rootNode.addChildNode(ambientNode)

        let keyLight = SCNLight()
        keyLight.type = .directional
        keyLight.intensity = 950
        keyLight.color = NSColor(calibratedRed: 1.0, green: 0.98, blue: 0.95, alpha: 1.0)
        let keyNode = SCNNode()
        keyNode.light = keyLight
        keyNode.position = SCNVector3(radius * 2.5, radius * 3.0, radius * 2.5)
        keyNode.look(at: SCNVector3Zero)
        scene.rootNode.addChildNode(keyNode)

        let fillLight = SCNLight()
        fillLight.type = .directional
        fillLight.intensity = 420
        fillLight.color = NSColor(calibratedRed: 0.86, green: 0.92, blue: 1.0, alpha: 1.0)
        let fillNode = SCNNode()
        fillNode.light = fillLight
        fillNode.position = SCNVector3(-radius * 2.8, radius * 1.2, radius * 1.6)
        fillNode.look(at: SCNVector3Zero)
        scene.rootNode.addChildNode(fillNode)

        let rimLight = SCNLight()
        rimLight.type = .directional
        rimLight.intensity = 360
        rimLight.color = NSColor(calibratedWhite: 0.95, alpha: 1.0)
        let rimNode = SCNNode()
        rimNode.light = rimLight
        rimNode.position = SCNVector3(-radius * 1.5, -radius * 1.0, -radius * 2.5)
        rimNode.look(at: SCNVector3Zero)
        scene.rootNode.addChildNode(rimNode)

        return scene
    }

    private func positionIsometricCamera(_ node: SCNNode, radius: Float) {
        let distance = Double(radius * 3.1)
        let comp = distance / sqrt(3.0)
        node.position = SCNVector3(comp, comp, comp)
        node.look(at: SCNVector3Zero)
    }
}

// MARK: - 2D PDFKit Drawing Viewer

struct DrawingPDFContainerView: View {
    let pdfPath: String
    let fallbackImagePath: String

    var body: some View {
        if !pdfPath.isEmpty && FileManager.default.fileExists(atPath: pdfPath) {
            PDFKitRepresentable(url: URL(fileURLWithPath: pdfPath))
        } else if !fallbackImagePath.isEmpty,
                  FileManager.default.fileExists(atPath: fallbackImagePath),
                  let image = NSImage(contentsOfFile: fallbackImagePath) {
            Image(nsImage: image)
                .resizable()
                .aspectRatio(contentMode: .fit)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(Color(nsColor: .underPageBackgroundColor))
        } else {
            ViewportPlaceholder(
                systemImage: "doc.richtext",
                title: "暂无 2D 工程图预览",
                subtitle: "完成远程 SolidWorks 出图后将在此显示 PDF 工程图"
            )
        }
    }
}

struct PDFKitRepresentable: NSViewRepresentable {
    let url: URL

    func makeNSView(context: Context) -> PDFView {
        let pdfView = PDFView()
        pdfView.autoScales = true
        pdfView.displayMode = .singlePageContinuous
        pdfView.displaysPageBreaks = true
        pdfView.backgroundColor = NSColor.underPageBackgroundColor
        pdfView.document = PDFDocument(url: url)
        return pdfView
    }

    func updateNSView(_ pdfView: PDFView, context: Context) {
        if pdfView.document?.documentURL != url {
            pdfView.document = PDFDocument(url: url)
        }
    }
}

// MARK: - Shared Placeholder

private struct ViewportPlaceholder: View {
    let systemImage: String
    let title: String
    let subtitle: String

    var body: some View {
        VStack(spacing: 10) {
            Image(systemName: systemImage)
                .font(.system(size: 38))
                .foregroundStyle(.secondary)
            Text(title)
                .font(.headline)
            Text(subtitle)
                .font(.caption)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .frame(maxWidth: 360)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color(nsColor: .underPageBackgroundColor))
    }
}
