import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { MotdText } from "./MotdText.tsx";

describe("MotdText", () => {
  it("draws §-coded text as styled spans, one per line, two lines at most", () => {
    const { container } = render(
      <MotdText text={"§6§lSakura §nSMP\n§rsurvival §7- §mPvP\nnot shown"} />,
    );
    const lines = container.querySelectorAll(".motd-line");
    expect(Array.from(lines, (l) => l.textContent)).toEqual([
      "Sakura SMP",
      "survival - PvP",
    ]);
    const [sakura, smp] = Array.from(lines[0].children) as HTMLElement[];
    expect(sakura.textContent).toBe("Sakura ");
    expect(sakura.style.color).toBe("#FFAA00");
    expect(sakura.style.fontWeight).toBe("700");
    expect(smp.style.textDecoration).toBe("underline");
    // §r on line 2 resets to the style line 2 began with (RELAY.md Section 7).
    const [survival, dash, pvp] = Array.from(
      lines[1].children,
    ) as HTMLElement[];
    expect(survival.textContent).toBe("survival ");
    expect(survival.style.color).toBe("#FFAA00");
    expect(survival.style.textDecoration).toBe("underline");
    expect(dash.style.color).toBe("#AAAAAA");
    expect(dash.style.fontWeight).toBe("");
    expect(pvp.style.textDecoration).toBe("line-through");
  });

  it("never renders the text as markup", () => {
    const { container } = render(
      <MotdText text={'§a<b onclick="x()">bold</b> &amp; <img src=x>'} />,
    );
    expect(container.querySelector("b, img")).toBeNull();
    expect(container.textContent).toBe(
      '<b onclick="x()">bold</b> &amp; <img src=x>',
    );
  });

  it("keeps obfuscated text readable to a screen reader only", () => {
    const { container } = render(<MotdText text="§kSecret" />);
    const hidden = container.querySelector('[aria-hidden="true"]');
    expect(hidden?.textContent).toHaveLength(6);
    expect(container.querySelector(".visually-hidden")?.textContent).toBe(
      "Secret",
    );
  });
});
