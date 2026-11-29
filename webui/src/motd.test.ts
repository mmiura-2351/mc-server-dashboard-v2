// @vitest-environment node
// DOM-free logic test; runs under Node to skip per-file jsdom setup (issue #1734).
import { describe, expect, it } from "vitest";
import {
  editMotdText,
  type MotdRun,
  motdChars,
  parseMotd,
  restyleMotd,
  serializeMotd,
  withFormat,
} from "./motd.ts";

// The relay's case table (RELAY.md Section 7). A glob rather than an import, so
// that typechecking does not need the file: the SPA image builds from webui/
// alone. A glob that matched nothing would test nothing, hence the count check.
const tables = Object.values(
  import.meta.glob("../../relay/internal/mc/testdata/legacy_text_cases.json", {
    eager: true,
    import: "default",
  }),
) as { name: string; input: string; extra: MotdRun[] }[][];
const cases = tables[0] ?? [];

describe("parseMotd reads the relay's case table alike", () => {
  it("finds the table", () => {
    expect(tables).toHaveLength(1);
    expect(cases.length).toBeGreaterThanOrEqual(25);
  });

  it.each(cases)("$name", ({ input, extra }) => {
    expect(parseMotd(input)).toEqual(extra);
  });
});

describe("serializeMotd", () => {
  it.each(cases)("writes back what it reads: $name", ({ input }) => {
    const written = serializeMotd(motdChars(input));
    // A line break's own style does not show, so compare the drawn text.
    const drawn = (text: string) =>
      motdChars(text).filter((c) => c.ch !== "\n");
    expect(drawn(written)).toEqual(drawn(input));
  });

  it("starts every line unstyled, so §r resets to no style", () => {
    const chars = [
      ...motdChars("§cA\n"),
      { ch: "B", style: {} },
      { ch: "C", style: { color: "red" as const } },
    ];
    const written = serializeMotd(chars);
    expect(written).toBe("§cA§r\nB§cC");
    expect(parseMotd(written)).toEqual([
      { text: "A", color: "red" },
      { text: "\nB" },
      { text: "C", color: "red" },
    ]);
  });
});

describe("editing the shown text", () => {
  it("keeps each kept character's style and gives typed text its neighbour's", () => {
    const chars = motdChars("§aHello §lworld");
    expect(
      serializeMotd(editMotdText(chars, "Hello, big world", 10, null)),
    ).toBe("§aHello, big §lworld");
  });

  it("gives typed text the style picked for it, and drops a typed §", () => {
    const chars = motdChars("§aAB");
    expect(
      serializeMotd(
        editMotdText(chars, "A§xB", 3, {
          at: 1,
          style: { color: "gold", bold: true },
        }),
      ),
    ).toBe("§aA§6§lx§aB");
  });

  it("restyles a range and toggles a format off again", () => {
    const chars = motdChars("Sakura SMP");
    const gold = restyleMotd(chars, 0, 6, (s) => ({ ...s, color: "gold" }));
    const bold = restyleMotd(gold, 0, 10, (s) => withFormat(s, "bold", true));
    expect(serializeMotd(bold)).toBe("§6§lSakura§r§l SMP");
    const plain = restyleMotd(bold, 0, 10, (s) => withFormat(s, "bold", false));
    expect(serializeMotd(plain)).toBe("§6Sakura§r SMP");
  });
});
