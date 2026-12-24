import { type CSSProperties, useEffect, useState } from "react";
import { type MotdRun, motdColorHex, parseMotd } from "../motd.ts";

// The glyphs obfuscated text cycles through, as the client's random glyphs do.
const OBFUSCATED_GLYPHS =
  "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789#$%&?@";

function scramble(text: string): string {
  return Array.from(text, (ch) =>
    ch.trim() === ""
      ? ch
      : OBFUSCATED_GLYPHS[Math.floor(Math.random() * OBFUSCATED_GLYPHS.length)],
  ).join("");
}

function prefersReducedMotion(): boolean {
  return window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
}

// Obfuscated text shows random glyphs that change, as in the client (they stand
// still under prefers-reduced-motion); a screen reader gets the text itself.
function Obfuscated({ text }: { text: string }) {
  const [shown, setShown] = useState(() => scramble(text));
  useEffect(() => {
    setShown(scramble(text));
    if (prefersReducedMotion()) {
      return;
    }
    const timer = window.setInterval(() => setShown(scramble(text)), 100);
    return () => window.clearInterval(timer);
  }, [text]);
  return (
    <>
      <span aria-hidden="true">{shown}</span>
      <span className="visually-hidden">{text}</span>
    </>
  );
}

function runStyle(run: MotdRun): CSSProperties {
  const decoration = [
    run.underlined === true ? "underline" : "",
    run.strikethrough === true ? "line-through" : "",
  ]
    .filter((d) => d !== "")
    .join(" ");
  return {
    color: run.color === undefined ? undefined : motdColorHex(run.color),
    fontWeight: run.bold === true ? 700 : undefined,
    fontStyle: run.italic === true ? "italic" : undefined,
    textDecoration: decoration === "" ? undefined : decoration,
  };
}

/**
 * A §-coded MOTD drawn as styled text, its first two lines as the Minecraft
 * server list shows them. The text is only ever rendered as text, never as
 * markup.
 */
export function MotdText({ text }: { text: string }) {
  const lines: MotdRun[][] = [[]];
  for (const run of parseMotd(text)) {
    run.text.split("\n").forEach((part, i) => {
      if (i > 0) {
        lines.push([]);
      }
      if (part !== "") {
        lines[lines.length - 1].push({ ...run, text: part });
      }
    });
  }
  return (
    <span className="motd-text">
      {lines.slice(0, 2).map((line, i) => (
        // biome-ignore lint/suspicious/noArrayIndexKey: lines are positional
        <span className="motd-line" key={i}>
          {line.map((run, j) => (
            // biome-ignore lint/suspicious/noArrayIndexKey: runs are positional
            <span key={j} style={runStyle(run)}>
              {run.obfuscated === true ? (
                <Obfuscated text={run.text} />
              ) : (
                run.text
              )}
            </span>
          ))}
        </span>
      ))}
    </span>
  );
}
