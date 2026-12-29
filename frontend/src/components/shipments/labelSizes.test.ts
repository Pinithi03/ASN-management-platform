import { describe, expect, it } from "vitest";
import { barcodeMayBeTooSmall, isValidCustomSize, labelSizeKey, labelSizeText, otherUnitText } from "./labelSizes";

describe("custom label sizes", () => {
  it("accepts common sizes in every unit", () => {
    expect(isValidCustomSize({ width: 2, height: 3, unit: "in" })).toBe(true);
    expect(isValidCustomSize({ width: 100, height: 50, unit: "mm" })).toBe(true);
    expect(isValidCustomSize({ width: 25.4, height: 50.8, unit: "mm" })).toBe(true);
    expect(isValidCustomSize({ width: 10, height: 15, unit: "cm" })).toBe(true);
  });
  it("rejects sizes that are too small, too big or not numbers", () => {
    expect(isValidCustomSize({ width: 0.5, height: 3, unit: "in" })).toBe(false);
    expect(isValidCustomSize({ width: 1.5, height: 1.5, unit: "in" })).toBe(false);
    expect(isValidCustomSize({ width: 13, height: 4, unit: "in" })).toBe(false);
    expect(isValidCustomSize({ width: NaN, height: 4, unit: "in" })).toBe(false);
  });
  it("shows and names sizes", () => {
    expect(labelSizeText({ width: 2, height: 3, unit: "in" })).toBe('2" × 3"');
    expect(otherUnitText({ width: 6, height: 4, unit: "in" })).toBe("152 × 102 mm");
    expect(labelSizeKey({ width: 100, height: 50, unit: "mm" })).toBe("100x50mm");
    expect(barcodeMayBeTooSmall({ width: 2, height: 2, unit: "in" })).toBe(true);
    expect(barcodeMayBeTooSmall({ width: 2, height: 3, unit: "in" })).toBe(false);
  });
});
