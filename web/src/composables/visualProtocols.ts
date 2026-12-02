export interface ImageProviderPreset {
  id: "google" | "openai" | "xai" | "dashscope" | "mock";
  label: string;
  shortLabel: string;
  defaultBase: string;
  defaultModel: string;
  modelExamples: string;
  hint: string;
}

export const IMAGE_PROVIDER_PRESETS: ImageProviderPreset[] = [
  {
    id: "google",
    label: "Google Gemini / Imagen",
    shortLabel: "Google Gemini",
    defaultBase: "https://generativelanguage.googleapis.com",
    defaultModel: "gemini-2.5-flash-image-preview",
    modelExamples: "gemini-2.5-flash-image-preview / imagen-3.0-generate-002",
    hint: "Google Gemini 原生多模态生图与图像编辑协议",
  },
  {
    id: "openai",
    label: "OpenAI Images 兼容",
    shortLabel: "OpenAI 兼容",
    defaultBase: "https://api.openai.com/v1",
    defaultModel: "gpt-image-1",
    modelExamples: "gpt-image-1 / dall-e-3",
    hint: "OpenAI /images/generations 与 /images/edits 兼容接口",
  },
  {
    id: "xai",
    label: "xAI (Grok Imagine)",
    shortLabel: "xAI Grok",
    defaultBase: "https://api.x.ai/v1",
    defaultModel: "grok-imagine-image",
    modelExamples: "grok-imagine-image / grok-2-image",
    hint: "xAI Grok Imagine 文生图 (/images/generations) 与图生图编辑 (/images/edits)",
  },
  {
    id: "dashscope",
    label: "阿里云百炼 (DashScope / 通义万相 / Qwen-Image)",
    shortLabel: "阿里云 DashScope",
    defaultBase: "https://dashscope.aliyuncs.com",
    defaultModel: "wan2.7-image-pro",
    modelExamples: "wan2.7-image-pro / qwen-image-2.0 / wanx2.1-t2i-turbo",
    hint: "阿里云百炼：自动适配同步多模态 (wan2.7 / wan2.6 / qwen-image) 与异步任务轮询 (wanx)",
  },
  {
    id: "mock",
    label: "本地模拟（测试用）",
    shortLabel: "本地模拟",
    defaultBase: "",
    defaultModel: "mock-v1",
    modelExamples: "mock-v1",
    hint: "离线占位图生成，不发起外部网络请求",
  },
];

export function normalizeImageProvider(raw: unknown): string {
  const s = String(raw ?? "").trim().toLowerCase();
  if (s === "aliyun" || s === "alibaba" || s === "bailian" || s === "qwen" || s === "wanx") return "dashscope";
  if (s === "grok") return "xai";
  return s;
}

export function getImageProviderPreset(raw: unknown): ImageProviderPreset | null {
  const norm = normalizeImageProvider(raw);
  if (!norm) return null;
  return IMAGE_PROVIDER_PRESETS.find((p) => p.id === norm) ?? null;
}

export function imageFieldPlaceholder(key: string, currentProvider: unknown): string {
  const k = key.trim().toLowerCase();
  const preset = getImageProviderPreset(currentProvider);
  if (k === "image_api_base" || k === "image_base_url") {
    return preset?.defaultBase ? `默认：${preset.defaultBase}` : "留空使用所选协议默认接口地址";
  }
  if (k === "image_model" || k === "image_edit_model") {
    return preset?.modelExamples ? `推荐：${preset.modelExamples}` : "留空使用默认生图模型";
  }
  return "";
}
