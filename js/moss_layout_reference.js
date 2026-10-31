const MAX_FILE_BYTES = 20 * 1024 * 1024;
const MAX_IMAGE_BYTES = 6 * 1024 * 1024;
const TYPES = new Set(["image/png", "image/jpeg", "image/webp"]);

export function imageFile(files) {
  return Array.from(files ?? []).find(file => TYPES.has(file.type)) ?? null;
}

export async function prepareReference(file) {
  if (!TYPES.has(file?.type)) throw new Error("参考图片支持 PNG、JPEG 和 WebP");
  if (file.size > MAX_FILE_BYTES) throw new Error("原图超过 20 MB，请缩小后重新添加");
  const url = URL.createObjectURL(file);
  try {
    const image = new Image();
    image.src = url;
    await image.decode();
    const scale = Math.min(1, 2048 / Math.max(image.naturalWidth, image.naturalHeight));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(image.naturalWidth * scale));
    canvas.height = Math.max(1, Math.round(image.naturalHeight * scale));
    const context = canvas.getContext("2d");
    context.fillStyle = "white"; context.fillRect(0, 0, canvas.width, canvas.height);
    context.drawImage(image, 0, 0, canvas.width, canvas.height);
    const data = canvas.toDataURL("image/jpeg", .9);
    if (data.length > MAX_IMAGE_BYTES * 4 / 3 + 128) throw new Error("参考图片过大，请缩小后重新添加");
    return { data, name: file.name || "粘贴的图片" };
  } finally { URL.revokeObjectURL(url); }
}
