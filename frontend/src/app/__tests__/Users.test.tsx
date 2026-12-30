import { renderWithProviders, screen, userEvent, waitFor, within } from "@/test/utils";
import type { User } from "@/lib/types";
import UsersPage from "../admin/users/page";

vi.mock("@/hooks/useSession", () => ({ useSession: vi.fn() }));
vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  getUsers: vi.fn(),
  inviteUser: vi.fn(),
  setUserRole: vi.fn(),
  renewUserLink: vi.fn(),
  disableUser: vi.fn(),
  deleteUser: vi.fn(),
}));
import * as api from "@/lib/api";
import { useSession } from "@/hooks/useSession";

const EXPIRES = "2026-12-25T10:00:00Z";
const JANE: User = {
  id: 1,
  username: "jane",
  role: "admin",
  status: "active",
  enrolled: true,
  edgar_identity_set: true,
  created_at: "2026-12-22T10:00:00Z",
  link_expires_at: null,
};
const JOHN: User = { ...JANE, id: 2, username: "john", role: "user", edgar_identity_set: false };

function signedInAs(role: "admin" | "user") {
  vi.mocked(useSession).mockReturnValue({
    account: { username: "jane", role },
    error: null,
    refetch: vi.fn(),
  });
}

async function rowOf(username: string) {
  return within((await screen.findByText(username)).closest("tr")!);
}

describe("UsersPage", () => {
  beforeEach(() => {
    signedInAs("admin");
    vi.mocked(api.getUsers).mockResolvedValue({ users: [JANE, JOHN] });
  });
  afterEach(() => vi.resetAllMocks());

  it("[D1][security] asks the API for nothing when the user is no admin", () => {
    signedInAs("user");
    renderWithProviders(<UsersPage />);
    expect(screen.getByText(/Only an admin/)).toBeInTheDocument();
    expect(api.getUsers).not.toHaveBeenCalled();
  });

  it("[D1] invites a user and shows the link once", async () => {
    vi.mocked(api.inviteUser).mockResolvedValue({
      username: "new",
      token: "one-time",
      expires_at: EXPIRES,
    });
    renderWithProviders(<UsersPage />);
    await userEvent.type(await screen.findByLabelText("Username"), "new");
    await userEvent.click(screen.getByRole("button", { name: "Invite" }));
    const link = await screen.findByLabelText("Link");
    expect(link).toHaveValue(`${window.location.origin}/set-password#one-time`);
    expect(api.inviteUser).toHaveBeenCalledWith({ username: "new", role: "user" });
    await userEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByLabelText("Link")).not.toBeInTheDocument();
  });

  it.each([
    ["Disable", api.disableUser, "You can enable the account again later."],
    ["Delete", api.deleteUser, "The account and its EDGAR identity are deleted for good."],
  ])("[D65] asks before %s and says what it does", async (name, call, consequence) => {
    vi.mocked(call).mockResolvedValue();
    renderWithProviders(<UsersPage />);
    await userEvent.click((await rowOf("john")).getByRole("button", { name }));
    expect(call).not.toHaveBeenCalled();
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByText(/ingests are cancelled/)).toHaveTextContent(consequence);
    await userEvent.click(dialog.getByRole("button", { name }));
    await waitFor(() => expect(call).toHaveBeenCalledExactlyOnceWith(2));
  });

  it("[D68] says whether an EDGAR identity is set", async () => {
    renderWithProviders(<UsersPage />);
    expect((await rowOf("john")).getByText("Not set")).toBeInTheDocument();
    expect((await rowOf("jane")).getByText("Set")).toBeInTheDocument();
  });

  it("changes the role and resets the password", async () => {
    vi.mocked(api.setUserRole).mockResolvedValue();
    vi.mocked(api.renewUserLink).mockResolvedValue({
      username: "john",
      token: "reset",
      expires_at: EXPIRES,
    });
    renderWithProviders(<UsersPage />);
    const row = await rowOf("john");
    await userEvent.click(row.getByRole("button", { name: "Make admin" }));
    await waitFor(() => expect(api.setUserRole).toHaveBeenCalledWith(2, "admin"));
    await userEvent.click(row.getByRole("button", { name: "Reset password" }));
    expect(await screen.findByLabelText("Link")).toHaveValue(
      `${window.location.origin}/set-password#reset`,
    );
  });
});
