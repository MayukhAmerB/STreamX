import { describe, expect, it } from "vitest";
import { canRestoreBroadcast } from "./JoinLivePage";

describe("remembered live class", () => {
  const restored = { mode: "broadcast", session: { id: 275 } };

  it("is restored only while that class is live and visible", () => {
    expect(canRestoreBroadcast(restored, [{ id: 275, status: "live" }])).toBe(true);
  });

  it("is dropped once the class ended or belongs to another batch", () => {
    expect(canRestoreBroadcast(restored, [{ id: 286, status: "live" }])).toBe(false); // ended, not listed
    expect(canRestoreBroadcast(restored, [{ id: 275, status: "scheduled" }])).toBe(false);
    expect(canRestoreBroadcast(restored, [])).toBe(false);
    expect(canRestoreBroadcast(null, [{ id: 275, status: "live" }])).toBe(false);
  });
});
