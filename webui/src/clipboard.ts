import { whileSessionLasts } from "./auth/sessionEnd.ts";

// Copy text to the clipboard, with an execCommand fallback for insecure
// contexts, where the browser has no `navigator.clipboard`.
export function copyToClipboard(text: string): Promise<void> {
  if (navigator.clipboard?.writeText) {
    // The browser may ask for permission first.
    return whileSessionLasts(navigator.clipboard.writeText(text));
  }
  return new Promise((resolve, reject) => {
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(ta);
      if (ok) {
        resolve();
      } else {
        reject();
      }
    } catch {
      reject();
    }
  });
}
