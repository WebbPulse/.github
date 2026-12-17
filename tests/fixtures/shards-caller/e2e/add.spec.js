import { expect, test } from "@playwright/test";
import { add } from "../src/add.js";

test("add runs in its own shard", () => {
  expect(typeof add).toBe("function");
});
