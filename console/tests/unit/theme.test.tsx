import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { applyTheme, ThemeSwitch } from "@/components/theme-switch";

afterEach(() => {
  delete document.documentElement.dataset.theme;
  document.cookie = "nx_theme=; path=/; max-age=0";
});

describe("theme", () => {
  it("applies a chosen theme at once and persists it for the server", () => {
    applyTheme("dark");
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(document.cookie).toContain("nx_theme=dark");
  });

  it("system mode removes the stamp so the OS preference applies", () => {
    applyTheme("light");
    applyTheme("system");
    expect(document.documentElement.dataset.theme).toBeUndefined();
    expect(document.cookie).not.toContain("nx_theme=light");
  });

  it("is a radio group whose selection follows clicks and arrow keys", () => {
    render(<ThemeSwitch initial="system" />);
    const dark = screen.getByRole("radio", { name: "Dark theme" });
    fireEvent.click(dark);
    expect(dark).toHaveAttribute("aria-checked", "true");
    expect(document.documentElement.dataset.theme).toBe("dark");
    fireEvent.keyDown(dark, { key: "ArrowRight" });
    expect(screen.getByRole("radio", { name: "System theme" })).toHaveAttribute("aria-checked", "true");
    expect(document.documentElement.dataset.theme).toBeUndefined();
  });
});
