import { describe, expect, it } from "vitest";
import { makeDraftSlots, recommendationIds, updateDraft } from "./draft";
import type { DraftPlayer, DraftTeam } from "./types";

const player = (
  cellId: number,
  championId: number | null,
  status: DraftPlayer["status"],
  isLocalPlayer = false,
): DraftPlayer => ({ cellId, championId, status, isLocalPlayer });

describe("draft slots", () => {
  it("preserves live player cells and fills only empty slots with manual picks", () => {
    const slots = makeDraftSlots(
      [player(0, null, "empty", true), player(1, 12, "hover"), player(2, 34, "locked")],
      [12, 56, 78, 90, 91],
    );
    expect(slots.map((slot) => slot.championId)).toEqual([56, 12, 34, 78, 90]);
    expect(slots.map((slot) => slot.status)).toEqual(["manual", "hover", "locked", "manual", "manual"]);
    expect(slots[1].key).toBe("cell-1");
  });

  describe("draft lifecycle", () => {
    const draft: DraftTeam = {
      myTeam: [player(0, 11, "locked", true), player(1, 22, "locked")],
      theirTeam: [player(5, 33, "locked")],
      bans: [44],
      phase: "FINALIZATION",
      assignedRole: "MIDDLE",
    };
    const snapshot = (gameflowPhase: string, value: DraftTeam | null = null) =>
      ({ gameflowPhase, draft: value });

    it("keeps the final draft through missing session, launch, play, and postgame transition", () => {
      let current: DraftTeam | null = updateDraft(null, snapshot("ChampSelect", draft));
      for (const phase of ["ChampSelect", "GameStart", "InProgress", "Reconnect", "WaitingForStats", "PreEndOfGame"]) {
        current = updateDraft(current, snapshot(phase));
        expect(current).toEqual(draft);
      }
      expect(updateDraft(current, snapshot("EndOfGame"))).toBeNull();
    });

    it("preserves picks during a partial launch snapshot while accepting later swaps", () => {
      const launching = {
        ...draft,
        myTeam: [player(0, null, "empty", true), player(1, 55, "locked")],
        theirTeam: [],
        bans: [],
        assignedRole: null,
      };
      const result = updateDraft(draft, snapshot("GameStart", launching));
      expect(result?.myTeam.map((entry) => entry.championId)).toEqual([11, 55]);
      expect(result?.theirTeam[0].championId).toBe(33);
      expect(result?.bans).toEqual([44]);
      expect(result?.assignedRole).toBe("MIDDLE");
    });

    it("replaces hovers in a live draft and clears canceled or completed sessions", () => {
      const changed = { ...draft, myTeam: [player(0, null, "empty", true)] };
      expect(updateDraft(draft, snapshot("ChampSelect", changed))).toEqual(changed);
      for (const phase of ["Lobby", "None", "Matchmaking", "ReadyCheck", "FailedToLaunch", "TerminatedInError"]) {
        expect(updateDraft(draft, snapshot(phase))).toBeNull();
      }
      expect(updateDraft(draft, snapshot("UnknownPhase"))).toEqual(draft);
      expect(updateDraft(draft, snapshot("ChampSelect", { ...draft, bans: [77] }))?.bans).toEqual([77]);
    });
  });

  it("allows a local hover to be recommended without ignoring locked picks", () => {
    const slots = makeDraftSlots(
      [player(0, 1, "hover", true), player(1, 2, "hover"), player(2, 3, "locked")],
      [],
    );
    expect(recommendationIds(slots, true)).toEqual([2, 3]);
    expect(recommendationIds(slots, false)).toEqual([1, 2, 3]);
    slots[0].status = "locked";
    expect(recommendationIds(slots, true)).toEqual([1, 2, 3]);
  });

  it("preserves a full live team even if manual picks were added earlier", () => {
    const slots = makeDraftSlots(
      [1, 2, 3, 4, 5].map((id) => player(id, id, "locked")),
      [6, 7],
    );
    expect(slots.map((slot) => slot.championId)).toEqual([1, 2, 3, 4, 5]);
  });
});
