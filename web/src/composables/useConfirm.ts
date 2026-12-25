import { reactive } from "vue";

export interface ConfirmOptions {
  title: string;
  message: string;
  target?: string;
  warning?: string;
  confirmLabel?: string;
  cancelLabel?: string;
  danger?: boolean;
  highDanger?: boolean;
  countdownSeconds?: number;
}

export interface ConfirmState {
  open: boolean;
  title: string;
  message: string;
  target: string;
  warning: string;
  confirmLabel: string;
  cancelLabel: string;
  danger: boolean;
  highDanger: boolean;
  countdownSeconds: number;
}

export const confirmState = reactive<ConfirmState>({
  open: false,
  title: "",
  message: "",
  target: "",
  warning: "",
  confirmLabel: "确认执行",
  cancelLabel: "取消",
  danger: true,
  highDanger: false,
  countdownSeconds: 2,
});

let activeResolver: ((ok: boolean) => void) | null = null;

export function confirmAction(options: ConfirmOptions, signal?: AbortSignal): Promise<boolean> {
  if (signal?.aborted) return Promise.resolve(false);
  if (activeResolver) {
    activeResolver(false);
    activeResolver = null;
  }
  confirmState.title = options.title;
  confirmState.message = options.message;
  confirmState.target = options.target ?? "";
  confirmState.warning = options.warning ?? "";
  confirmState.confirmLabel = options.confirmLabel ?? (options.danger === false ? "确认" : "确认执行");
  confirmState.cancelLabel = options.cancelLabel ?? "取消";
  confirmState.danger = options.danger !== false;
  confirmState.highDanger = Boolean(options.highDanger);
  confirmState.countdownSeconds = options.countdownSeconds ?? 2;
  confirmState.open = true;

  return new Promise<boolean>((resolve) => {
    const cancel = () => {
      if (activeResolver === finish) resolveConfirm(false);
    };
    const finish = (ok: boolean) => {
      signal?.removeEventListener("abort", cancel);
      resolve(ok);
    };
    activeResolver = finish;
    signal?.addEventListener("abort", cancel, { once: true });
  });
}

export function resolveConfirm(accepted: boolean) {
  confirmState.open = false;
  // A cancelled prompt may contain a memory excerpt from the previous room.
  confirmState.target = confirmState.message = confirmState.warning = "";
  const resolver = activeResolver;
  activeResolver = null;
  if (resolver) resolver(accepted);
}
