import { AxiosError, type AxiosResponse } from "axios";
import { extractApiError } from "../api";

describe("extractApiError", () => {
  function refusal(status: number, data: unknown): AxiosError {
    return new AxiosError(`Request failed with status code ${status}`, "ERR", undefined, undefined, {
      data,
      status,
      statusText: "",
      headers: {},
      config: {} as never,
    } as AxiosResponse);
  }

  it("[D27] returns the API's envelope as it is", () => {
    const envelope = {
      error: "invalid_request",
      message: "Field required; must be positive",
      details: "body.query: Field required; body.top_k: must be positive",
      hint: null,
    };
    expect(extractApiError(refusal(422, envelope))).toEqual(envelope);
  });

  it.each(["<html>502 Bad Gateway</html>", null, "", { detail: "an old shape" }, []])(
    "[D27] falls back to a generic error for another body: %j",
    (body) => {
      expect(extractApiError(refusal(502, body))).toEqual({
        error: "NetworkError",
        message: "Request failed with status code 502",
        details: null,
        hint: null,
      });
    },
  );

  it("handles network error (no response)", () => {
    const err = new Error("Network Error");

    const result = extractApiError(err);
    expect(result.error).toBe("NetworkError");
    expect(result.message).toBe("Network Error");
  });

  it("handles non-Error unknown values", () => {
    const result = extractApiError("something weird");
    expect(result.error).toBe("NetworkError");
    expect(result.message).toBe("An unexpected error occurred");
  });

  it("handles AxiosError with no response data", () => {
    const axiosErr = new AxiosError("timeout", "ECONNABORTED");

    const result = extractApiError(axiosErr);
    expect(result.error).toBe("NetworkError");
    expect(result.message).toBe("timeout");
  });
});