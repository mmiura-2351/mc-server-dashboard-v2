import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { t } from "../i18n/index.ts";
import { MotdEditor } from "./MotdEditor.tsx";

// A controlled editor whose every written value is recorded.
function Harness({
  initial,
  onWrite,
}: {
  initial: string;
  onWrite: (value: string) => void;
}) {
  const [value, setValue] = useState(initial);
  return (
    <MotdEditor
      value={value}
      serverName="Sakura"
      onChange={(next) => {
        onWrite(next);
        setValue(next);
      }}
    />
  );
}

function select(box: HTMLTextAreaElement, start: number, end: number) {
  box.setSelectionRange(start, end);
  fireEvent.select(box);
}

// An edit as the browser makes it: the box's new text, the caret where the
// edit leaves it, then the input event. The native setter keeps React's value
// tracker from swallowing the change.
function edit(box: HTMLTextAreaElement, value: string, caret: number) {
  Object.getOwnPropertyDescriptor(
    HTMLTextAreaElement.prototype,
    "value",
  )?.set?.call(box, value);
  box.setSelectionRange(caret, caret);
  fireEvent.input(box);
}

function textBox(): HTMLTextAreaElement {
  return screen.getByRole("textbox", {
    name: t("motd.label"),
  }) as HTMLTextAreaElement;
}

describe("MotdEditor", () => {
  it("deletes the character at the caret where equal glyphs differ in style", () => {
    const onWrite = vi.fn();
    render(<Harness initial="§c❤§4❤§c❤" onWrite={onWrite} />);
    // Delete the middle, dark red heart: the caret ends after the first one.
    edit(textBox(), "❤❤", 1);
    expect(onWrite).toHaveBeenLastCalledWith("§c❤❤");
  });

  it("types at the caret where equal glyphs differ in style", () => {
    const onWrite = vi.fn();
    render(<Harness initial="§a=§c=" onWrite={onWrite} />);
    // Type = after the green =: it is green too.
    edit(textBox(), "===", 2);
    expect(onWrite).toHaveBeenLastCalledWith("§a==§c=");
  });

  it("applies an input method's composition when it ends, not its partial text", () => {
    const onWrite = vi.fn();
    render(<Harness initial="§aSakura" onWrite={onWrite} />);
    const box = textBox();
    fireEvent.compositionStart(box);
    edit(box, "Sakuraか", 7);
    edit(box, "Sakura漢", 7);
    expect(onWrite).not.toHaveBeenCalled();
    expect(box.value).toBe("Sakura漢");
    fireEvent.compositionEnd(box);
    expect(onWrite).toHaveBeenLastCalledWith("§aSakura漢");
  });

  it("warns that the text box drops codes it cannot show, until raw mode", () => {
    const { rerender } = render(
      <MotdEditor
        value="§x§f§f§0§0§0§0Hex"
        serverName=""
        onChange={() => {}}
      />,
    );
    expect(screen.getByText(t("motd.dropsCodes"))).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: t("motd.raw") }));
    expect(screen.queryByText(t("motd.dropsCodes"))).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: t("motd.raw") }));
    rerender(
      <MotdEditor value="§a§lHex§r" serverName="" onChange={() => {}} />,
    );
    expect(screen.queryByText(t("motd.dropsCodes"))).toBeNull();
  });

  it("styles the selected text with the toolbar and writes § codes", () => {
    const onWrite = vi.fn();
    render(<Harness initial="Sakura SMP" onWrite={onWrite} />);
    const box = screen.getByRole("textbox", {
      name: t("motd.label"),
    }) as HTMLTextAreaElement;

    select(box, 0, 6);
    fireEvent.click(screen.getByRole("button", { name: t("motd.color.gold") }));
    expect(onWrite).toHaveBeenLastCalledWith("§6Sakura§r SMP");

    select(box, 0, 10);
    const bold = screen.getByRole("button", { name: t("motd.format.bold") });
    expect(bold).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(bold);
    expect(onWrite).toHaveBeenLastCalledWith("§6§lSakura§r§l SMP");
    expect(bold).toHaveAttribute("aria-pressed", "true");
    // The text box shows the text, not its codes.
    expect(box.value).toBe("Sakura SMP");
  });

  it("gives text typed after a pick with nothing selected the picked style", () => {
    const onWrite = vi.fn();
    render(<Harness initial="§aSakura" onWrite={onWrite} />);
    const box = screen.getByRole("textbox", {
      name: t("motd.label"),
    }) as HTMLTextAreaElement;

    select(box, 6, 6);
    fireEvent.click(
      screen.getByRole("button", { name: t("motd.format.italic") }),
    );
    fireEvent.change(box, { target: { value: "Sakura\nSMP" } });
    expect(onWrite).toHaveBeenLastCalledWith("§aSakura§r\n§a§oSMP");
  });

  it("shows and edits the raw codes, its buttons inserting at the cursor", () => {
    const onWrite = vi.fn();
    render(<Harness initial="§aSakura SMP" onWrite={onWrite} />);
    const raw = screen.getByRole("button", { name: t("motd.raw") });
    expect(raw).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(raw);
    expect(raw).toHaveAttribute("aria-pressed", "true");

    const box = screen.getByRole("textbox", {
      name: t("motd.rawLabel"),
    }) as HTMLTextAreaElement;
    expect(box.value).toBe("§aSakura SMP");
    box.setSelectionRange(9, 9);
    fireEvent.click(screen.getByRole("button", { name: t("motd.color.gray") }));
    expect(onWrite).toHaveBeenLastCalledWith("§aSakura §7SMP");
    fireEvent.change(box, { target: { value: "§aSakura §7SMP\n§kx" } });
    expect(onWrite).toHaveBeenLastCalledWith("§aSakura §7SMP\n§kx");
  });

  it("previews the two lines under the server name as the server list shows them", () => {
    render(
      <MotdEditor
        value={"§6Sakura SMP\n§7survival\nthird"}
        serverName="Sakura"
        onChange={() => {}}
      />,
    );
    const preview = screen.getByRole("figure", { name: t("motd.preview") });
    expect(preview.querySelector(".motd-name")?.textContent).toBe("Sakura");
    expect(
      Array.from(preview.querySelectorAll(".motd-line"), (l) => l.textContent),
    ).toEqual(["Sakura SMP", "survival"]);
  });

  it("labels each of the 16 colours and 5 formats", () => {
    render(<MotdEditor value="" serverName="" onChange={() => {}} />);
    for (const name of [
      "black",
      "dark_blue",
      "dark_green",
      "dark_aqua",
      "dark_red",
      "dark_purple",
      "gold",
      "gray",
      "dark_gray",
      "blue",
      "green",
      "aqua",
      "red",
      "light_purple",
      "yellow",
      "white",
    ] as const) {
      expect(
        screen.getByRole("button", { name: t(`motd.color.${name}`) }),
      ).toBeInTheDocument();
    }
    for (const name of [
      "bold",
      "italic",
      "underlined",
      "strikethrough",
      "obfuscated",
    ] as const) {
      expect(
        screen.getByRole("button", { name: t(`motd.format.${name}`) }),
      ).toHaveAttribute("aria-pressed", "false");
    }
  });
});
