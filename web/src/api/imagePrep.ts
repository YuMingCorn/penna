const MAX_RESIZE_BYTES = 3.5 * 1024 * 1024;
const MAX_LONG_EDGE_PX = 2048;

const RASTER_IMAGE_EXTS = new Set([".png", ".jpg", ".jpeg", ".jpe", ".webp", ".gif", ".bmp"]);

export function isRasterImagePath(relPath: string): boolean {
  const idx = relPath.lastIndexOf(".");
  if (idx < 0) return false;
  return RASTER_IMAGE_EXTS.has(relPath.slice(idx).toLowerCase());
}

export function formatByteSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function replaceExtension(name: string, newExt: string): string {
  const dot = name.lastIndexOf(".");
  const stem = dot > 0 ? name.slice(0, dot) : name;
  return `${stem}${newExt}`;
}

function canvasToBlob(
  canvas: HTMLCanvasElement,
  mimeType: string,
  quality?: number
): Promise<Blob | null> {
  return new Promise((resolve) => {
    try {
      canvas.toBlob((blob) => resolve(blob), mimeType, quality);
    } catch {
      resolve(null);
    }
  });
}

async function decodeImageSizeAndDraw(
  blob: Blob
): Promise<{ width: number; height: number; draw: (ctx: CanvasRenderingContext2D, w: number, h: number) => void } | null> {
  if (typeof createImageBitmap === "function") {
    try {
      const bitmap = await createImageBitmap(blob);
      return {
        width: bitmap.width,
        height: bitmap.height,
        draw: (ctx, w, h) => {
          ctx.drawImage(bitmap, 0, 0, w, h);
          bitmap.close();
        },
      };
    } catch {
    }
  }
  if (typeof Image === "undefined" || typeof URL === "undefined") {
    return null;
  }
  const objectUrl = URL.createObjectURL(blob);
  try {
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const el = new Image();
      el.onload = () => resolve(el);
      el.onerror = () => reject(new Error("Image decode failed"));
      el.src = objectUrl;
    });
    return {
      width: img.naturalWidth,
      height: img.naturalHeight,
      draw: (ctx, w, h) => {
        ctx.drawImage(img, 0, 0, w, h);
      },
    };
  } catch {
    return null;
  } finally {
    URL.revokeObjectURL(objectUrl);
  }
}

export interface PreparedUpload {
  blob: Blob;
  filename: string;
  contentType: string;
}

/**
 * Downscale oversized raster images (>3.5 MB or >2048 px long edge) using native <canvas>
 * before uploading. Skips animated GIFs and non-images, and gracefully falls back to the
 * original blob if canvas APIs are unavailable or encoding fails.
 */
export async function prepareAttachmentBlob(
  file: File | Blob,
  filename?: string
): Promise<PreparedUpload> {
  const originalName =
    filename ||
    (file instanceof File && file.name ? file.name : file.type.startsWith("image/") ? "image.png" : "upload.bin");
  const originalType = file.type || "application/octet-stream";

  const looksImage = originalType.startsWith("image/") || isRasterImagePath(originalName);
  const isGif = originalType === "image/gif" || originalName.toLowerCase().endsWith(".gif");

  if (!looksImage || isGif || typeof document === "undefined") {
    return { blob: file, filename: originalName, contentType: originalType };
  }

  const decoded = await decodeImageSizeAndDraw(file);
  if (!decoded || decoded.width <= 0 || decoded.height <= 0) {
    return { blob: file, filename: originalName, contentType: originalType };
  }

  const longEdge = Math.max(decoded.width, decoded.height);
  const needsResize = file.size > MAX_RESIZE_BYTES || longEdge > MAX_LONG_EDGE_PX;
  if (!needsResize) {
    return { blob: file, filename: originalName, contentType: originalType };
  }

  const scale = longEdge > MAX_LONG_EDGE_PX ? MAX_LONG_EDGE_PX / longEdge : 1;
  const targetW = Math.max(1, Math.round(decoded.width * scale));
  const targetH = Math.max(1, Math.round(decoded.height * scale));

  const canvas = document.createElement("canvas");
  canvas.width = targetW;
  canvas.height = targetH;
  const ctx = canvas.getContext("2d");
  if (!ctx) {
    return { blob: file, filename: originalName, contentType: originalType };
  }
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = "high";
  decoded.draw(ctx, targetW, targetH);

  const candidates: { mime: string; ext: string; quality?: number }[] = [
    { mime: "image/webp", ext: ".webp", quality: 0.86 },
    { mime: "image/jpeg", ext: ".jpg", quality: 0.85 },
    { mime: "image/jpeg", ext: ".jpg", quality: 0.72 },
  ];

  let bestBlob: Blob | null = null;
  let bestExt = "";
  let bestMime = originalType;

  for (const cand of candidates) {
    const out = await canvasToBlob(canvas, cand.mime, cand.quality);
    if (!out || out.type !== cand.mime) continue;
    if (!bestBlob || out.size < bestBlob.size) {
      bestBlob = out;
      bestExt = cand.ext;
      bestMime = cand.mime;
    }
    if (out.size <= MAX_RESIZE_BYTES) {
      break;
    }
  }

  if (!bestBlob || (bestBlob.size >= file.size && longEdge <= MAX_LONG_EDGE_PX)) {
    return { blob: file, filename: originalName, contentType: originalType };
  }

  return {
    blob: bestBlob,
    filename: replaceExtension(originalName, bestExt),
    contentType: bestMime,
  };
}
