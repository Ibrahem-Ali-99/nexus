import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Funnel } from "@/components/funnel";
import { count, exclusionLabel, MISSING, percent, usd } from "@/lib/format";

describe("formatting never invents values", () => {
  it("renders missing as a dash, not zero", () => {
    expect(usd(null)).toBe(MISSING);
    expect(usd("abc")).toBe(MISSING);
    expect(count(undefined)).toBe(MISSING);
    expect(percent(1, 0)).toBe(MISSING);
    expect(usd("0.000123")).toBe("$0.0001");
    expect(usd(1234.5)).toBe("$1234.50");
    expect(exclusionLabel("privacy_tier")).toBe("Privacy tier");
  });
});

describe("constraint funnel", () => {
  it("labels where each candidate stopped, without relying on colour", () => {
    render(
      <Funnel
        chosen="b"
        attempts={[{ model: "b", outcome: "ok" }]}
        candidates={[
          { model: "a", status: "region" },
          { model: "b", status: "eligible", rank: 1 },
        ]}
      />,
    );
    expect(screen.getByLabelText("excluded by Tenant region")).toBeInTheDocument();
    expect(screen.getByText(/Chosen/)).toBeInTheDocument();
    expect(screen.getAllByText(/Tenant region/).length).toBeGreaterThan(1);
  });
});
