import { useEffect, useRef, useState } from "react";
import * as THREE from "three";
import { OrbitControls } from "three/examples/jsm/controls/OrbitControls.js";
import { RotateCcw, Grid3X3, Box } from "lucide-react";
import { readLocalFileBlobUrl, readLocalFileBytes } from "../api";
import { parseSTL } from "../stlParser";

interface STLViewportProps {
  stlPath: string;
  fallbackImagePath: string;
}

export function STLViewport({ stlPath, fallbackImagePath }: STLViewportProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const resetCameraRef = useRef<(() => void) | null>(null);
  const materialRef = useRef<THREE.MeshStandardMaterial | null>(null);

  const [wireframe, setWireframe] = useState(false);
  const [triangleCount, setTriangleCount] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [fallbackUrl, setFallbackUrl] = useState<string | null>(null);

  useEffect(() => {
    if (materialRef.current) {
      materialRef.current.wireframe = wireframe;
      materialRef.current.needsUpdate = true;
    }
  }, [wireframe]);

  useEffect(() => {
    let active = true;
    let currentFallbackBlobUrl: string | null = null;

    setError("");
    setTriangleCount(null);
    setFallbackUrl(null);

    if (!stlPath && !fallbackImagePath) {
      return undefined;
    }

    // Fallback image loader when STL is unavailable or parsing fails.
    const loadFallbackImage = async (reason?: string) => {
      if (!active) return;
      if (!fallbackImagePath) {
        if (reason) setError(reason);
        setLoading(false);
        return;
      }
      try {
        const blobUrl = await readLocalFileBlobUrl(fallbackImagePath);
        if (!active) {
          URL.revokeObjectURL(blobUrl);
          return;
        }
        currentFallbackBlobUrl = blobUrl;
        setFallbackUrl(blobUrl);
        if (reason) setError(reason);
      } catch (err) {
        if (active) {
          setError(reason || (err instanceof Error ? err.message : String(err)));
        }
      } finally {
        if (active) setLoading(false);
      }
    };

    if (!stlPath) {
      setLoading(true);
      void loadFallbackImage();
      return () => {
        active = false;
        if (currentFallbackBlobUrl) {
          URL.revokeObjectURL(currentFallbackBlobUrl);
        }
      };
    }

    const container = containerRef.current;
    if (!container) return undefined;

    let renderer: THREE.WebGLRenderer | null = null;
    let scene: THREE.Scene | null = null;
    let camera: THREE.PerspectiveCamera | null = null;
    let controls: OrbitControls | null = null;
    let geometry: THREE.BufferGeometry | null = null;
    let material: THREE.MeshStandardMaterial | null = null;
    let mesh: THREE.Mesh | null = null;
    let rafId: number | null = null;
    let resizeObserver: ResizeObserver | null = null;

    const cleanupThree = () => {
      resetCameraRef.current = null;
      materialRef.current = null;
      if (rafId !== null) {
        cancelAnimationFrame(rafId);
        rafId = null;
      }
      if (resizeObserver) {
        resizeObserver.disconnect();
        resizeObserver = null;
      }
      if (controls) {
        controls.dispose();
        controls = null;
      }
      if (geometry) {
        geometry.dispose();
        geometry = null;
      }
      if (material) {
        material.dispose();
        material = null;
      }
      if (scene && mesh) {
        scene.remove(mesh);
        mesh = null;
      }
      if (renderer) {
        renderer.dispose();
        if (renderer.domElement.parentNode === container) {
          container.removeChild(renderer.domElement);
        }
        renderer = null;
      }
    };

    const loadAndRenderSTL = async () => {
      setLoading(true);
      try {
        const { bytes } = await readLocalFileBytes(stlPath);
        if (!active) return;

        const parsed = parseSTL(bytes);
        if (!active) return;

        const width = Math.max(container.clientWidth, 1);
        const height = Math.max(container.clientHeight, 1);

        scene = new THREE.Scene();
        scene.background = new THREE.Color(0x161920);

        camera = new THREE.PerspectiveCamera(40, width / height, 0.1, Math.max(10000, parsed.boundingRadius * 40));

        renderer = new THREE.WebGLRenderer({ antialias: true, alpha: false });
        renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
        renderer.setSize(width, height);
        renderer.toneMapping = THREE.ACESFilmicToneMapping;
        renderer.toneMappingExposure = 1.05;
        container.innerHTML = "";
        container.appendChild(renderer.domElement);

        // 3-point + ambient CAD studio lighting.
        const ambient = new THREE.AmbientLight(0xdce6f5, 0.65);
        scene.add(ambient);

        const hemi = new THREE.HemisphereLight(0xf1f5ff, 0x262c38, 0.45);
        scene.add(hemi);

        const keyLight = new THREE.DirectionalLight(0xffffff, 1.35);
        keyLight.position.set(1.8, 2.4, 2.2);
        scene.add(keyLight);

        const fillLight = new THREE.DirectionalLight(0x9fc2ff, 0.6);
        fillLight.position.set(-2.2, 0.6, 1.4);
        scene.add(fillLight);

        const rimLight = new THREE.DirectionalLight(0xeef4ff, 0.75);
        rimLight.position.set(-1.2, 1.6, -2.5);
        scene.add(rimLight);

        geometry = new THREE.BufferGeometry();
        geometry.setAttribute("position", new THREE.BufferAttribute(parsed.positions, 3));
        geometry.setAttribute("normal", new THREE.BufferAttribute(parsed.normals, 3));
        geometry.computeBoundingSphere();

        material = new THREE.MeshStandardMaterial({
          color: 0xaab6c8,
          metalness: 0.48,
          roughness: 0.34,
          wireframe,
          side: THREE.DoubleSide,
        });
        materialRef.current = material;

        mesh = new THREE.Mesh(geometry, material);
        scene.add(mesh);

        const radius = Math.max(parsed.boundingRadius, 1);
        const gridSize = radius * 3.5;
        const grid = new THREE.GridHelper(gridSize, 16, 0x3b4558, 0x252b37);
        grid.position.y = parsed.boundsMin[1] - radius * 0.04;
        scene.add(grid);

        controls = new OrbitControls(camera, renderer.domElement);
        controls.enableDamping = true;
        controls.dampingFactor = 0.08;
        controls.minDistance = radius * 0.3;
        controls.maxDistance = radius * 12;

        const applyIsometric = () => {
          if (!camera || !controls) return;
          const dist = radius * 2.7;
          camera.position.set(dist * 0.75, dist * 0.65, dist * 0.75);
          controls.target.set(0, 0, 0);
          controls.update();
        };
        applyIsometric();
        resetCameraRef.current = applyIsometric;

        resizeObserver = new ResizeObserver(() => {
          if (!renderer || !camera) return;
          const w = Math.max(container.clientWidth, 1);
          const h = Math.max(container.clientHeight, 1);
          camera.aspect = w / h;
          camera.updateProjectionMatrix();
          renderer.setSize(w, h);
        });
        resizeObserver.observe(container);

        const animate = () => {
          if (!active || !renderer || !scene || !camera || !controls) return;
          rafId = requestAnimationFrame(animate);
          controls.update();
          renderer.render(scene, camera);
        };
        animate();

        setTriangleCount(parsed.triangleCount);
        setLoading(false);
      } catch (err) {
        cleanupThree();
        const msg = err instanceof Error ? err.message : String(err);
        await loadFallbackImage(`3D STL 加载失败，已切换静态预览: ${msg}`);
      }
    };

    void loadAndRenderSTL();

    return () => {
      active = false;
      cleanupThree();
      if (currentFallbackBlobUrl) {
        URL.revokeObjectURL(currentFallbackBlobUrl);
      }
    };
  }, [stlPath, fallbackImagePath]);

  if (!stlPath && !fallbackImagePath) {
    return (
      <div className="viewport-empty">
        <Box size={28} />
        <div>暂无 3D 预览，请先执行建模</div>
      </div>
    );
  }

  return (
    <div className="viewport-surface">
      <div className="viewport-toolbar">
        <div className="viewport-toolbar-left">
          <span className="viewport-chip">
            {triangleCount !== null
              ? `STL 网格: ${triangleCount.toLocaleString()} 面`
              : fallbackUrl
                ? "静态 3D 渲染"
                : "3D 预览"}
          </span>
        </div>
        {stlPath && !fallbackUrl ? (
          <div className="viewport-toolbar-right">
            <button
              type="button"
              className={`btn btn-sm ${wireframe ? "btn-primary" : "btn-secondary"}`}
              onClick={() => setWireframe((v) => !v)}
              title="切换线框模式"
            >
              <Grid3X3 size={13} />
              <span>线框</span>
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={() => resetCameraRef.current?.()}
              title="重置等轴测视角"
            >
              <RotateCcw size={13} />
              <span>等轴测</span>
            </button>
          </div>
        ) : null}
      </div>

      <div className="viewport-body">
        <div
          ref={containerRef}
          className="three-container"
          style={{ display: fallbackUrl ? "none" : "block" }}
        />
        {fallbackUrl ? (
          <div className="image-fit-wrap">
            <img src={fallbackUrl} alt="3D 静态预览" className="image-fit" />
          </div>
        ) : null}
        {loading ? <div className="viewport-overlay">正在加载 3D 模型...</div> : null}
        {error ? <div className="viewport-banner-warn">{error}</div> : null}
      </div>
    </div>
  );
}
