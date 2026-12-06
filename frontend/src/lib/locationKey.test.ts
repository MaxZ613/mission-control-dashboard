import { describe, expect, it } from "vitest";
import { LOCATION_KEY_VECTORS, locationKey } from "./locationKey";

describe("locationKey", () => {
  it.each(LOCATION_KEY_VECTORS)(
    "%s, %s is %s (the same vectors the backend's test uses)",
    (latitude, longitude, key) => {
      expect(locationKey(latitude, longitude)).toBe(key);
    },
  );

  it("never prints a negative zero", () => {
    expect(locationKey(-0.001, -0.001)).toBe("0_0");
    expect(locationKey(-0, -0)).toBe("0_0");
  });

  it("puts places a few metres apart under one key and far ones under two", () => {
    expect(locationKey(42.3701, -71.1101)).toBe(locationKey(42.3699, -71.1099));
    expect(locationKey(42.37, -71.11)).not.toBe(locationKey(42.39, -71.11));
  });
});
