import { useEffect, type RefObject } from "react";

/** Calls onClose on a press outside `ref`, or on Escape, while `active`. */
export function useClickOutside(ref: RefObject<HTMLElement>, active: boolean, onClose: () => void) {
  useEffect(() => {
    if (!active) return;
    const onPointer = (e: PointerEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) onClose();
    };
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    document.addEventListener("pointerdown", onPointer);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onPointer);
      document.removeEventListener("keydown", onKey);
    };
    // onClose is a new function on every render; re-subscribing for it is not needed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ref, active]);
}
