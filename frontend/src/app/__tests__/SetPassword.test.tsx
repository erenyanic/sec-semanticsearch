import { fireEvent } from "@testing-library/react";
import { renderWithProviders, screen, userEvent } from "@/test/utils";
import SetPasswordPage from "../set-password/page";

vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  setPassword: vi.fn(),
}));
import { setPassword } from "@/lib/api";
const mockSetPassword = vi.mocked(setPassword);

const PASSWORD = "correct horse battery";

async function fill(password: string, repeated: string) {
  await userEvent.type(screen.getByLabelText("New password"), password);
  await userEvent.type(screen.getByLabelText("Repeat the password"), repeated);
}

describe("SetPasswordPage", () => {
  beforeEach(() => window.history.replaceState(null, "", "/set-password#the-token"));
  afterEach(() => vi.resetAllMocks());

  it("[D1][security] sends the token from the fragment, then removes it", async () => {
    mockSetPassword.mockResolvedValue({ username: "jane" });
    renderWithProviders(<SetPasswordPage />);
    await fill(PASSWORD, PASSWORD);
    await userEvent.click(screen.getByRole("button", { name: "Set password" }));
    expect(await screen.findByText("jane")).toBeInTheDocument();
    expect(mockSetPassword).toHaveBeenCalledExactlyOnceWith({
      token: "the-token",
      password: PASSWORD,
    });
    expect(window.location.hash).toBe("");
  });

  it("sends nothing when the two passwords differ", async () => {
    renderWithProviders(<SetPasswordPage />);
    await fill(PASSWORD, `${PASSWORD}!`);
    fireEvent.submit(screen.getByRole("button", { name: "Set password" }).closest("form")!);
    expect(await screen.findByRole("alert")).toHaveTextContent("different");
    expect(mockSetPassword).not.toHaveBeenCalled();
  });

  it("asks for the complete link without a token", () => {
    window.history.replaceState(null, "", "/set-password");
    renderWithProviders(<SetPasswordPage />);
    expect(screen.getByText(/complete link/)).toBeInTheDocument();
    expect(screen.queryByLabelText("New password")).not.toBeInTheDocument();
  });
});
