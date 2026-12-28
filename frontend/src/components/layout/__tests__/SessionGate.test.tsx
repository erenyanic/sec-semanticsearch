import { AxiosError, type AxiosResponse } from "axios";
import { act, renderWithProviders, screen, userEvent, waitFor } from "@/test/utils";
import { useEdgarIdentity } from "@/hooks/useEdgarIdentity";
import { SessionGate } from "../SessionGate";

const { pathname, listeners } = vi.hoisted(() => ({
  pathname: { current: "/filings" },
  listeners: new Set<() => void>(),
}));

vi.mock("next/navigation", () => ({ usePathname: () => pathname.current }));
vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  getEdgarIdentity: vi.fn(),
  getSession: vi.fn(),
  signIn: vi.fn(),
  onSessionEnded: (listener: () => void) => {
    listeners.add(listener);
    return () => listeners.delete(listener);
  },
}));

import { getEdgarIdentity, getSession, signIn } from "@/lib/api";
const mockGetSession = vi.mocked(getSession);
const mockSignIn = vi.mocked(signIn);

function refusal(status: number, error: string): AxiosError {
  const data = { error, message: `message of ${error}`, details: null, hint: null };
  return new AxiosError("refused", undefined, undefined, undefined, {
    status,
    data,
  } as AxiosResponse);
}

const JANE = { username: "jane", role: "admin" } as const;

describe("SessionGate", () => {
  beforeEach(() => {
    pathname.current = "/filings";
  });
  afterEach(() => vi.resetAllMocks());

  it("shows the page to a signed-in user", async () => {
    mockGetSession.mockResolvedValue(JANE);
    renderWithProviders(<SessionGate>the page</SessionGate>);
    expect(screen.queryByText("the page")).not.toBeInTheDocument();
    expect(await screen.findByText("the page")).toBeInTheDocument();
  });

  it("[D1][security] shows the sign-in form instead, and the page after signing in", async () => {
    mockGetSession.mockRejectedValue(refusal(401, "not_signed_in"));
    mockSignIn.mockRejectedValueOnce(refusal(401, "sign_in_failed")).mockResolvedValue(JANE);
    renderWithProviders(<SessionGate>the page</SessionGate>);

    await userEvent.type(await screen.findByLabelText("Username"), "jane");
    await userEvent.type(screen.getByLabelText("Password"), "a wrong password");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("message of sign_in_failed");
    expect(screen.getByLabelText("Password")).toHaveValue("");
    expect(screen.queryByText("the page")).not.toBeInTheDocument();

    await userEvent.type(screen.getByLabelText("Password"), "correct horse battery");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByText("the page")).toBeInTheDocument();
  });

  it("[D68][security] never shows the next user the previous one's EDGAR identity", async () => {
    function Identity() {
      return <p>the page of {useEdgarIdentity().data?.name ?? "nobody"}</p>;
    }
    vi.mocked(getEdgarIdentity).mockResolvedValueOnce({ name: "Jane Doe", email: "j@x.org" });
    mockGetSession.mockResolvedValueOnce(JANE);
    renderWithProviders(<SessionGate><Identity /></SessionGate>);
    expect(await screen.findByText("the page of Jane Doe")).toBeInTheDocument();

    mockGetSession.mockRejectedValue(refusal(401, "not_signed_in"));
    act(() => listeners.forEach((listener) => listener()));
    mockSignIn.mockResolvedValue({ username: "john", role: "user" });
    // John's own answer never comes, so whatever is shown was kept.
    vi.mocked(getEdgarIdentity).mockReturnValue(new Promise(() => {}));
    await userEvent.type(await screen.findByLabelText("Username"), "john");
    await userEvent.type(screen.getByLabelText("Password"), "correct horse battery");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByText("the page of nobody")).toBeInTheDocument();
  });

  it("[D1] says how to create the first admin", async () => {
    mockGetSession.mockRejectedValue(refusal(401, "setup_required"));
    renderWithProviders(<SessionGate>the page</SessionGate>);
    expect(await screen.findByText(/create-first-admin/)).toBeInTheDocument();
  });

  it("[D74] does not ask for the password during an outage", async () => {
    mockGetSession.mockRejectedValue(refusal(503, "database_unavailable"));
    renderWithProviders(<SessionGate>the page</SessionGate>);
    const retry = await screen.findByRole("button", { name: "Try again" }, { timeout: 3000 });
    expect(screen.queryByLabelText("Password")).not.toBeInTheDocument();
    mockGetSession.mockResolvedValue(JANE);
    await userEvent.click(retry);
    expect(await screen.findByText("the page")).toBeInTheDocument();
  });

  it("[D2][security] hides the page once a request finds the session gone", async () => {
    mockGetSession.mockResolvedValueOnce(JANE);
    renderWithProviders(<SessionGate>the page</SessionGate>);
    await screen.findByText("the page");
    mockGetSession.mockRejectedValue(refusal(401, "not_signed_in"));
    act(() => listeners.forEach((listener) => listener()));
    expect(await screen.findByLabelText("Password")).toBeInTheDocument();
    expect(screen.queryByText("the page")).not.toBeInTheDocument();
  });

  it.each(["/set-password", "/set-password/"])("opens the one-time link's page %s without a session", async (path) => {
    pathname.current = path;
    mockGetSession.mockRejectedValue(refusal(401, "not_signed_in"));
    renderWithProviders(<SessionGate>the page</SessionGate>);
    await waitFor(() => expect(screen.getByText("the page")).toBeInTheDocument());
  });

  it("[D1][security] opens no address that only begins like it", async () => {
    pathname.current = "/set-password/filings";
    mockGetSession.mockRejectedValue(refusal(401, "not_signed_in"));
    renderWithProviders(<SessionGate>the page</SessionGate>);
    await waitFor(() => expect(screen.getByRole("heading", { name: "Sign in" })).toBeVisible());
    expect(screen.queryByText("the page")).not.toBeInTheDocument();
  });
});
