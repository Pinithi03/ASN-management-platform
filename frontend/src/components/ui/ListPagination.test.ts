import { describe, expect, it } from "vitest";
import { clampPage } from "./ListPagination";

describe("clampPage", () => {
  it("keeps an existing page", () => expect(clampPage(2, 80)).toBe(2));
  it("falls back to the last page when rows were removed", () => expect(clampPage(3, 100)).toBe(2));
  it("is page 1 for an empty list", () => expect(clampPage(4, 0)).toBe(1));
});
