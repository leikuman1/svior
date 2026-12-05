import { useCallback, useEffect, useRef, useState } from "react";
import type { ToastMessage } from "../components/Toast";

export function useToast() {
  const [toast, setToast] = useState<ToastMessage | null>(null);
  const timerRef = useRef<number | null>(null);

  const showNotice = useCallback((text: string, isError = false) => {
    setToast({ id: Date.now(), text, isError });
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
    }
    timerRef.current = window.setTimeout(
      () => {
        setToast(null);
        timerRef.current = null;
      },
      isError ? 7500 : 4200,
    );
  }, []);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
    };
  }, []);

  return { toast, showNotice };
}
