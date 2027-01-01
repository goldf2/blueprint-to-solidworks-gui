import { useEffect, useState } from "react";
import { FileText } from "lucide-react";
import { readLocalFileBlobUrl } from "../api";

interface DrawingPDFViewportProps {
  pdfPath: string;
  fallbackImagePath: string;
}

export function DrawingPDFViewport({ pdfPath, fallbackImagePath }: DrawingPDFViewportProps) {
  const [pdfUrl, setPdfUrl] = useState<string | null>(null);
  const [imgUrl, setImgUrl] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [preferImage, setPreferImage] = useState(false);

  useEffect(() => {
    setPreferImage(false);
  }, [pdfPath, fallbackImagePath]);

  useEffect(() => {
    let active = true;
    let currentPdfUrl: string | null = null;
    let currentImgUrl: string | null = null;

    setError("");
    setPdfUrl(null);
    setImgUrl(null);

    if (!pdfPath && !fallbackImagePath) {
      return undefined;
    }

    const load = async () => {
      setLoading(true);
      const usePdf = Boolean(pdfPath) && !preferImage;
      if (usePdf) {
        try {
          const url = await readLocalFileBlobUrl(pdfPath);
          if (!active) {
            URL.revokeObjectURL(url);
            return;
          }
          currentPdfUrl = url;
          setPdfUrl(url);
          setLoading(false);
          return;
        } catch (err) {
          if (!fallbackImagePath) {
            if (active) {
              setError(err instanceof Error ? err.message : String(err));
              setLoading(false);
            }
            return;
          }
        }
      }

      if (fallbackImagePath) {
        try {
          const url = await readLocalFileBlobUrl(fallbackImagePath);
          if (!active) {
            URL.revokeObjectURL(url);
            return;
          }
          currentImgUrl = url;
          setImgUrl(url);
        } catch (err) {
          if (active) {
            setError(err instanceof Error ? err.message : String(err));
          }
        }
      }
      if (active) setLoading(false);
    };

    void load();

    return () => {
      active = false;
      if (currentPdfUrl) URL.revokeObjectURL(currentPdfUrl);
      if (currentImgUrl) URL.revokeObjectURL(currentImgUrl);
    };
  }, [pdfPath, fallbackImagePath, preferImage]);

  if (!pdfPath && !fallbackImagePath) {
    return (
      <div className="viewport-empty">
        <FileText size={28} />
        <div>暂无 2D 工程图预览，请先执行建模</div>
      </div>
    );
  }

  return (
    <div className="viewport-surface">
      <div className="viewport-toolbar">
        <div className="viewport-toolbar-left">
          <span className="viewport-chip">{pdfUrl ? "2D PDF 工程图" : "2D 预览图"}</span>
        </div>
        {pdfPath && fallbackImagePath ? (
          <div className="viewport-toolbar-right">
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={() => setPreferImage((v) => !v)}
            >
              {preferImage ? "切换 PDF" : "切换预览图"}
            </button>
          </div>
        ) : null}
      </div>

      <div className="viewport-body">
        {pdfUrl ? (
          <iframe src={pdfUrl} title="2D 工程图 PDF" className="pdf-frame" />
        ) : imgUrl ? (
          <div className="image-fit-wrap">
            <img src={imgUrl} alt="2D 工程图预览" className="image-fit" />
          </div>
        ) : null}
        {loading ? <div className="viewport-overlay">正在加载 2D 工程图...</div> : null}
        {error ? <div className="viewport-banner-warn">{error}</div> : null}
      </div>
    </div>
  );
}
