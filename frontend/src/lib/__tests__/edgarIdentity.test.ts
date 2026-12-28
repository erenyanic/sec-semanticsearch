import * as api from "../api";

const NAME = "Jane Q. Analyst";
const EMAIL = "jane.analyst@example.com";

interface Sent {
  url: string;
  text: string;
}

/** Answer every request with the stored identity and keep what was sent. */
function record(): Sent[] {
  const sent: Sent[] = [];
  const prototype = XMLHttpRequest.prototype;
  vi.spyOn(prototype, "open").mockImplementation((_method: string, url: string | URL) => {
    sent.push({ url: String(url), text: "" });
  });
  vi.spyOn(prototype, "setRequestHeader").mockImplementation((name, value) => {
    sent.at(-1)!.text += `${name}: ${value}\n`;
  });
  vi.spyOn(prototype, "send").mockImplementation(function (this: XMLHttpRequest, body) {
    sent.at(-1)!.text += String(body ?? "");
    const answer = JSON.stringify({ name: NAME, email: EMAIL, results: [] });
    for (const [key, value] of Object.entries({ status: 200, readyState: 4, responseText: answer })) {
      Object.defineProperty(this, key, { value, configurable: true });
    }
    this.dispatchEvent(new Event("loadend"));
  });
  return sent;
}

describe("the EDGAR identity in the browser", () => {
  afterEach(() => vi.restoreAllMocks());

  it("[D68][security] is sent only to the profile and never kept in browser storage", async () => {
    const stored = vi.spyOn(Storage.prototype, "setItem");
    const sent = record();
    await api.setEdgarIdentity({ name: NAME, email: EMAIL });
    expect(await api.getEdgarIdentity()).toMatchObject({ name: NAME, email: EMAIL });
    await api.search({ query: "supply chain risk", top_k: 5, min_similarity: 0 });
    await api.ingestAdd({ tickers: ["AAPL"], form_types: ["10-K"], count_mode: "latest" });
    await api.getStatus();

    expect(sent).toHaveLength(5);
    const holding = sent.filter(({ text }) => text.includes(NAME) || text.includes(EMAIL));
    expect(holding.map(({ url }) => url)).toEqual(["/api/profile/edgar-identity"]);
    expect(sent.map(({ text }) => text).join()).not.toMatch(/edgar/i);
    expect(stored).not.toHaveBeenCalled();
    expect(document.cookie).toBe("");
  });
});
