import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";

import type { TaskStatus } from "@/lib/types";
import { useIngest } from "../useIngest";

vi.mock("@/lib/api", () => ({ getTasks: vi.fn() }));
const watched = vi.hoisted((): string[] => []);
vi.mock("@/lib/websocket", () => ({
  IngestWebSocket: class {
    constructor(taskId: string) {
      watched.push(taskId);
    }
    connect() {}
    close() {}
  },
}));

import { getTasks } from "@/lib/api";

function task(id: string, own: boolean, status: TaskStatus["status"] = "running"): TaskStatus {
  return {
    task_id: id,
    own,
    status,
    tickers: ["AAPL"],
    form_types: ["10-K"],
    progress: {
      current_ticker: null,
      current_form_type: null,
      step_label: "",
      step_index: 0,
      step_total: 5,
      filings_done: 0,
      filings_total: 1,
      filings_skipped: 0,
      filings_failed: 0,
    },
    results: [],
    error: null,
    started_at: null,
    completed_at: null,
  };
}

async function open(tasks: TaskStatus[]) {
  vi.mocked(getTasks).mockReset().mockResolvedValue({ tasks, total: tasks.length });
  const client = new QueryClient();
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const { result } = renderHook(() => useIngest(), { wrapper });
  await waitFor(() => expect(getTasks).toHaveBeenCalled());
  await vi.mocked(getTasks).mock.results[0].value;
  return result;
}

describe("useIngest — the task found when the page opens", () => {
  beforeEach(() => {
    watched.length = 0;
  });

  it("[D3] is the user's own, although an admin is sent everyone's", async () => {
    const result = await open([task("others", false), task("mine", true)]);
    await waitFor(() => expect(result.current.taskId).toBe("mine"));
    expect(watched).toEqual(["mine"]);
  });

  it("[D3] is none if only others are ingesting, so an admin can start one", async () => {
    const result = await open([task("others", false), task("finished", true, "completed")]);
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(result.current.taskId).toBeNull();
    expect(result.current.isActive).toBe(false);
    expect(watched).toEqual([]);
  });
});
