import { expect, test } from "vitest";
import { subtract } from "../src/subtract.js";

test("subtracts two numbers", () => {
  expect(subtract(5, 3)).toBe(2);
});
