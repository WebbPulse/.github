import { expect, test } from "vitest";
import { multiply } from "../src/multiply.js";

test("multiplies two numbers", () => {
  expect(multiply(4, 3)).toBe(12);
});
