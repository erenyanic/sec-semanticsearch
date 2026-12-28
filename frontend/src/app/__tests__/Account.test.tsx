import { AxiosError, type AxiosResponse } from "axios";
import { fireEvent } from "@testing-library/react";
import { renderWithProviders, screen, userEvent, waitFor } from "@/test/utils";
import AccountPage from "../account/page";

vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  getSession: vi.fn(),
  changePassword: vi.fn(),
  signOutEverywhere: vi.fn(),
  getEdgarIdentity: vi.fn(),
  setEdgarIdentity: vi.fn(),
  deleteEdgarIdentity: vi.fn(),
}));
import {
  changePassword,
  deleteEdgarIdentity,
  getEdgarIdentity,
  getSession,
  setEdgarIdentity,
  signOutEverywhere,
} from "@/lib/api";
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
    vi.mocked(getEdgarIdentity).mockResolvedValue({ name: null, email: null });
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

describe("[D68] AccountPage, the EDGAR identity", () => {
  const JOHN = { name: "John Doe", email: "john@example.com" };
  const NONE = { name: null, email: null };
  const mockGet = vi.mocked(getEdgarIdentity);
  const mockSet = vi.mocked(setEdgarIdentity);
  const mockDelete = vi.mocked(deleteEdgarIdentity);
  const button = (name: string) => screen.getByRole("button", { name });

  beforeEach(() => {
    vi.mocked(getSession).mockResolvedValue({ username: "john", role: "user" });
  });
  afterEach(() => vi.resetAllMocks());

  it("sets it, and then offers to delete it", async () => {
    mockGet.mockResolvedValueOnce(NONE).mockResolvedValue(JOHN);
    mockSet.mockResolvedValue();
    renderWithProviders(<AccountPage />);
    await userEvent.type(await screen.findByLabelText("Full name"), JOHN.name);
    await userEvent.type(screen.getByLabelText("Email address"), JOHN.email);
    expect(screen.queryByRole("button", { name: "Delete identity" })).not.toBeInTheDocument();
    await userEvent.click(button("Save identity"));
    expect(await screen.findByText("EDGAR identity saved.")).toBeInTheDocument();
    expect(mockSet).toHaveBeenCalledExactlyOnceWith(JOHN);
    expect(await screen.findByRole("button", { name: "Delete identity" })).toBeInTheDocument();
  });

  it("shows the stored one, and deletes it without saving it again", async () => {
    mockGet.mockResolvedValueOnce(JOHN).mockResolvedValue(NONE);
    mockDelete.mockResolvedValue();
    renderWithProviders(<AccountPage />);
    expect(await screen.findByLabelText("Full name")).toHaveValue(JOHN.name);
    expect(screen.getByLabelText("Email address")).toHaveValue(JOHN.email);
    await userEvent.click(button("Delete identity"));
    await waitFor(() => expect(screen.getByLabelText("Full name")).toHaveValue(""));
    expect(mockDelete).toHaveBeenCalledOnce();
    expect(mockSet).not.toHaveBeenCalled();
  });

  it("says why it was refused and keeps what was typed", async () => {
    mockGet.mockResolvedValue(NONE);
    mockSet.mockRejectedValue(refusal(400, "edgar_name_refused"));
    renderWithProviders(<AccountPage />);
    await userEvent.type(await screen.findByLabelText("Full name"), "J\u00f6hn");
    await userEvent.type(screen.getByLabelText("Email address"), JOHN.email);
    await userEvent.click(button("Save identity"));
    expect(await screen.findByRole("alert")).toHaveTextContent("message of edgar_name_refused");
    expect(screen.getByLabelText("Full name")).toHaveValue("J\u00f6hn");
  });

  it("can replace or delete one that cannot be read", async () => {
    mockGet.mockRejectedValue(refusal(500, "edgar_identity_unreadable"));
    renderWithProviders(<AccountPage />);
    expect(await screen.findByRole("alert")).toHaveTextContent("edgar_identity_unreadable");
    expect(screen.getByLabelText("Full name")).toHaveValue("");
    expect(button("Save identity")).toBeEnabled();
    expect(button("Delete identity")).toBeEnabled();
  });
});
