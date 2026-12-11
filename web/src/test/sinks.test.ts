// Document text reaches the page only as text nodes (ADR 0026). Trusted Types guards the script sinks the browser
// designates; this scan keeps the HTML-parsing sinks out of the source entirely.
import { describe, expect, it } from "vitest";

const files = import.meta.glob(["../**/*.{ts,tsx}", "!../**/*.test.{ts,tsx}"],
                               { query: "?raw", import: "default", eager: true }) as Record<string, string>;
const SINKS = [/dangerouslySetInnerHTML/, /\.innerHTML\b/, /\.outerHTML\b/, /insertAdjacentHTML/, /document\.write/,
               /\bsrcdoc\b/, /DOMParser/, /createContextualFragment/, /\beval\(/, /new Function\(/];

describe("HTML sinks", () => {
  it("scans the application source", () => {
    expect(Object.keys(files).length).toBeGreaterThan(10);
  });

  it("are absent from the application source", () => {
    const hits = Object.entries(files).flatMap(([path, text]) =>
      SINKS.filter((re) => re.test(text)).map((re) => `${path}: ${re.source}`));
    expect(hits).toEqual([]);
  });
});
