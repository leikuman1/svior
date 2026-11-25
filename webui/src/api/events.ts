/** Resilient WebSocket subscription for /api/events.
 * Routes ephemeral llm_delta chunks immediately to streaming listeners while
 * forwarding state-changing bus events to wakeup listeners.
 */

import type { BusEventRecord } from "../types/api";

export type EventListener = (event: BusEventRecord) => void;

export function connectEventStream(onEvent: EventListener): () => void {
  let socket: WebSocket | null = null;
  let reconnectTimer: number | null = null;
  let disposed = false;

  function openSocket(): void {
    if (disposed) {
      return;
    }
    const protocol = window.location.protocol === "https:" ? "wss" : "ws";
    const url = `${protocol}://${window.location.host}/api/events`;
    const ws = new WebSocket(url);
    socket = ws;

    ws.onmessage = (messageEvent) => {
      try {
        const parsed = JSON.parse(String(messageEvent.data)) as BusEventRecord;
        onEvent(parsed);
      } catch {
        // Ignore malformed non-JSON frames.
      }
    };

    ws.onclose = () => {
      if (disposed) {
        return;
      }
      reconnectTimer = window.setTimeout(openSocket, 2500);
    };

    ws.onerror = () => {
      ws.close();
    };
  }

  openSocket();

  return () => {
    disposed = true;
    if (reconnectTimer !== null) {
      window.clearTimeout(reconnectTimer);
    }
    if (socket) {
      socket.onclose = null;
      socket.onerror = null;
      socket.onmessage = null;
      socket.close();
    }
  };
}
