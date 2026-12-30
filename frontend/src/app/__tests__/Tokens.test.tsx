import { renderWithProviders, screen, userEvent, waitFor, within } from "@/test/utils";
import type { Token } from "@/lib/types";
import TokensPage from "../admin/tokens/page";

vi.mock("@/hooks/useSession", () => ({ useSession: vi.fn() }));
vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  getTokens: vi.fn(),
  createToken: vi.fn(),
  revokeToken: vi.fn(),
}));
import * as api from "@/lib/api";
import { useSession } from "@/hooks/useSession";

const PERMISSIONS = [
  { name: "test:read", description: "Reads" },
  { name: "test:write", description: "Writes" },
];
const SCRAPER: Token = {
  id: 7,
  name: "scraper",
  permission: "test:read",
  status: "active",
  created_by: "jane",
  created_at: "2026-12-26T10:00:00Z",
  last_used_at: null,
  expires_at: "2027-03-26T10:00:00Z",
};

function signedInAs(role: "admin" | "user") {
  vi.mocked(useSession).mockReturnValue({
    account: { username: "jane", role },
    error: null,
    refetch: vi.fn(),
  });
}

async function rowOf(name: string) {
  return within((await screen.findByText(name)).closest("tr")!);
}

describe("TokensPage", () => {
  beforeEach(() => {
    signedInAs("admin");
    vi.mocked(api.getTokens).mockResolvedValue({ tokens: [SCRAPER], permissions: PERMISSIONS });
  });
  afterEach(() => vi.resetAllMocks());

  it("[D45][security] asks the API for nothing when the user is no admin", () => {
    signedInAs("user");
    renderWithProviders(<TokensPage />);
    expect(screen.getByText(/Only an admin/)).toBeInTheDocument();
    expect(api.getTokens).not.toHaveBeenCalled();
  });

  it("[D45][security] creates a token and shows it once", async () => {
    vi.mocked(api.createToken).mockResolvedValue({
      name: "backup",
      token: "sec_search_once",
      expires_at: null,
    });
    renderWithProviders(<TokensPage />);
    await userEvent.type(await screen.findByLabelText("Name"), "backup");
    await userEvent.selectOptions(screen.getByLabelText("Permission"), "test:write");
    await userEvent.selectOptions(screen.getByLabelText("Expires after"), "Never");
    await userEvent.click(screen.getByRole("button", { name: "Create token" }));
    expect(await screen.findByLabelText("Token")).toHaveValue("sec_search_once");
    expect(vi.mocked(api.createToken).mock.calls[0][0]).toEqual({
      name: "backup",
      permission: "test:write",
      expires_in_days: null,
    });
    await userEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByDisplayValue("sec_search_once")).not.toBeInTheDocument();
  });

  it("[D45] lets a token expire unless told otherwise", async () => {
    vi.mocked(api.createToken).mockResolvedValue({ name: "a", token: "t", expires_at: null });
    renderWithProviders(<TokensPage />);
    await userEvent.type(await screen.findByLabelText("Name"), "a");
    await userEvent.click(screen.getByRole("button", { name: "Create token" }));
    await screen.findByLabelText("Token");
    expect(vi.mocked(api.createToken).mock.calls[0][0]).toMatchObject({
      permission: "test:read",
      expires_in_days: 90,
    });
  });

  it("[D45] offers no form while no permission exists", async () => {
    vi.mocked(api.getTokens).mockResolvedValue({ tokens: [], permissions: [] });
    renderWithProviders(<TokensPage />);
    expect(await screen.findByText(/nothing that a program can use/)).toBeInTheDocument();
    expect(screen.getByText("There are no tokens.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Create token" })).not.toBeInTheDocument();
  });

  it("[D45] lists each token's state and asks before revoking", async () => {
    const old: Token = { ...SCRAPER, id: 3, name: "old", status: "revoked", created_by: "deleted user" };
    vi.mocked(api.getTokens).mockResolvedValue({
      tokens: [SCRAPER, old],
      permissions: PERMISSIONS,
    });
    vi.mocked(api.revokeToken).mockResolvedValue();
    renderWithProviders(<TokensPage />);
    const revoked = await rowOf("old");
    expect(revoked.getByText(/by deleted user/)).toBeInTheDocument();
    expect(revoked.queryByRole("button", { name: "Revoke" })).not.toBeInTheDocument();
    const active = await rowOf("scraper");
    expect(active.getByText("Never")).toBeInTheDocument();
    await userEvent.click(active.getByRole("button", { name: "Revoke" }));
    expect(api.revokeToken).not.toHaveBeenCalled();
    const dialog = within(screen.getByRole("dialog"));
    await userEvent.click(dialog.getByRole("button", { name: "Revoke" }));
    await waitFor(() => expect(api.revokeToken).toHaveBeenCalledExactlyOnceWith(7));
  });

  it("[D45] says why a token was refused", async () => {
    vi.mocked(api.createToken).mockRejectedValue(new Error("Name taken"));
    renderWithProviders(<TokensPage />);
    await userEvent.type(await screen.findByLabelText("Name"), "scraper");
    await userEvent.click(screen.getByRole("button", { name: "Create token" }));
    expect(await screen.findByText("Name taken")).toBeInTheDocument();
    expect(screen.queryByLabelText("Token")).not.toBeInTheDocument();
  });
});
