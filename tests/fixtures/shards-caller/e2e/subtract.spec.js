import { expect, test } from "@playwright/test";
import { subtract } from "../src/subtract.js";

test("subtract runs in its own shard", () => {
  expect(typeof subtract).toBe("function");
});
