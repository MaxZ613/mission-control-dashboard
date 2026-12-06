import { describe, expect, it } from "vitest";
import { addDefaults, fieldsOf, parseLocalInput, sameFields, toLocalInput, validate } from "./form";

const NOW = new Date(2026, 10, 14, 12, 0, 30).getTime(); // local time, 30 s past the minute
const OK = { name: "Report", alias: "R", start: "2026-11-20T09:00", deadline: "2026-11-21T09:00" };
const char = (code: number): string => String.fromCharCode(code);

describe("deadline form: the backend's rules, mirrored", () => {
  it("accepts a good draft, an empty short name, the limits and a space instead of the T", () => {
    expect(validate(OK, NOW)).toEqual({});
    expect(validate({ ...OK, alias: "" }, NOW)).toEqual({});
    expect(validate({ ...OK, name: "x".repeat(200), alias: "y".repeat(60) }, NOW)).toEqual({});
    expect(validate({ ...OK, name: "  padded  ", start: "2026-11-20 09:00" }, NOW)).toEqual({});
    expect(validate({ ...OK, name: "has # inside" }, NOW)).toEqual({});
  });

  it.each([
    ["name", { name: "" }, "Enter a name."],
    ["name", { name: "   " }, "Enter a name."],
    ["name", { name: "x".repeat(201) }, "Name can be at most 200 characters."],
    ["name", { name: "a|b" }, 'Name can\'t contain "|".'],
    ["name", { name: " #hash" }, 'Name can\'t start with "#".'],
    ["name", { name: `a${char(10)}b` }, "Name can't contain line breaks or control characters."],
    ["name", { name: `a${char(0x7f)}b` }, "Name can't contain line breaks or control characters."],
    ["name", { name: `a${char(0x2028)}b` }, "Name can't contain line breaks or control characters."],
    ["name", { name: `a${char(0xfeff)}b` }, "Name can't contain line breaks or control characters."],
    ["name", { name: `a${char(0xd800)}b` }, "Name can't contain line breaks or control characters."],
    ["alias", { alias: "y".repeat(61) }, "Short name can be at most 60 characters."],
    ["alias", { alias: "#x" }, 'Short name can\'t start with "#".'],
    ["alias", { alias: "a|b" }, 'Short name can\'t contain "|".'],
    ["start", { start: "" }, "Enter a start date and time."],
    ["start", { start: "2026-11-20" }, "Enter a start date and time."],
    ["start", { start: "2026-02-30T09:00" }, "Enter a start date and time."],
    ["start", { start: "1899-12-31T23:59" }, "Enter a start date and time."],
    ["start", { start: "2026-11-20T09:00:00" }, "Enter a start date and time."],
    ["deadline", { deadline: "" }, "Enter a deadline date and time."],
    ["deadline", { deadline: "10000-01-01T00:00" }, "Enter a deadline date and time."],
    ["deadline", { deadline: "2026-11-20T09:00" }, "The deadline must be after the start."],
    ["deadline", { deadline: "2026-11-19T09:00" }, "The deadline must be after the start."],
    [
      "deadline",
      { start: "2026-11-14T08:00", deadline: "2026-11-14T10:59" },
      "That deadline passed more than an hour ago.",
    ],
  ] as const)("refuses a bad %s: %j", (field, change, message) => {
    expect(validate({ ...OK, ...change }, NOW)).toEqual({ [field]: message });
  });

  it("counts length in characters (code points), as the backend does: an emoji counts once", () => {
    const emoji = String.fromCodePoint(0x1f600); // two UTF-16 units
    expect(validate({ ...OK, name: emoji.repeat(200), alias: emoji.repeat(60) }, NOW)).toEqual({});
    expect(validate({ ...OK, name: emoji.repeat(201) }, NOW)).toEqual({
      name: "Name can be at most 200 characters.",
    });
  });

  it("allows a deadline inside its grace hour (as the backend lists it)", () => {
    expect(validate({ ...OK, start: "2026-11-14T08:00", deadline: "2026-11-14T11:01" }, NOW)).toEqual({});
  });
});

describe("deadline form: times in local time", () => {
  it("writes and reads datetime-local values, dropping seconds, and refuses impossible ones", () => {
    expect(toLocalInput(NOW)).toBe("2026-11-14T12:00");
    expect(parseLocalInput("2026-11-14T12:00")).toBe(Date.UTC(2026, 10, 14, 12, 0));
    expect(parseLocalInput("2026-11-14 12:00")).toBe(Date.UTC(2026, 10, 14, 12, 0));
    expect(parseLocalInput("1900-01-01T00:00")).toBe(Date.UTC(1900, 0, 1, 0, 0));
    for (const bad of ["2026-13-01T00:00", "2026-11-14T25:00", "2026-11-14T12:60", "x", "2026-11-14"])
      expect(parseLocalInput(bad)).toBeNaN();
  });

  it("reads a time in a spring-forward gap as the wall-clock time it names, in every time zone (as the backend does)", () => {
    // 02:30 on these days does not exist in US / EU local time; the backend stores and compares it as written.
    expect(parseLocalInput("2026-03-08T02:30")).toBe(Date.UTC(2026, 2, 8, 2, 30));
    expect(parseLocalInput("2026-03-29T02:30")).toBe(Date.UTC(2026, 2, 29, 2, 30));
    const gap = { ...OK, start: "2026-03-08T02:00", deadline: "2026-03-08T02:30" };
    expect(validate(gap, new Date(2026, 2, 1, 12, 0).getTime())).toEqual({});
  });

  it("starts an add at now (the minute) with the deadline a day later, and an edit from the task's ISO times", () => {
    expect(addDefaults(NOW)).toEqual({
      name: "",
      alias: "",
      start: "2026-11-14T12:00",
      deadline: "2026-11-15T12:00",
    });
    const start = new Date(2026, 10, 20, 9, 5);
    const deadline = new Date(2026, 10, 21, 18, 30);
    expect(
      fieldsOf({ name: "N", alias: "A", start: start.toISOString(), deadline: deadline.toISOString() }),
    ).toEqual({ name: "N", alias: "A", start: "2026-11-20T09:05", deadline: "2026-11-21T18:30" });
  });

  it("compares drafts as the backend stores them (names stripped)", () => {
    expect(sameFields(OK, { ...OK, name: " Report " })).toBe(true);
    expect(sameFields(OK, { ...OK, alias: "S" })).toBe(false);
    expect(sameFields(OK, { ...OK, deadline: "2026-11-21T09:01" })).toBe(false);
  });
});
