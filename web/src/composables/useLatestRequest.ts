import { onScopeDispose } from "vue";

/** Each independent list owns a sequence. Only its latest request may publish or finish. */
export function useLatestRequest() {
  let version = 0;
  let disposed = false;
  onScopeDispose(() => { disposed = true; });
  return () => {
    const current = ++version;
    return () => !disposed && current === version;
  };
}
