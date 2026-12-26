import { expect, it } from "vitest";
import type { AuditEntry } from "./api";
import { auditDescription } from "./audit-description";

const entry = (action: string): AuditEntry => ({
  id: "a1",
  created_at: 1800000000,
  actor_kind: "user",
  actor_label: "Sam",
  actor_id: "u1",
  action,
  target_kind: null,
  target_id: null,
  metadata: null,
});

it.each([
  ["app.self_rename", "Renamed an app"],
  ["credential.rename", "Renamed a key"],
  ["credential.self_rename", "Renamed a key"],
  ["app.update", "Updated an app"],
  ["operator.receipt_retention.update", "Changed how long request records are kept"],
  ["people.remove", "Removed a person"],
  ["credential.replace", "Replaced a key"],
  ["credential.management_key.expiry", "Changed when a management key expires"],
  ["account.session.reuse_detected", "Detected reuse of a sign-in session"],
  ["operator.service_registry.workflow_schema_2", "Updated workflow definitions"],
  ["setup.external_client_confirmed", "Confirmed an external app works"],
])("describes %s in plain words", (action, words) => {
  expect(auditDescription(entry(action))).toBe(words);
});

it("falls back to a plain verb and thing, or says only that something changed", () => {
  expect(auditDescription(entry("app.rename"))).toBe("Renamed an app");
  expect(auditDescription(entry("unknown.thing"))).toBe("Recorded a change");
});
