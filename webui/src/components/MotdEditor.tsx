import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { t } from "../i18n/index.ts";
import {
  editMotdText,
  MOTD_COLORS,
  MOTD_FORMATS,
  type MotdFormat,
  type MotdStyle,
  motdChars,
  motdHasHiddenCodes,
  motdPlainText,
  restyleMotd,
  serializeMotd,
  typingStyle,
  withFormat,
} from "../motd.ts";
import { MotdText } from "./MotdText.tsx";

// The letter each format button shows; its accessible name is the full label.
const FORMAT_GLYPH: Record<MotdFormat, string> = {
  bold: "B",
  italic: "I",
  underlined: "U",
  strikethrough: "S",
  obfuscated: "?",
};

// The code point index of a UTF-16 offset into `text`, such as a selection end.
function codePointIndex(text: string, offset: number): number {
  return Array.from(text.slice(0, offset)).length;
}

// Where undo or redo leaves the cursor when it turns `text` into `next`: after
// the text it changed, as a UTF-16 offset into `next`. Null when the text is
// the same, as after a recolour is undone, so the selection stays.
function changeEnd(text: string, next: string): number | null {
  if (text === next) {
    return null;
  }
  const before = Array.from(text);
  const after = Array.from(next);
  let prefix = 0;
  while (
    prefix < before.length &&
    prefix < after.length &&
    before[prefix] === after[prefix]
  ) {
    prefix++;
  }
  let suffix = 0;
  while (
    suffix < before.length - prefix &&
    suffix < after.length - prefix &&
    before[before.length - 1 - suffix] === after[after.length - 1 - suffix]
  ) {
    suffix++;
  }
  return after.slice(0, after.length - suffix).join("").length;
}

/**
 * The MOTD editor: the `motd` override's value as §-coded text, with a two-line
 * preview drawn as the Minecraft server list draws it. The text box shows the
 * text without its codes, and the toolbar styles the selection, or the text
 * typed next when nothing is selected. Raw mode shows the codes, and the
 * toolbar then inserts a code at the cursor.
 */
export function MotdEditor({
  value,
  onChange,
  serverName,
  disabled = false,
}: {
  value: string;
  onChange: (value: string) => void;
  serverName: string;
  disabled?: boolean;
}) {
  const [raw, setRaw] = useState(false);
  // A style picked with nothing selected, for the text typed next at `at`.
  const [typed, setTyped] = useState<{ at: number; style: MotdStyle } | null>(
    null,
  );
  const [selection, setSelection] = useState({ start: 0, end: 0 });
  // While an input method composes, the box holds its text here and nothing
  // is written until the composition ends.
  const [draft, setDraft] = useState<string | null>(null);
  const composing = useRef(false);
  const textarea = useRef<HTMLTextAreaElement>(null);
  // The cursor to put back after a code is inserted in raw mode, after undo or
  // redo, or after the text box drops a § typed or pasted in it.
  const caret = useRef<number | null>(null);
  // Undo and redo in the text box. The box holds the text without its codes, so
  // the browser's own undo would bring text back in the style of the text
  // around it. The editor keeps the values it wrote over instead, and puts one
  // back whole.
  const history = useRef<{ undo: string[]; redo: string[] }>({
    undo: [],
    redo: [],
  });
  const hintId = useId();

  const chars = motdChars(value);
  const plain = chars.map((c) => c.ch).join("");

  useLayoutEffect(() => {
    if (caret.current !== null && textarea.current !== null) {
      textarea.current.setSelectionRange(caret.current, caret.current);
      caret.current = null;
    }
  });

  const readSelection = () => {
    const el = textarea.current;
    if (el === null) {
      return { start: 0, end: 0 };
    }
    return raw
      ? { start: el.selectionStart, end: el.selectionEnd }
      : {
          start: codePointIndex(el.value, el.selectionStart),
          end: codePointIndex(el.value, el.selectionEnd),
        };
  };

  const typedAt = (at: number): MotdStyle =>
    typed !== null && typed.at === at ? typed.style : typingStyle(chars, at);

  // Whether a format shows as on: every selected character has it, or, with
  // nothing selected, the text typed next will.
  const formatOn = (format: MotdFormat): boolean => {
    const { start, end } = selection;
    if (start === end) {
      return typedAt(start)[format] === true;
    }
    const selected = chars.slice(start, end).filter((c) => c.ch !== "\n");
    return (
      selected.length > 0 && selected.every((c) => c.style[format] === true)
    );
  };

  // Write `next`, keeping the value it replaces for undo.
  const commit = (next: string) => {
    if (next !== value) {
      history.current.undo.push(value);
      history.current.redo = [];
    }
    onChange(next);
  };

  // Put back the last value of `from`, keeping the current one in `to`.
  const step = (from: string[], to: string[]) => {
    const previous = from.pop();
    if (previous === undefined) {
      return;
    }
    to.push(value);
    caret.current = changeEnd(plain, motdPlainText(previous));
    setTyped(null);
    onChange(previous);
  };
  const undo = () => step(history.current.undo, history.current.redo);
  const redo = () => step(history.current.redo, history.current.undo);

  // With the text box focused, the editor takes the browser's undo or redo,
  // instead of the input event putting back its value after the browser's
  // own step, when that step would be wrong for it:
  // - the browser keeps one history for the whole page, so its step can be
  //   another field's, which would change that field and move the focus
  //   there;
  // - the editor's step can leave the text as it is, as a recolour does. The
  //   browser's step would then only move the selection, and the toolbar
  //   would no longer act on the text that was selected;
  // - the editor can have no step at all, when a later edit has cleared it.
  //   The browser's step is then stale, and the box is left as it is.
  useEffect(() => {
    if (raw) {
      return;
    }
    const onBeforeInput = (e: InputEvent) => {
      const box = textarea.current;
      if (box === null || document.activeElement !== box) {
        return;
      }
      let from: string[];
      if (e.inputType === "historyUndo") {
        from = history.current.undo;
      } else if (e.inputType === "historyRedo") {
        from = history.current.redo;
      } else {
        return;
      }
      const next = from.at(-1);
      if (
        e.target === box &&
        next !== undefined &&
        motdPlainText(next) !== plain
      ) {
        return;
      }
      e.preventDefault();
      if (e.inputType === "historyUndo") {
        undo();
      } else {
        redo();
      }
    };
    document.addEventListener("beforeinput", onBeforeInput, true);
    return () =>
      document.removeEventListener("beforeinput", onBeforeInput, true);
  });

  const restyle = (change: (style: MotdStyle) => MotdStyle) => {
    const { start, end } = readSelection();
    // Typing matches a picked style against the selection held here, so hold
    // the one just read even if no select event reported it.
    setSelection({ start, end });
    if (start === end) {
      setTyped({ at: start, style: change(typedAt(start)) });
    } else {
      commit(serializeMotd(restyleMotd(chars, start, end, change)));
    }
    textarea.current?.focus();
  };

  // Write the box's new text: as it is in raw mode, else as an edit of the
  // styled text that ends at the caret.
  const write = (text: string, caretAfter: number) => {
    const next = raw
      ? text
      : serializeMotd(editMotdText(chars, text, caretAfter, typed));
    if (!raw && text.includes("§")) {
      // The box drops each §, so React writes its text anew, which moves the
      // cursor to the end. Put the cursor back where the edit left it. Holding
      // that selection renders the editor to do so, also when the edit
      // changed nothing.
      const before = text.slice(0, caretAfter).replaceAll("§", "");
      caret.current = before.length;
      const at = Array.from(before).length;
      setSelection({ start: at, end: at });
    }
    setTyped(null);
    if (next !== value) {
      commit(next);
    }
  };

  const insertCode = (code: string) => {
    const el = textarea.current;
    if (el === null) {
      return;
    }
    const { selectionStart, selectionEnd } = el;
    caret.current = selectionStart + code.length + 1;
    onChange(
      `${value.slice(0, selectionStart)}§${code}${value.slice(selectionEnd)}`,
    );
    el.focus();
  };

  return (
    <div className="motd-editor">
      <fieldset className="motd-toolbar">
        <legend className="visually-hidden">{t("motd.toolbar")}</legend>
        <div className="motd-colors">
          {MOTD_COLORS.map((color) => (
            <button
              key={color.code}
              type="button"
              className="motd-swatch"
              style={{ background: color.hex }}
              aria-label={t(`motd.color.${color.name}`)}
              title={t(`motd.color.${color.name}`)}
              disabled={disabled}
              onClick={() =>
                raw
                  ? insertCode(color.code)
                  : restyle((style) => ({ ...style, color: color.name }))
              }
            />
          ))}
        </div>
        <div className="motd-formats">
          {MOTD_FORMATS.map((format) => (
            <button
              key={format.code}
              type="button"
              className={`btn sm motd-format motd-${format.name}`}
              aria-label={t(`motd.format.${format.name}`)}
              title={t(`motd.format.${format.name}`)}
              aria-pressed={raw ? undefined : formatOn(format.name)}
              disabled={disabled}
              onClick={() => {
                if (raw) {
                  insertCode(format.code);
                  return;
                }
                const on = !formatOn(format.name);
                restyle((style) => withFormat(style, format.name, on));
              }}
            >
              {FORMAT_GLYPH[format.name]}
            </button>
          ))}
          <button
            type="button"
            className="btn sm"
            disabled={disabled}
            onClick={() => (raw ? insertCode("r") : restyle(() => ({})))}
          >
            {t("motd.reset")}
          </button>
          <button
            type="button"
            className="btn sm motd-raw"
            aria-pressed={raw}
            disabled={disabled}
            onClick={() => {
              setRaw(!raw);
              setTyped(null);
              // Raw mode leaves undo to the browser, so the text box's
              // history starts again whenever the mode changes.
              history.current = { undo: [], redo: [] };
            }}
          >
            {t("motd.raw")}
          </button>
        </div>
      </fieldset>
      <textarea
        ref={textarea}
        className="motd-input"
        rows={2}
        aria-label={raw ? t("motd.rawLabel") : t("motd.label")}
        aria-describedby={hintId}
        value={draft ?? (raw ? value : plain)}
        disabled={disabled}
        onSelect={() => setSelection(readSelection())}
        onKeyDown={(e) => {
          // Ctrl+Z (Cmd+Z on a Mac) undoes, and with Shift, or as Ctrl+Y,
          // redoes. Cmd+Y stays the browser's: on a Mac it is History.
          if (raw || composing.current || !(e.ctrlKey || e.metaKey)) {
            return;
          }
          const key = e.key.toLowerCase();
          let command: "undo" | "redo" | null = null;
          if (key === "z") {
            command = e.shiftKey ? "redo" : "undo";
          } else if (key === "y" && e.ctrlKey) {
            command = "redo";
          }
          // When the browser has a step of its own, it undoes or redoes, and
          // the input event puts back the editor's value. Its menu Redo then
          // has the step to redo after a keyboard undo. It has none after a
          // recolour, so the editor acts here.
          if (command === null || document.queryCommandEnabled(command)) {
            return;
          }
          e.preventDefault();
          if (command === "undo") {
            undo();
          } else {
            redo();
          }
        }}
        onCompositionStart={(e) => {
          composing.current = true;
          setDraft(e.currentTarget.value);
        }}
        onCompositionEnd={(e) => {
          composing.current = false;
          setDraft(null);
          write(e.currentTarget.value, e.currentTarget.selectionEnd);
        }}
        onInput={(e) => {
          // The browser's own undo or redo, as its Edit menu makes it. Its
          // input event comes even when the browser's history is out of date
          // and changes nothing, so it is handled here and not on change.
          const { inputType } = e.nativeEvent as InputEvent;
          if (!raw && inputType === "historyUndo") {
            undo();
          } else if (!raw && inputType === "historyRedo") {
            redo();
          }
        }}
        onChange={(e) => {
          if (composing.current) {
            setDraft(e.target.value);
            return;
          }
          const { inputType } = e.nativeEvent as InputEvent;
          if (
            !raw &&
            (inputType === "historyUndo" || inputType === "historyRedo")
          ) {
            return;
          }
          write(e.target.value, e.target.selectionEnd);
        }}
      />
      {!raw && motdHasHiddenCodes(value) && (
        <span className="field-hint motd-warning">{t("motd.dropsCodes")}</span>
      )}
      <span className="field-hint" id={hintId}>
        {raw ? t("motd.rawHint") : t("motd.hint")}
      </span>
      <figure className="motd-preview" aria-label={t("motd.preview")}>
        <span className="motd-icon" aria-hidden="true" />
        <span className="motd-entry">
          <span className="motd-name">{serverName}</span>
          <MotdText text={value} />
        </span>
      </figure>
    </div>
  );
}
