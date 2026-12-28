import { AxiosError, type AxiosResponse } from "axios";
import { renderWithProviders, screen, userEvent, waitFor } from "@/test/utils";
import type { UseIngestReturn } from "@/hooks/useIngest";
import IngestPage from "../ingest/page";

vi.mock("@/hooks/useIngest", () => ({ useIngest: vi.fn() }));
vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  getEdgarIdentity: vi.fn(),
}));
import { useIngest } from "@/hooks/useIngest";
import { getEdgarIdentity } from "@/lib/api";
const mockGet = vi.mocked(getEdgarIdentity);

const JOHN = { name: "John Doe", email: "john@example.com" };
const NONE = { name: null, email: null };

const startIngest = vi.fn();

function ingestIs(status: UseIngestReturn["status"]) {
  vi.mocked(useIngest).mockReturnValue({
    status,
    filingEvents: [],
    startIngest,
  } as unknown as UseIngestReturn);
}

const notice = () => screen.queryByRole("link", { name: "Set your EDGAR identity" });
const form = () => screen.queryByRole("button", { name: /start ingest/i });

describe("[D68] IngestPage", () => {
  beforeEach(() => ingestIs("idle"));
  afterEach(() => vi.resetAllMocks());

  it("links to the profile form while no identity is set", async () => {
    mockGet.mockResolvedValue(NONE);
    renderWithProviders(<IngestPage />);
    await waitFor(() => expect(notice()).toHaveAttribute("href", "/account#edgar-identity"));
    expect(form()).not.toBeInTheDocument();
  });

  it("shows the form with one, while it loads, and when it cannot be read", async () => {
    for (const answer of [
      () => Promise.resolve(JOHN),
      () => new Promise<never>(() => {}),
      () => Promise.reject(new Error("no answer")),
    ]) {
      mockGet.mockClear().mockImplementation(answer);
      const { unmount } = renderWithProviders(<IngestPage />);
      await waitFor(() => expect(mockGet).toHaveBeenCalled());
      expect(form()).toBeInTheDocument();
      expect(notice()).not.toBeInTheDocument();
      unmount();
    }
  });

  it("asks for it again when the API refuses the ingest without one", async () => {
    mockGet.mockResolvedValueOnce(JOHN).mockResolvedValue(NONE);
    startIngest.mockRejectedValue(
      new AxiosError("refused", undefined, undefined, undefined, {
        status: 409,
        data: { error: "edgar_identity_required", message: "none is set", details: null, hint: null },
      } as AxiosResponse),
    );
    renderWithProviders(<IngestPage />);
    await userEvent.type(await screen.findByRole("textbox"), "AAPL");
    await userEvent.click(form()!);
    expect(await screen.findByText("none is set")).toBeInTheDocument();
    await waitFor(() => expect(notice()).toBeInTheDocument());
  });

  it("does not hide a running ingest when the identity is deleted", async () => {
    ingestIs("failed");
    mockGet.mockResolvedValue(NONE);
    renderWithProviders(<IngestPage />);
    expect(await screen.findByText("Ingestion failed")).toBeInTheDocument();
    expect(notice()).not.toBeInTheDocument();
  });
});
