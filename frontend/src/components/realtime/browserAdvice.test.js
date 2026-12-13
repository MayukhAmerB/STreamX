import { describe, expect, it } from "vitest";
import { isWeakVideoBrowser } from "./browserAdvice";

describe("weak video browsers", () => {
  it("flags OEM and in-app browsers", () => {
    expect(isWeakVideoBrowser("Mozilla/5.0 (Linux; Android 15; V2321) Chrome/123.0 Mobile Safari/537.36 VivoBrowser/15.1.0.3")).toBe(true);
    expect(isWeakVideoBrowser("Mozilla/5.0 (Linux; Android 13; wv) Chrome/120 Mobile Safari/537.36 [FB_IAB/FB4A]")).toBe(true);
    expect(isWeakVideoBrowser("Mozilla/5.0 (Linux; Android 13; K; wv) AppleWebKit/537.36 Version/4.0 Chrome/120 Mobile Safari/537.36")).toBe(true);
  });

  it("leaves Chrome, Safari, Edge and Samsung Internet alone", () => {
    expect(isWeakVideoBrowser("Mozilla/5.0 (Linux; Android 10; K) Chrome/158.0.0.0 Mobile Safari/537.36")).toBe(false);
    expect(isWeakVideoBrowser("Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) Version/27.2 Mobile/15E148 Safari/604.1")).toBe(false);
    expect(isWeakVideoBrowser("Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/159.0.0.0 Safari/537.36 Edg/159.0.0.0")).toBe(false);
    expect(isWeakVideoBrowser("Mozilla/5.0 (Linux; Android 14) SamsungBrowser/31.0 Chrome/148.0.0.0 Mobile Safari/537.36")).toBe(false);
  });
});
