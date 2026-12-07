/** Multi-tier clipboard write helper that works across standalone browsers,
 * cross-origin desktop iframes (Tauri/WebView2), and non-HTTPS LAN/Tailscale origins.
 */

let nextBridgeRequestId = 1;

function copyViaExecCommand(text: string): boolean {
  if (typeof document === "undefined" || !document.body) {
    return false;
  }
  const activeElement = document.activeElement as HTMLElement | null;
  const selection = document.getSelection();
  const savedRanges: Range[] = [];
  if (selection) {
    for (let i = 0; i < selection.rangeCount; i += 1) {
      savedRanges.push(selection.getRangeAt(i).cloneRange());
    }
  }

  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.top = "0";
  textarea.style.left = "-9999px";
  textarea.style.width = "1px";
  textarea.style.height = "1px";
  textarea.style.opacity = "0";
  textarea.style.pointerEvents = "none";

  document.body.appendChild(textarea);
  let ok = false;
  try {
    textarea.focus({ preventScroll: true });
    textarea.select();
    textarea.setSelectionRange(0, text.length);
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  } finally {
    document.body.removeChild(textarea);
    if (selection) {
      selection.removeAllRanges();
      for (const range of savedRanges) {
        selection.addRange(range);
      }
    }
    if (activeElement && typeof activeElement.focus === "function") {
      try {
        activeElement.focus({ preventScroll: true });
      } catch {
        // Ignore focus restoration failures.
      }
    }
  }
  return ok;
}

function copyViaParentBridge(text: string): Promise<boolean> {
  if (typeof window === "undefined" || !window.parent || window.parent === window) {
    return Promise.resolve(false);
  }

  const requestId = `svior-copy-${Date.now()}-${nextBridgeRequestId++}`;

  return new Promise<boolean>((resolve) => {
    let settled = false;
    const finish = (ok: boolean) => {
      if (settled) {
        return;
      }
      settled = true;
      window.clearTimeout(timer);
      window.removeEventListener("message", onMessage);
      resolve(ok);
    };

    const onMessage = (event: MessageEvent) => {
      if (event.source !== window.parent) {
        return;
      }
      const data = event.data;
      if (
        data &&
        typeof data === "object" &&
        data.type === "svior:copy-result" &&
        data.requestId === requestId
      ) {
        finish(Boolean(data.ok));
      }
    };

    const timer = window.setTimeout(() => finish(false), 800);
    window.addEventListener("message", onMessage);

    try {
      window.parent.postMessage(
        { type: "svior:copy-text", requestId, text },
        "*",
      );
    } catch {
      finish(false);
    }
  });
}

export async function copyToClipboard(text: string): Promise<boolean> {
  if (
    typeof navigator !== "undefined" &&
    typeof window !== "undefined" &&
    window.isSecureContext &&
    navigator.clipboard?.writeText
  ) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to execCommand and desktop parent bridge.
    }
  }

  if (copyViaExecCommand(text)) {
    return true;
  }

  return copyViaParentBridge(text);
}
