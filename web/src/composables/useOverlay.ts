interface OverlayEntry {
  id: string;
  onClose: () => void;
  previousFocus: HTMLElement | null;
}

const stack: OverlayEntry[] = [];
let listenerAttached = false;
let savedBodyOverflow: string | null = null;
let idCounter = 0;

function onGlobalKeydown(e: KeyboardEvent) {
  if (e.key !== "Escape") return;
  const top = stack[stack.length - 1];
  if (!top) return;
  e.preventDefault();
  e.stopImmediatePropagation();
  top.onClose();
}

function syncBodyLock() {
  if (typeof document === "undefined") return;
  if (stack.length > 0) {
    if (savedBodyOverflow === null) {
      savedBodyOverflow = document.body.style.overflow;
    }
    document.body.style.overflow = "hidden";
    if (!listenerAttached) {
      window.addEventListener("keydown", onGlobalKeydown, true);
      listenerAttached = true;
    }
  } else {
    if (savedBodyOverflow !== null) {
      document.body.style.overflow = savedBodyOverflow;
      savedBodyOverflow = null;
    }
    if (listenerAttached) {
      window.removeEventListener("keydown", onGlobalKeydown, true);
      listenerAttached = false;
    }
  }
}

export function createOverlayId(prefix = "overlay"): string {
  idCounter += 1;
  return `${prefix}-${idCounter}`;
}

export function pushOverlay(id: string, onClose: () => void): void {
  const existingIdx = stack.findIndex((item) => item.id === id);
  if (existingIdx >= 0) {
    stack.splice(existingIdx, 1);
  }
  const previousFocus =
    typeof document !== "undefined" && document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null;
  stack.push({ id, onClose, previousFocus });
  syncBodyLock();
}

export function popOverlay(id: string): void {
  const idx = stack.findIndex((item) => item.id === id);
  if (idx < 0) return;
  const [removed] = stack.splice(idx, 1);
  syncBodyLock();
  if (removed?.previousFocus && typeof removed.previousFocus.focus === "function") {
    window.setTimeout(() => {
      try {
        removed.previousFocus?.focus();
      } catch {
        // ignore detached elements
      }
    }, 0);
  }
}
