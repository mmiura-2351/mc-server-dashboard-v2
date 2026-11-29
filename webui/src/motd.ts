/**
 * A server's MOTD with Minecraft's legacy § formatting codes (issue #1655).
 *
 * The codes are read by the rules the relay uses for a stopped server's status,
 * which follow how the Java Edition client draws a MOTD in its server list
 * (RELAY.md Section 7): a code is case-insensitive, a colour code sets one of
 * the 16 colours and clears the formats, k, l, m, n and o add obfuscated, bold,
 * strikethrough, underlined and italic, any other code is dropped with its §,
 * and so is a trailing §. A line break stays in the text and the style carries
 * over it, and r resets to the style its line began with. One case table,
 * `relay/internal/mc/testdata/legacy_text_cases.json`, pins both readers.
 */

/** The server.properties key a MOTD is stored under, as a config override. */
export const MOTD_KEY = "motd";

export const MOTD_COLORS = [
  { code: "0", name: "black", hex: "#000000" },
  { code: "1", name: "dark_blue", hex: "#0000AA" },
  { code: "2", name: "dark_green", hex: "#00AA00" },
  { code: "3", name: "dark_aqua", hex: "#00AAAA" },
  { code: "4", name: "dark_red", hex: "#AA0000" },
  { code: "5", name: "dark_purple", hex: "#AA00AA" },
  { code: "6", name: "gold", hex: "#FFAA00" },
  { code: "7", name: "gray", hex: "#AAAAAA" },
  { code: "8", name: "dark_gray", hex: "#555555" },
  { code: "9", name: "blue", hex: "#5555FF" },
  { code: "a", name: "green", hex: "#55FF55" },
  { code: "b", name: "aqua", hex: "#55FFFF" },
  { code: "c", name: "red", hex: "#FF5555" },
  { code: "d", name: "light_purple", hex: "#FF55FF" },
  { code: "e", name: "yellow", hex: "#FFFF55" },
  { code: "f", name: "white", hex: "#FFFFFF" },
] as const;

export type MotdColor = (typeof MOTD_COLORS)[number]["name"];

export const MOTD_FORMATS = [
  { code: "l", name: "bold" },
  { code: "o", name: "italic" },
  { code: "n", name: "underlined" },
  { code: "m", name: "strikethrough" },
  { code: "k", name: "obfuscated" },
] as const;

export type MotdFormat = (typeof MOTD_FORMATS)[number]["name"];

/** A style the codes give text: only the properties set are present. */
export type MotdStyle = { color?: MotdColor } & {
  [F in MotdFormat]?: true;
};

/** A run of equally styled text: the shape of a text component's child. */
export type MotdRun = MotdStyle & { text: string };

/** One character (code point) of a MOTD and its style, for the editor. */
export interface MotdChar {
  ch: string;
  style: MotdStyle;
}

const colorByCode = new Map<string, MotdColor>(
  MOTD_COLORS.map((c) => [c.code, c.name]),
);
const formatByCode = new Map<string, MotdFormat>(
  MOTD_FORMATS.map((f) => [f.code, f.name]),
);

export function motdColorHex(color: MotdColor): string {
  return MOTD_COLORS.find((c) => c.name === color)?.hex ?? "";
}

export function sameStyle(a: MotdStyle, b: MotdStyle): boolean {
  return (
    a.color === b.color && MOTD_FORMATS.every((f) => a[f.name] === b[f.name])
  );
}

/** Split §-coded text into runs, by the rules in the module comment. */
export function parseMotd(text: string): MotdRun[] {
  const runs: MotdRun[] = [];
  let style: MotdStyle = {};
  let run: MotdStyle = {};
  let lineStart: MotdStyle = {};
  let buffer = "";
  const flush = () => {
    if (buffer !== "") {
      runs.push({ text: buffer, ...run });
      buffer = "";
    }
  };
  const chars = Array.from(text);
  for (let i = 0; i < chars.length; i++) {
    if (chars[i] !== "§") {
      if (!sameStyle(style, run)) {
        flush();
        run = style;
      }
      buffer += chars[i];
      if (chars[i] === "\n") {
        lineStart = style;
      }
      continue;
    }
    i++;
    if (i === chars.length) {
      break;
    }
    const code = chars[i].toLowerCase();
    const color = colorByCode.get(code);
    const format = formatByCode.get(code);
    if (color !== undefined) {
      style = { color };
    } else if (format !== undefined) {
      style = { ...style, [format]: true };
    } else if (code === "r") {
      style = lineStart;
    }
  }
  flush();
  return runs;
}

/**
 * A server's `motd` override as text, or "" when it has none. A value an older
 * save stored as JSON (a number) reads as the key-value editor shows it.
 */
export function motdOverride(config: Record<string, unknown>): string {
  const value = config[MOTD_KEY];
  if (value === undefined || value === null) {
    return "";
  }
  return typeof value === "string" ? value : JSON.stringify(value);
}

/** The text a MOTD shows, without its codes. */
export function motdPlainText(text: string): string {
  return parseMotd(text)
    .map((run) => run.text)
    .join("");
}

/** Each character of a MOTD with its style. */
export function motdChars(text: string): MotdChar[] {
  return parseMotd(text).flatMap(({ text: runText, ...style }) =>
    Array.from(runText, (ch) => ({ ch, style })),
  );
}

/**
 * Write styled characters back as §-coded text that {@link parseMotd} reads as
 * the same styles. Each line break is preceded by §r when a style is open, so
 * every line starts unstyled and §r always resets to no style.
 */
export function serializeMotd(chars: MotdChar[]): string {
  let out = "";
  let current: MotdStyle = {};
  for (const { ch, style } of chars) {
    if (ch === "\n") {
      if (!sameStyle(current, {})) {
        out += "§r";
        current = {};
      }
      out += ch;
      continue;
    }
    if (!sameStyle(style, current)) {
      const dropsFormat = MOTD_FORMATS.some(
        (f) => current[f.name] === true && style[f.name] !== true,
      );
      if (style.color !== current.color || dropsFormat) {
        const color = MOTD_COLORS.find((c) => c.name === style.color);
        out += color === undefined ? "§r" : `§${color.code}`;
        current = color === undefined ? {} : { color: color.name };
      }
      for (const f of MOTD_FORMATS) {
        if (style[f.name] === true && current[f.name] !== true) {
          out += `§${f.code}`;
        }
      }
      current = style;
    }
    out += ch;
  }
  return out;
}

/** `style` with `format` set or cleared. */
export function withFormat(
  style: MotdStyle,
  format: MotdFormat,
  on: boolean,
): MotdStyle {
  const rest: MotdStyle = { ...style };
  delete rest[format];
  return on ? { ...rest, [format]: true } : rest;
}

/**
 * The style text typed between `start` and `end` takes: the character before it
 * on its line, else the one after it, else none.
 */
export function typingStyle(
  chars: MotdChar[],
  start: number,
  end: number = start,
): MotdStyle {
  const before = chars[start - 1];
  if (before !== undefined && before.ch !== "\n") {
    return before.style;
  }
  const after = chars[end];
  if (after !== undefined && after.ch !== "\n") {
    return after.style;
  }
  return {};
}

/**
 * `chars` with their text replaced by `next`, each kept character keeping its
 * style. `caret` is where the edit left the cursor in `next`, as a UTF-16
 * offset the way a text box reports it. The edit ends there, so where equal
 * characters of different styles meet, the one at the cursor is the one
 * edited. A caret that does not fit the change falls back to the span between
 * the common start and end. Inserted text takes `typed.style` when that was
 * picked where the edit starts, or else {@link typingStyle}. A § is dropped
 * from `next`: in the text it would start a code.
 */
export function editMotdText(
  chars: MotdChar[],
  next: string,
  caret: number,
  typed: { at: number; style: MotdStyle } | null,
): MotdChar[] {
  const nextChars = Array.from(next).filter((ch) => ch !== "§");
  const at = Array.from(next.slice(0, caret)).filter((ch) => ch !== "§").length;
  let prefix = 0;
  while (
    prefix < chars.length &&
    prefix < nextChars.length &&
    chars[prefix].ch === nextChars[prefix]
  ) {
    prefix++;
  }
  // The old text after the edit is the new text after the caret.
  let end = at - (nextChars.length - chars.length);
  let insertEnd = at;
  const fits =
    end >= 0 &&
    end <= chars.length &&
    chars.slice(end).every((c, i) => c.ch === nextChars[at + i]);
  if (!fits) {
    let suffix = 0;
    while (
      suffix < chars.length - prefix &&
      suffix < nextChars.length - prefix &&
      chars[chars.length - 1 - suffix].ch ===
        nextChars[nextChars.length - 1 - suffix]
    ) {
      suffix++;
    }
    end = chars.length - suffix;
    insertEnd = nextChars.length - suffix;
  }
  const start = Math.min(prefix, end, insertEnd);
  const style =
    typed !== null && typed.at === start
      ? typed.style
      : typingStyle(chars, start, end);
  return [
    ...chars.slice(0, start),
    ...nextChars.slice(start, insertEnd).map((ch) => ({ ch, style })),
    ...chars.slice(end),
  ];
}

/**
 * Whether `text` holds a code the text box cannot show, which an edit there
 * drops: an unknown code (a `§x` hex colour among them) or a trailing §.
 */
export function motdHasHiddenCodes(text: string): boolean {
  return /§(?![0-9a-fk-or])/iu.test(text);
}

/** `chars` with `restyle` applied to the characters from `start` to `end`. */
export function restyleMotd(
  chars: MotdChar[],
  start: number,
  end: number,
  restyle: (style: MotdStyle) => MotdStyle,
): MotdChar[] {
  return chars.map((c, i) =>
    i >= start && i < end && c.ch !== "\n"
      ? { ch: c.ch, style: restyle(c.style) }
      : c,
  );
}
