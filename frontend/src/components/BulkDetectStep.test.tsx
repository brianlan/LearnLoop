import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, cleanup, waitFor, act } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { BulkDetectStep } from "./BulkDetectStep";
import type { BulkBatch, BulkImage } from "@/types/bulkIngestion";

function readyImage(overrides: Partial<BulkImage> = {}): BulkImage {
  return {
    imageId: "img-1",
    status: "ready",
    order: 0,
    sourceImage: { bucket: "b", objectKey: "k" },
    subject: "math",
    boxes: [],
    detection: {},
    createdAt: "2026-07-03T00:00:00Z",
    updatedAt: "2026-07-03T00:00:00Z",
    ...overrides,
  };
}

function makeBatch(images: BulkImage[]): BulkBatch {
  return {
    id: "batch-1",
    userId: "user-1",
    status: "active",
    ingestionMode: "original",
    images,
    items: [],
    createdAt: "2026-07-03T00:00:00Z",
    updatedAt: "2026-07-03T00:00:00Z",
    expiresAt: "2026-07-04T00:00:00Z",
  };
}

function renderStep(images: BulkImage[]) {
  const props = {
    batch: makeBatch(images),
    isLoading: false,
    onDetect: vi.fn(),
    onSaveBoxes: vi.fn(),
    onCommit: vi.fn(),
    onDelete: vi.fn(),
  };
  render(<BulkDetectStep {...props} />);
  return props;
}

describe("BulkDetectStep `s` shortcut", () => {
  // Test 3 appends a plain text input outside the component; always remove
  // it so it cannot leak focus into later tests.
  let strayInput: HTMLInputElement | null = null;

  afterEach(() => {
    strayInput?.remove();
    strayInput = null;
    cleanup();
  });

  it("saves the pending subject when `s` is pressed while the select is focused (#667)", async () => {
    const user = userEvent.setup();
    const props = renderStep([readyImage()]);
    const select = screen.getByTestId("bulk-detect-subject-img-1");
    await user.selectOptions(select, "english");
    // No blur: the select still holds DOM focus, which used to swallow
    // the shortcut.
    await user.keyboard("s");
    expect(props.onSaveBoxes).toHaveBeenCalledTimes(1);
    expect(props.onSaveBoxes).toHaveBeenCalledWith("img-1", [], "english");
    await waitFor(() =>
      expect(
        screen.queryByTestId("bulk-detect-save-img-1"),
      ).not.toBeInTheDocument(),
    );
  });

  it("still saves after focus has left the select", async () => {
    const user = userEvent.setup();
    const props = renderStep([readyImage()]);
    const select = screen.getByTestId("bulk-detect-subject-img-1");
    await user.selectOptions(select, "english");
    select.blur();
    await user.keyboard("s");
    expect(props.onSaveBoxes).toHaveBeenCalledTimes(1);
    expect(props.onSaveBoxes).toHaveBeenCalledWith("img-1", [], "english");
  });

  it("does not save while typing in a text input", async () => {
    const user = userEvent.setup();
    const props = renderStep([readyImage()]);
    await user.selectOptions(
      screen.getByTestId("bulk-detect-subject-img-1"),
      "english",
    );
    strayInput = document.createElement("input");
    document.body.appendChild(strayInput);
    strayInput.focus();
    await user.keyboard("s");
    expect(props.onSaveBoxes).not.toHaveBeenCalled();
  });
});

describe("BulkDetectStep detecting poll (#727)", () => {
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  function renderPolling(onRefresh: ReturnType<typeof vi.fn>) {
    const props = {
      batch: makeBatch([readyImage({ status: "detecting" })]),
      isLoading: false,
      onDetect: vi.fn(),
      onSaveBoxes: vi.fn(),
      onCommit: vi.fn(),
      onDelete: vi.fn(),
      onRefresh,
    };
    return props;
  }

  it("polls onRefresh every 2.5s while an image is detecting and stops when done", () => {
    vi.useFakeTimers();
    const onRefresh = vi.fn();
    const props = renderPolling(onRefresh);
    const { rerender } = render(<BulkDetectStep {...props} />);

    act(() => {
      vi.advanceTimersByTime(2500);
    });
    expect(onRefresh).toHaveBeenCalledTimes(1);
    expect(onRefresh).toHaveBeenCalledWith("batch-1");
    act(() => {
      vi.advanceTimersByTime(2500);
    });
    expect(onRefresh).toHaveBeenCalledTimes(2);

    // Detection finished: no actionable image is detecting anymore.
    rerender(
      <BulkDetectStep {...props} batch={makeBatch([readyImage()])} />,
    );
    act(() => {
      vi.advanceTimersByTime(7500);
    });
    expect(onRefresh).toHaveBeenCalledTimes(2);
  });

  it("stops polling on unmount", () => {
    vi.useFakeTimers();
    const onRefresh = vi.fn();
    const props = renderPolling(onRefresh);
    const { unmount } = render(<BulkDetectStep {...props} />);

    act(() => {
      vi.advanceTimersByTime(2500);
    });
    expect(onRefresh).toHaveBeenCalledTimes(1);
    unmount();
    act(() => {
      vi.advanceTimersByTime(5000);
    });
    expect(onRefresh).toHaveBeenCalledTimes(1);
  });

  it("does not poll when no image is detecting or the batch is inactive", () => {
    vi.useFakeTimers();
    const onRefresh = vi.fn();
    render(
      <BulkDetectStep
        {...renderPolling(onRefresh)}
        batch={makeBatch([readyImage()])}
      />,
    );
    act(() => {
      vi.advanceTimersByTime(7500);
    });
    expect(onRefresh).not.toHaveBeenCalled();

    cleanup();
    const inactiveProps = renderPolling(onRefresh);
    render(
      <BulkDetectStep
        {...inactiveProps}
        batch={{ ...inactiveProps.batch, status: "expired" }}
      />,
    );
    act(() => {
      vi.advanceTimersByTime(7500);
    });
    expect(onRefresh).not.toHaveBeenCalled();
  });
});
