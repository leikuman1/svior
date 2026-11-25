export interface ToastMessage {
  id: number;
  text: string;
  isError: boolean;
}

export function Toast({ message }: { message: ToastMessage | null }) {
  if (!message) {
    return null;
  }
  return (
    <div
      className={`toast${message.isError ? " is-error" : ""}`}
      role="status"
      aria-live="polite"
    >
      {message.text}
    </div>
  );
}
