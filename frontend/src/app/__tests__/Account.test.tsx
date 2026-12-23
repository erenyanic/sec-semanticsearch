import { AxiosError, type AxiosResponse } from "axios";
import { fireEvent } from "@testing-library/react";
import { renderWithProviders, screen, userEvent } from "@/test/utils";
import AccountPage from "../account/page";

vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  getSession: vi.fn(),
  changePassword: vi.fn(),
  signOutEverywhere: vi.fn(),
}));
import { changePassword, getSession, signOutEverywhere } from "@/lib/api";
const mockChange = vi.mocked(changePassword);
const mockEverywhere = vi.mocked(signOutEverywhere);

const CURRENT = "correct horse battery";
const NEW = "another long passphrase";

function refusal(status: number, error: string): AxiosError {
  const data = { error, message: `message of ${error}`, details: null, hint: null };
  return new AxiosError("refused", undefined, undefined, undefined, {
    status,
    data,
  } as AxiosResponse);
}

async function fill(repeated: string) {
  await userEvent.type(await screen.findByLabelText("Current password"), CURRENT);
  await userEvent.type(screen.getByLabelText("New password"), NEW);
  await userEvent.type(screen.getByLabelText("Repeat the new password"), repeated);
}

describe("AccountPage", () => {
  beforeEach(() => {
    vi.mocked(getSession).mockResolvedValue({ username: "john", role: "user" });
    renderWithProviders(<AccountPage />);
  });
  afterEach(() => vi.resetAllMocks());

  it("[D1][security] changes the password and keeps none of the typed ones", async () => {
    mockChange.mockResolvedValue();
    await fill(NEW);
    await userEvent.click(screen.getByRole("button", { name: "Change password" }));
    expect(await screen.findByText(/Password changed/)).toBeInTheDocument();
    expect(mockChange).toHaveBeenCalledExactlyOnceWith({
      current_password: CURRENT,
      new_password: NEW,
    });
    for (const label of ["Current password", "New password", "Repeat the new password"]) {
      expect(screen.getByLabelText(label)).toHaveValue("");
    }
  });

  it("[D1] shows why the change was refused", async () => {
    mockChange.mockRejectedValue(refusal(403, "wrong_password"));
    await fill(NEW);
    await userEvent.click(screen.getByRole("button", { name: "Change password" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("message of wrong_password");
  });

  it("sends nothing when the two new passwords differ", async () => {
    await fill(`${NEW}!`);
    fireEvent.submit(screen.getByRole("button", { name: "Change password" }).closest("form")!);
    expect(await screen.findByRole("alert")).toHaveTextContent("different");
    expect(mockChange).not.toHaveBeenCalled();
  });

  it("[D2][security] says so when signing out everywhere failed", async () => {
    mockEverywhere.mockRejectedValue(refusal(503, "database_unavailable"));
    await userEvent.click(await screen.findByRole("button", { name: "Sign out everywhere" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("You are still signed in");
    expect(mockEverywhere).toHaveBeenCalledOnce();
  });
});
