import { render, screen } from "@testing-library/react";
import ErrorPage from "../error";

const TEXT = "relation \"accounts\" does not exist";

describe("ErrorPage", () => {
  const log = vi.spyOn(console, "error").mockImplementation(() => {});
  afterEach(() => log.mockClear());

  it("[D14][security] shows the server's reference, never the error's text", () => {
    const { container } = render(
      <ErrorPage error={Object.assign(new Error(TEXT), { digest: "1234567890" })} reset={vi.fn()} />,
    );
    expect(container.textContent).toContain("reference: 1234567890");
    expect(container.innerHTML).not.toContain("relation");
  });

  it("[D14][security] makes up a reference for an error in the browser and logs it", () => {
    const error = new Error(TEXT);
    const { container, rerender } = render(<ErrorPage error={error} reset={vi.fn()} />);
    const reference = container.textContent!.match(/reference: ([a-z0-9]+)/)![1];
    expect(container.innerHTML).not.toContain("relation");
    expect(log).toHaveBeenCalledWith(expect.stringContaining(reference), error);
    rerender(<ErrorPage error={error} reset={vi.fn()} />);
    expect(container.textContent).toContain(reference);
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });
});
