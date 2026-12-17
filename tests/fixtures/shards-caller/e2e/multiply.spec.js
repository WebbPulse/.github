import { expect, test } from "@playwright/test";
import { multiply } from "../src/multiply.js";

test("multiply runs in its own shard", () => {
  expect(typeof multiply).toBe("function");
});
