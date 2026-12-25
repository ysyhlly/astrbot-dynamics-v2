export interface CharacterCheck {
  status?: string;
  issues?: string[];
  reason?: string;
  message?: string;
  checked_images?: number;
  total_images?: number;
}

export interface CheckCapability {
  state: "unsupported" | "local" | "host_default";
  enabled: boolean;
  message: string;
}

export function checkLabel(result?: CharacterCheck | null): string {
  if (!result) return "角色未核对";
  if (result.status === "mismatch") return "角色外观不一致";
  if (
    result.status === "pass" && Array.isArray(result.issues) && result.issues.length === 0 &&
    result.checked_images && result.checked_images === result.total_images
  ) return "角色核对通过";
  if (result.status === "skipped" || result.reason === "check_disabled") return "角色未核对，核对已关闭";
  if (result.message?.startsWith("角色未核对")) return result.message;
  if (result.reason?.startsWith("check_failed:")) return "角色未核对，请检查本地识图授权和模型配置";
  if (result.reason === "missing_output_or_reference") return "角色未核对，缺少参考图或输出图";
  if (result.reason === "partial_image_check") return "角色未核对完整，部分图片未经检查";
  return "角色未核对，未获得有效结论";
}
