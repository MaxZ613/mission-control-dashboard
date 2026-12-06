/**
 * The key of a place: its coordinates in hundredths of a degree, "<lat>_<lon>" ("4237_-7111" for Boston). The backend
 * computes the same expression (`core/union.py` `location_key`: floor(x * 100 + 0.5) on each coordinate), so the weather
 * payload's per-place map is keyed the way a card looks its place up. `LOCATION_KEY_VECTORS` is shared with the backend's
 * test (same inputs, same keys), ties included.
 */
export function locationKey(latitude: number, longitude: number): string {
  return `${String(Math.floor(latitude * 100 + 0.5))}_${String(Math.floor(longitude * 100 + 0.5))}`;
}

export const LOCATION_KEY_VECTORS: readonly (readonly [number, number, string])[] = [
  [42.37, -71.11, "4237_-7111"],
  [48.8534, 2.3488, "4885_235"],
  [0, 0, "0_0"],
  [-0.004, 0.004, "0_0"],
  [-0.006, 0.006, "-1_1"],
  [42.375, -71.115, "4238_-7111"],
  [-33.8688, 151.2093, "-3387_15121"],
  [90, 180, "9000_18000"],
  [-90, -180, "-9000_-18000"],
];
