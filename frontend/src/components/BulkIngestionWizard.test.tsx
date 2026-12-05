import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, waitFor, fireEvent, act } from "@testing-library/react";
import { BulkIngestionWizard } from "./BulkIngestionWizard";
import { ApiError } from "@/api/client";
import type { BatchResponse, BulkBatch, BulkImage, BulkItem } from "@/types/bulkIngestion";

const mocks = vi.hoisted(() => ({
  getActiveBatch: vi.fn<() => Promise<BatchResponse>>(),
  getBatch: vi.fn<() => Promise<BatchResponse>>(),
  createBatch: vi.fn<() => Promise<BatchResponse>>(),
  abandonBatch: vi.fn<() => Promise<BatchResponse>>(),
  uploadBatchImages: vi.fn<() => Promise<BatchResponse>>(),
  detectImageBoxes: vi.fn<() => Promise<BatchResponse>>(),
  saveImageBoxes: vi.fn<() => Promise<BatchResponse>>(),
  commitImage: vi.fn<() => Promise<BatchResponse>>(),
  deleteImage: vi.fn<() => Promise<BatchResponse>>(),
  startBatchExtraction: vi.fn<() => Promise<BatchResponse>>(),
  submitBatch: vi.fn<() => Promise<{ submitSummary: { batchId: string; status: string; items: unknown[] } }>>(),
  retryItem: vi.fn<() => Promise<BatchResponse>>(),
  deleteBatchItem: vi.fn<() => Promise<BatchResponse>>(),
  undoDeleteBatchItem: vi.fn<() => Promise<BatchResponse>>(),
  updateItemDraft: vi.fn<() => Promise<BatchResponse>>(),
}));

vi.mock("@/api/bulkIngestion", () => ({
  getActiveBatch: mocks.getActiveBatch,
  getBatch: mocks.getBatch,
  createBatch: mocks.createBatch,
  abandonBatch: mocks.abandonBatch,
  uploadBatchImages: mocks.uploadBatchImages,
  detectImageBoxes: mocks.detectImageBoxes,
  saveImageBoxes: mocks.saveImageBoxes,
  commitImage: mocks.commitImage,
  deleteImage: mocks.deleteImage,
  startBatchExtraction: mocks.startBatchExtraction,
  submitBatch: mocks.submitBatch,
  retryItem: mocks.retryItem,
  deleteBatchItem: mocks.deleteBatchItem,
  undoDeleteBatchItem: mocks.undoDeleteBatchItem,
  updateItemDraft: mocks.updateItemDraft,
}));

function makeBatch(overrides: Partial<BulkBatch> = {}): BulkBatch {
  return {
    id: "batch-1",
    userId: "user-1",
    status: "active",
    ingestionMode: "original",
    images: [],
    items: [],
    createdAt: "2026-07-03T00:00:00Z",
    updatedAt: "2026-07-03T00:00:00Z",
    expiresAt: "2026-07-04T00:00:00Z",
    ...overrides,
  };
}

function committedImage(overrides: Partial<BulkImage> = {}): BulkImage {
  return {
    imageId: "img-1",
    status: "committed",
    order: 0,
    sourceImage: { bucket: "b", objectKey: "k" },
    boxes: [],
    detection: {},
    createdAt: "2026-07-03T00:00:00Z",
    updatedAt: "2026-07-03T00:00:00Z",
    ...overrides,
  };
}

function deletedImage(overrides: Partial<BulkImage> = {}): BulkImage {
  return committedImage({ status: "deleted", ...overrides });
}

function queuedItem(overrides: Partial<BulkItem> = {}): BulkItem {
  return {
    itemId: "item-1",
    imageId: "img-1",
    batchId: "batch-1",
    status: "queued",
    order: 0,
    draft: {},
    extraction: {},
    retryCount: 0,
    submit: {},
    origin: {},
    contentRevision: 0,
    variation: null,
    createdAt: "2026-07-03T00:00:00Z",
    updatedAt: "2026-07-03T00:00:00Z",
    ...overrides,
  };
}

function readyItem(overrides: Partial<BulkItem> = {}): BulkItem {
  return {
    itemId: "item-1",
    imageId: "img-1",
    batchId: "batch-1",
    status: "ready",
    order: 0,
    draft: {
      text: "What is 2+2?",
      problemType: "short-answer",
      correctAnswer: "4",
    },
    extraction: {},
    retryCount: 0,
    submit: {},
    origin: {},
    contentRevision: 0,
    variation: null,
    createdAt: "2026-07-03T00:00:00Z",
    updatedAt: "2026-07-03T00:00:00Z",
    ...overrides,
  };
}

function submittedItem(overrides: Partial<BulkItem> = {}): BulkItem {
  return {
    itemId: "item-1",
    imageId: "img-1",
    batchId: "batch-1",
    status: "submitted",
    order: 0,
    draft: {
      text: "What is 2+2?",
      problemType: "short-answer",
      correctAnswer: "4",
    },
    extraction: {},
    retryCount: 0,
    submit: { submittedProblemId: "problem-1" },
    origin: {},
    contentRevision: 0,
    variation: null,
    createdAt: "2026-07-03T00:00:00Z",
    updatedAt: "2026-07-03T00:00:00Z",
    ...overrides,
  };
}

describe("BulkIngestionWizard", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
    const notFound = new ApiError("No active batch found", 404, "NOT_FOUND");
    mocks.getActiveBatch.mockRejectedValue(notFound);
    mocks.getBatch.mockRejectedValue(notFound);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it("shows loading state then upload step when no active batch exists", async () => {
    mocks.getActiveBatch.mockRejectedValue(
      new ApiError("No active batch found", 404, "NOT_FOUND"),
    );

    render(<BulkIngestionWizard />);
    expect(screen.getByTestId("bulk-wizard-loading")).toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-upload-step")).toBeInTheDocument();
    });
    expect(screen.getByTestId("bulk-wizard-create-batch")).toBeInTheDocument();
  });

  it("shows error state when loading the batch fails", async () => {
    mocks.getActiveBatch.mockRejectedValue(new Error("Network error"));

    render(<BulkIngestionWizard />);

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-error")).toBeInTheDocument();
    });
    expect(screen.getByText("Network error")).toBeInTheDocument();
  });

  it("shows expired empty state for an expired batch", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({ status: "expired" }),
    });

    render(<BulkIngestionWizard />);

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-expired")).toBeInTheDocument();
    });
    expect(screen.getByText(/has expired/i)).toBeInTheDocument();
  });

  it("shows detect step when active batch has uncommitted images", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "uploaded",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k" },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-detect-step")).toBeInTheDocument();
    });
  });

  it("creates a batch and switches to upload input", async () => {
    mocks.getActiveBatch.mockRejectedValue(
      new ApiError("No active batch found", 404, "NOT_FOUND"),
    );
    mocks.createBatch.mockResolvedValue({ batch: makeBatch({ id: "batch-new" }) });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-create-batch")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-wizard-create-batch"));

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-upload-input")).toBeInTheDocument();
    });
    expect(mocks.createBatch).toHaveBeenCalledTimes(1);
    expect(mocks.createBatch).toHaveBeenCalledWith("original");
  });

  it("keeps create available when a submission is already in progress", async () => {
    mocks.getActiveBatch.mockRejectedValue(
      new ApiError("No active batch found", 404, "NOT_FOUND"),
    );
    mocks.createBatch.mockRejectedValue(
      new ApiError(
        "A submission is in progress; try again shortly",
        409,
        "SUBMISSION_IN_PROGRESS",
      ),
    );

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-create-batch")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-wizard-create-batch"));

    // Retryable busy response shows inline so Create stays usable (#726).
    await waitFor(() => {
      expect(screen.getByTestId("bulk-upload-error")).toHaveTextContent(
        "A submission is in progress; try again shortly",
      );
    });
    expect(screen.queryByTestId("bulk-wizard-error")).not.toBeInTheDocument();
    expect(screen.getByTestId("bulk-wizard-create-batch")).toBeInTheDocument();
  });

  it("shows an expiration notice for an expired unfinished batch and clears it on create", async () => {
    mocks.getActiveBatch.mockRejectedValue(
      new ApiError("No active batch found", 404, "NOT_FOUND", {
        reason: "BATCH_EXPIRED",
        expiredAt: "2026-12-04T00:00:00Z",
      }),
    );
    mocks.createBatch.mockResolvedValue({
      batch: makeBatch({ id: "batch-new" }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-upload-expired-notice")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-wizard-create-batch"));
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-upload-input")).toBeInTheDocument();
    });
    expect(
      screen.queryByTestId("bulk-upload-expired-notice"),
    ).not.toBeInTheDocument();
  });

  it("shows no expiration notice for a plain 404", async () => {
    mocks.getActiveBatch.mockRejectedValue(
      new ApiError("No active batch found", 404, "NOT_FOUND"),
    );

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-create-batch")).toBeInTheDocument();
    });
    expect(
      screen.queryByTestId("bulk-upload-expired-notice"),
    ).not.toBeInTheDocument();
  });

  it("creates a variant batch with the selected mode", async () => {
    mocks.getActiveBatch.mockRejectedValue(
      new ApiError("No active batch found", 404, "NOT_FOUND"),
    );
    mocks.createBatch.mockResolvedValue({
      batch: makeBatch({ id: "batch-variant", ingestionMode: "data-only" }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-create-batch")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-wizard-mode-data-only"));
    fireEvent.click(screen.getByTestId("bulk-wizard-create-batch"));

    await waitFor(() => {
      expect(mocks.createBatch).toHaveBeenCalledWith("data-only");
    });
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-mode-locked")).toHaveTextContent(
        "Variant (data-only)",
      );
    });
  });

  it("shows the stored mode as locked when resuming a batch", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({ ingestionMode: "transfer-variant", images: [] }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-mode-locked")).toBeInTheDocument();
    });
    expect(screen.getByTestId("bulk-wizard-mode-locked")).toHaveTextContent(
      "Transfer Variant",
    );
    expect(screen.queryByTestId("bulk-wizard-mode-original")).not.toBeInTheDocument();
  });

  it("shows a safe legacy label when resuming a legacy data-and-wording batch", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({ ingestionMode: "data-and-wording", images: [] }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-mode-locked")).toBeInTheDocument();
    });
    // Legacy batches stay readable without offering the legacy value as a
    // selectable new mode (#656).
    expect(screen.getByTestId("bulk-wizard-mode-locked")).toHaveTextContent(
      "Variant (legacy)",
    );
    expect(screen.queryByTestId("bulk-wizard-mode-data-and-wording")).not.toBeInTheDocument();
  });

  it("advances to review step when batch has committed images and queued items", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "committed",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k" },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
        items: [
          {
            itemId: "item-1",
            imageId: "img-1",
            batchId: "batch-1",
            status: "queued",
            order: 0,
            draft: {},
            extraction: {},
            retryCount: 0,
            submit: {},
            origin: {},
            contentRevision: 0,
            variation: null,
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });
    mocks.uploadBatchImages.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "committed",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k" },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-review-step")).toBeInTheDocument();
    });
  });

  it("starts extraction once when entering the review step and not again on poll refresh", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "committed",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k" },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
        items: [
          {
            itemId: "item-1",
            imageId: "img-1",
            batchId: "batch-1",
            status: "queued",
            order: 0,
            draft: {},
            extraction: {},
            retryCount: 0,
            submit: {},
            origin: {},
            contentRevision: 0,
            variation: null,
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });
    mocks.startBatchExtraction.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "committed",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k" },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
        items: [
          {
            itemId: "item-1",
            imageId: "img-1",
            batchId: "batch-1",
            status: "queued",
            order: 0,
            draft: {},
            extraction: {},
            retryCount: 0,
            submit: {},
            origin: {},
            contentRevision: 0,
            variation: null,
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });
    mocks.getBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "committed",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k" },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
        items: [
          {
            itemId: "item-1",
            imageId: "img-1",
            batchId: "batch-1",
            status: "extracting",
            order: 0,
            draft: {},
            extraction: {},
            retryCount: 0,
            submit: {},
            origin: {},
            contentRevision: 0,
            variation: null,
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-review-step")).toBeInTheDocument();
    });
    expect(mocks.startBatchExtraction).toHaveBeenCalledTimes(1);
    expect(mocks.startBatchExtraction).toHaveBeenCalledWith("batch-1");

    await act(async () => {
      vi.advanceTimersByTime(2500);
    });

    await waitFor(() => {
      expect(mocks.getBatch).toHaveBeenCalledWith("batch-1");
    });
    expect(mocks.startBatchExtraction).toHaveBeenCalledTimes(1);

    vi.useRealTimers();
  });

  it("does not persist batch state in localStorage", async () => {
    const getItemSpy = vi.spyOn(Storage.prototype, "getItem");
    const setItemSpy = vi.spyOn(Storage.prototype, "setItem");

    mocks.getActiveBatch.mockRejectedValue(
      new ApiError("No active batch found", 404, "NOT_FOUND"),
    );

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-upload-step")).toBeInTheDocument();
    });

    expect(getItemSpy).not.toHaveBeenCalledWith(expect.stringContaining("batch"));
    expect(setItemSpy).not.toHaveBeenCalledWith(expect.stringContaining("batch"), expect.anything());
  });

  it("uploads images and advances to the detect step", async () => {
    mocks.getActiveBatch.mockRejectedValue(
      new ApiError("No active batch found", 404, "NOT_FOUND"),
    );
    mocks.createBatch.mockResolvedValue({ batch: makeBatch({ id: "batch-new" }) });
    mocks.uploadBatchImages.mockResolvedValue({
      batch: makeBatch({
        id: "batch-new",
        images: [
          {
            imageId: "img-1",
            status: "uploaded",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 100, height: 100 },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-create-batch")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-wizard-create-batch"));
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-upload-input")).toBeInTheDocument();
    });

    const file = new File(["image"], "test.png", { type: "image/png" });
    fireEvent.change(screen.getByTestId("bulk-wizard-upload-input"), {
      target: { files: [file] },
    });

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-detect-step")).toBeInTheDocument();
    });
    expect(mocks.uploadBatchImages).toHaveBeenCalledWith("batch-new", [file]);
  });

  it("runs detection, expands boxes, and persists them", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "uploaded",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 100, height: 100 },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });
    mocks.detectImageBoxes.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "ready",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 100, height: 100 },
            subject: "math",
            boxes: [{ boxId: "box-1", x: 10, y: 10, width: 20, height: 20 }],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });
    mocks.saveImageBoxes.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "ready",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 100, height: 100 },
            subject: "math",
            boxes: [{ boxId: "box-1", x: 5, y: 8, width: 30, height: 24 }],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-image-img-1")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-detect-run-img-1"));

    await waitFor(() => {
      expect(mocks.detectImageBoxes).toHaveBeenCalledWith("batch-1", "img-1");
    });
    await waitFor(() => {
      expect(mocks.saveImageBoxes).toHaveBeenCalledWith(
        "batch-1",
        "img-1",
        [{ boxId: "box-1", x: 5, y: 8, width: 30, height: 24 }],
        "math",
      );
    });
    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-commit-img-1")).toBeInTheDocument();
    });
  });

  it("retains the detection response when saving expanded boxes fails", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "uploaded",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 100, height: 100 },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });
    mocks.detectImageBoxes.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "ready",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 100, height: 100 },
            subject: "math",
            boxes: [{ boxId: "box-1", x: 10, y: 10, width: 20, height: 20 }],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });
    mocks.saveImageBoxes.mockRejectedValue(new Error("Save failed"));

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-image-img-1")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-detect-run-img-1"));

    await waitFor(() => {
      expect(mocks.saveImageBoxes).toHaveBeenCalledWith(
        "batch-1",
        "img-1",
        [{ boxId: "box-1", x: 5, y: 8, width: 30, height: 24 }],
        "math",
      );
    });
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-error")).toBeInTheDocument();
    });
    expect(screen.getByText("Save failed")).toBeInTheDocument();
  });

  it("commits an image after reviewing boxes", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "ready",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 100, height: 100 },
            boxes: [{ boxId: "box-1", x: 10, y: 10, width: 20, height: 20 }],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });
    mocks.commitImage.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "committed",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 100, height: 100 },
            boxes: [{ boxId: "box-1", x: 10, y: 10, width: 20, height: 20 }],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
        items: [
          {
            itemId: "item-1",
            imageId: "img-1",
            batchId: "batch-1",
            status: "queued",
            order: 0,
            draft: {},
            extraction: {},
            retryCount: 0,
            submit: {},
            origin: {},
            contentRevision: 0,
            variation: null,
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-commit-img-1")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-detect-commit-img-1"));

    await waitFor(() => {
      expect(mocks.commitImage).toHaveBeenCalledWith("batch-1", "img-1");
    });
  });

  it("surfaces mutation error message when detection fails", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "uploaded",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 100, height: 100 },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });
    mocks.detectImageBoxes.mockRejectedValue(new Error("VLM timeout"));

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-image-img-1")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-detect-run-img-1"));

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-error")).toBeInTheDocument();
    });
    expect(screen.getByText("VLM timeout")).toBeInTheDocument();
  });

  it("transitions to expired UX when a common mutation returns BATCH_EXPIRED", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "uploaded",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 100, height: 100 },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });
    mocks.detectImageBoxes.mockRejectedValue(
      new ApiError("Batch has expired", 409, "BATCH_EXPIRED"),
    );
    mocks.getBatch.mockResolvedValue({
      batch: makeBatch({ status: "expired" }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-image-img-1")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-detect-run-img-1"));

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-expired")).toBeInTheDocument();
    });
  });

  it("surfaces upload validation failures", async () => {
    mocks.getActiveBatch.mockRejectedValue(
      new ApiError("No active batch found", 404, "NOT_FOUND"),
    );
    mocks.createBatch.mockResolvedValue({ batch: makeBatch({ id: "batch-new" }) });
    mocks.uploadBatchImages.mockRejectedValue(new Error("Unsupported image type"));

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-create-batch")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-wizard-create-batch"));
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-upload-input")).toBeInTheDocument();
    });

    const file = new File(["image"], "test.bmp", { type: "image/bmp" });
    fireEvent.change(screen.getByTestId("bulk-wizard-upload-input"), {
      target: { files: [file] },
    });

    await waitFor(() => {
      expect(screen.getByTestId("bulk-upload-error")).toHaveTextContent(
        "Unsupported image type",
      );
    });
    expect(mocks.uploadBatchImages).toHaveBeenCalledWith("batch-new", [file]);
  });

  it("renders detection failure state with retry and manual box entry", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "detect-failed",
            order: 0,
            sourceImage: {
              bucket: "b",
              objectKey: "k",
              width: 100,
              height: 100,
              mediaUrl: "http://example.com/img.png",
            },
            boxes: [],
            detection: { failureMessage: "Vision model error" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-failure-img-1")).toHaveTextContent(
        "Vision model error",
      );
    });
    expect(screen.getByTestId("box-editor")).toBeInTheDocument();
    expect(screen.getByTestId("bulk-detect-run-img-1")).toBeInTheDocument();
  });

  it("renders a ready image with no boxes for manual box entry", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "ready",
            order: 0,
            sourceImage: {
              bucket: "b",
              objectKey: "k",
              width: 100,
              height: 100,
              mediaUrl: "http://example.com/img.png",
            },
            boxes: [],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("box-editor")).toBeInTheDocument();
    });
    expect(screen.getByTestId("bulk-detect-status-img-1")).toHaveTextContent(
      "Review boxes",
    );
  });

  it("persists subject override through the save API", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "ready",
            order: 0,
            sourceImage: {
              bucket: "b",
              objectKey: "k",
              width: 100,
              height: 100,
              mediaUrl: "http://example.com/img.png",
            },
            subject: "math",
            boxes: [{ boxId: "box-1", x: 10, y: 10, width: 20, height: 20 }],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });
    mocks.saveImageBoxes.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "ready",
            order: 0,
            sourceImage: {
              bucket: "b",
              objectKey: "k",
              width: 100,
              height: 100,
              mediaUrl: "http://example.com/img.png",
            },
            subject: "english",
            boxes: [{ boxId: "box-1", x: 10, y: 10, width: 20, height: 20 }],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-subject-img-1")).toHaveValue("math");
    });

    fireEvent.change(screen.getByTestId("bulk-detect-subject-img-1"), {
      target: { value: "english" },
    });

    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-save-img-1")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-detect-save-img-1"));

    await waitFor(() => {
      expect(mocks.saveImageBoxes).toHaveBeenCalledWith(
        "batch-1",
        "img-1",
        [{ boxId: "box-1", x: 10, y: 10, width: 20, height: 20 }],
        "english",
      );
    });
  });

  it("saves pending bounding-box edits via the s shortcut", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "ready",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 200, height: 100, mediaUrl: "http://example.com/img.png" },
            subject: "math",
            boxes: [{ boxId: "box-1", x: 10, y: 10, width: 20, height: 20 }],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });
    mocks.saveImageBoxes.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "ready",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 200, height: 100, mediaUrl: "http://example.com/img.png" },
            subject: "math",
            boxes: [],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-image-img-1")).toBeInTheDocument();
    });

    const editor = screen.getByTestId("box-editor");
    vi.spyOn(editor, "getBoundingClientRect").mockReturnValue({
      x: 0,
      y: 0,
      width: 200,
      height: 100,
      top: 0,
      left: 0,
      right: 200,
      bottom: 100,
      toJSON: () => "",
    });
    fireEvent.resize(window);

    fireEvent.mouseDown(editor, { clientX: 15, clientY: 15 });
    fireEvent.mouseUp(editor);
    fireEvent.click(screen.getByTestId("delete-box-box-1"));

    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-save-img-1")).toBeInTheDocument();
    });

    fireEvent.keyDown(window, { key: "s" });

    await waitFor(() => {
      expect(mocks.saveImageBoxes).toHaveBeenCalledWith("batch-1", "img-1", [], "math");
    });
  });

  it("saves all changed cards via a single s press", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "ready",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 200, height: 100, mediaUrl: "http://example.com/img.png" },
            subject: "math",
            boxes: [{ boxId: "box-1", x: 10, y: 10, width: 20, height: 20 }],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
          {
            imageId: "img-2",
            status: "ready",
            order: 1,
            sourceImage: { bucket: "b", objectKey: "k2", width: 200, height: 100, mediaUrl: "http://example.com/img2.png" },
            subject: "math",
            boxes: [{ boxId: "box-2", x: 30, y: 30, width: 40, height: 40 }],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });
    mocks.saveImageBoxes.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "ready",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 200, height: 100, mediaUrl: "http://example.com/img.png" },
            subject: "english",
            boxes: [{ boxId: "box-1", x: 10, y: 10, width: 20, height: 20 }],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
          {
            imageId: "img-2",
            status: "ready",
            order: 1,
            sourceImage: { bucket: "b", objectKey: "k2", width: 200, height: 100, mediaUrl: "http://example.com/img2.png" },
            subject: "english",
            boxes: [{ boxId: "box-2", x: 30, y: 30, width: 40, height: 40 }],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-image-img-1")).toBeInTheDocument();
      expect(screen.getByTestId("bulk-detect-image-img-2")).toBeInTheDocument();
    });

    fireEvent.change(screen.getByTestId("bulk-detect-subject-img-1"), {
      target: { value: "english" },
    });
    fireEvent.change(screen.getByTestId("bulk-detect-subject-img-2"), {
      target: { value: "english" },
    });

    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-save-img-1")).toBeInTheDocument();
      expect(screen.getByTestId("bulk-detect-save-img-2")).toBeInTheDocument();
    });

    fireEvent.keyDown(window, { key: "s" });

    await waitFor(() => {
      expect(mocks.saveImageBoxes).toHaveBeenCalledTimes(2);
    });
    expect(mocks.saveImageBoxes).toHaveBeenNthCalledWith(
      1,
      "batch-1",
      "img-1",
      [{ boxId: "box-1", x: 10, y: 10, width: 20, height: 20 }],
      "english",
    );
    expect(mocks.saveImageBoxes).toHaveBeenNthCalledWith(
      2,
      "batch-1",
      "img-2",
      [{ boxId: "box-2", x: 30, y: 30, width: 40, height: 40 }],
      "english",
    );
  });

  it("does not save when s is pressed with no pending changes", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "ready",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 200, height: 100, mediaUrl: "http://example.com/img.png" },
            subject: "math",
            boxes: [{ boxId: "box-1", x: 10, y: 10, width: 20, height: 20 }],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-image-img-1")).toBeInTheDocument();
    });

    await act(async () => {
      fireEvent.keyDown(window, { key: "s" });
    });
    expect(mocks.saveImageBoxes).not.toHaveBeenCalled();
  });

  it("ignores repeated and modified s key events; saves when the subject select is focused", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "ready",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 200, height: 100, mediaUrl: "http://example.com/img.png" },
            subject: "math",
            boxes: [{ boxId: "box-1", x: 10, y: 10, width: 20, height: 20 }],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-image-img-1")).toBeInTheDocument();
    });

    fireEvent.change(screen.getByTestId("bulk-detect-subject-img-1"), {
      target: { value: "english" },
    });
    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-save-img-1")).toBeInTheDocument();
    });

    await act(async () => {
      fireEvent.keyDown(window, { key: "s", repeat: true });
    });
    expect(mocks.saveImageBoxes).not.toHaveBeenCalled();

    await act(async () => {
      fireEvent.keyDown(window, { key: "s", ctrlKey: true });
    });
    expect(mocks.saveImageBoxes).not.toHaveBeenCalled();

    await act(async () => {
      fireEvent.keyDown(window, { key: "S" });
    });
    expect(mocks.saveImageBoxes).not.toHaveBeenCalled();

    // A focused subject select is not a typing target (#667): plain `s`
    // must trigger the save instead of being swallowed.
    await act(async () => {
      fireEvent.keyDown(screen.getByTestId("bulk-detect-subject-img-1"), { key: "s" });
    });
    await waitFor(() => {
      expect(mocks.saveImageBoxes).toHaveBeenCalledWith(
        "batch-1",
        "img-1",
        [expect.objectContaining({ boxId: "box-1" })],
        "english",
      );
    });
  });

  it("prevents a second save sequence while one is in progress", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "ready",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k", width: 200, height: 100, mediaUrl: "http://example.com/img.png" },
            subject: "math",
            boxes: [{ boxId: "box-1", x: 10, y: 10, width: 20, height: 20 }],
            detection: { model: "model" },
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });
    let resolveSave!: (value: BatchResponse) => void;
    mocks.saveImageBoxes.mockReturnValue(
      new Promise<BatchResponse>((resolve) => {
        resolveSave = resolve;
      }),
    );

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-image-img-1")).toBeInTheDocument();
    });

    fireEvent.change(screen.getByTestId("bulk-detect-subject-img-1"), {
      target: { value: "english" },
    });
    await waitFor(() => {
      expect(screen.getByTestId("bulk-detect-save-img-1")).toBeInTheDocument();
    });

    fireEvent.keyDown(window, { key: "s" });
    await waitFor(() => {
      expect(mocks.saveImageBoxes).toHaveBeenCalledTimes(1);
    });

    fireEvent.keyDown(window, { key: "s" });
    await act(async () => {});
    expect(mocks.saveImageBoxes).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveSave({
        batch: makeBatch({
          images: [
            {
              imageId: "img-1",
              status: "ready",
              order: 0,
              sourceImage: { bucket: "b", objectKey: "k", width: 200, height: 100, mediaUrl: "http://example.com/img.png" },
              subject: "english",
              boxes: [{ boxId: "box-1", x: 10, y: 10, width: 20, height: 20 }],
              detection: { model: "model" },
              createdAt: "2026-07-03T00:00:00Z",
              updatedAt: "2026-07-03T00:00:00Z",
            },
          ],
        }),
      });
    });
    await waitFor(() => {
      expect(mocks.saveImageBoxes).toHaveBeenCalledTimes(1);
    });
  });

  it("keeps ready items in review until the user continues to submit", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "committed",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k" },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
        items: [
          {
            itemId: "item-1",
            imageId: "img-1",
            batchId: "batch-1",
            status: "ready",
            order: 0,
            draft: {
              text: "What is 2+2?",
              problemType: "short-answer",
              correctAnswer: "4",
            },
            extraction: {},
            retryCount: 0,
            submit: {},
            origin: {},
            contentRevision: 0,
            variation: null,
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-review-step")).toBeInTheDocument();
    });
    expect(screen.getByTestId("bulk-review-continue")).not.toBeDisabled();

    fireEvent.click(screen.getByTestId("bulk-review-continue"));

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-submit-step")).toBeInTheDocument();
    });
    expect(screen.getByTestId("bulk-submit-button")).not.toBeDisabled();

    fireEvent.click(screen.getByTestId("bulk-submit-back-review"));

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-review-step")).toBeInTheDocument();
    });
  });

  it("submits the batch and refreshes to show results", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "committed",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k" },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
        items: [
          {
            itemId: "item-1",
            imageId: "img-1",
            batchId: "batch-1",
            status: "ready",
            order: 0,
            draft: {
              text: "What is 2+2?",
              problemType: "short-answer",
              correctAnswer: "4",
            },
            extraction: {},
            retryCount: 0,
            submit: {},
            origin: {},
            contentRevision: 0,
            variation: null,
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });
    mocks.submitBatch.mockResolvedValue({
      submitSummary: {
        batchId: "batch-1",
        status: "completed",
        items: [
          {
            itemId: "item-1",
            status: "submitted",
            submittedProblemId: "problem-1",
            failureCode: null,
            failureMessage: null,
          },
        ],
      },
    });
    mocks.getBatch.mockResolvedValue({
      batch: makeBatch({
        status: "completed",
        ingestionMode: "original",
        images: [
          {
            imageId: "img-1",
            status: "committed",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k" },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
        items: [
          {
            itemId: "item-1",
            imageId: "img-1",
            batchId: "batch-1",
            status: "submitted",
            order: 0,
            draft: {
              text: "What is 2+2?",
              problemType: "short-answer",
              correctAnswer: "4",
            },
            extraction: {},
            retryCount: 0,
            submit: { submittedProblemId: "problem-1" },
            origin: {},
            contentRevision: 0,
            variation: null,
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-review-step")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByTestId("bulk-review-continue"));
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-submit-step")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-submit-button"));

    await waitFor(() => {
      expect(mocks.submitBatch).toHaveBeenCalledWith("batch-1");
    });
    await waitFor(() => {
      expect(mocks.getBatch).toHaveBeenCalledWith("batch-1");
    });
  });

  it("stays on submit step when submission has partial failures", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "committed",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k" },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
        items: [
          {
            itemId: "item-1",
            imageId: "img-1",
            batchId: "batch-1",
            status: "ready",
            order: 0,
            draft: {
              text: "What is 2+2?",
              problemType: "short-answer",
              correctAnswer: "4",
            },
            extraction: {},
            retryCount: 0,
            submit: {},
            origin: {},
            contentRevision: 0,
            variation: null,
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
          {
            itemId: "item-2",
            imageId: "img-1",
            batchId: "batch-1",
            status: "ready",
            order: 1,
            draft: {
              text: "What is 3+3?",
              problemType: "short-answer",
              correctAnswer: "6",
            },
            extraction: {},
            retryCount: 0,
            submit: {},
            origin: {},
            contentRevision: 0,
            variation: null,
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });
    mocks.submitBatch.mockResolvedValue({
      submitSummary: {
        batchId: "batch-1",
        status: "active",
        items: [
          {
            itemId: "item-1",
            status: "submitted",
            submittedProblemId: "problem-1",
            failureCode: null,
            failureMessage: null,
          },
          {
            itemId: "item-2",
            status: "submit-failed",
            submittedProblemId: null,
            failureCode: "VALIDATION_ERROR",
            failureMessage: "Invalid draft",
          },
        ],
      },
    });
    mocks.getBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          {
            imageId: "img-1",
            status: "committed",
            order: 0,
            sourceImage: { bucket: "b", objectKey: "k" },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
        items: [
          {
            itemId: "item-1",
            imageId: "img-1",
            batchId: "batch-1",
            status: "submitted",
            order: 0,
            draft: {
              text: "What is 2+2?",
              problemType: "short-answer",
              correctAnswer: "4",
            },
            extraction: {},
            retryCount: 0,
            submit: { submittedProblemId: "problem-1" },
            origin: {},
            contentRevision: 0,
            variation: null,
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
          {
            itemId: "item-2",
            imageId: "img-1",
            batchId: "batch-1",
            status: "submit-failed",
            order: 1,
            draft: {
              text: "What is 3+3?",
              problemType: "short-answer",
              correctAnswer: "6",
            },
            extraction: {},
            retryCount: 0,
            submit: { failureMessage: "Invalid draft" },
            origin: {},
            contentRevision: 0,
            variation: null,
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-review-step")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByTestId("bulk-review-continue"));
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-submit-step")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-submit-button"));

    await waitFor(() => {
      expect(screen.getByTestId("bulk-submit-summary")).toBeInTheDocument();
    });
    expect(
      screen.getByTestId("bulk-submit-retry-item-2"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("bulk-submit-delete-item-2"),
    ).toBeInTheDocument();
  });

  it("refreshes submit results when graphDsl validation rejects the batch", async () => {
    const initialItems = [
      readyItem({ itemId: "item-1" }),
      readyItem({
        itemId: "item-2",
        order: 1,
        draft: {
          text: "What is 3+3?",
          problemType: "short-answer",
          correctAnswer: "6",
        },
      }),
    ];
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({ images: [committedImage()], items: initialItems }),
    });
    mocks.submitBatch.mockRejectedValue(
      new ApiError("disallowed element type 'rectangle'", 400, "GRAPH_DSL_INVALID"),
    );
    mocks.getBatch.mockResolvedValue({
      batch: makeBatch({
        images: [committedImage()],
        items: [
          readyItem({
            itemId: "item-1",
            status: "submit-failed",
            submit: {
              failureCode: "GRAPH_DSL_INVALID",
              failureMessage: "disallowed element type 'rectangle'",
            },
          }),
          readyItem({
            itemId: "item-2",
            order: 1,
            draft: {
              text: "What is 3+3?",
              problemType: "short-answer",
              correctAnswer: "6",
            },
          }),
        ],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-review-step")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByTestId("bulk-review-continue"));
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-submit-step")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-submit-button"));

    await waitFor(() => {
      expect(mocks.getBatch).toHaveBeenCalledWith("batch-1");
    });
    expect(screen.queryByTestId("bulk-submit-error")).not.toBeInTheDocument();
    expect(screen.getByTestId("bulk-submit-retry-item-1")).toBeInTheDocument();
    expect(
      screen.getByTestId("bulk-submit-item-failure-item-1"),
    ).toHaveTextContent("rectangle");
  });

  it("resumes an unexpired batch at the review step via initialBatchId", async () => {
    mocks.getBatch.mockResolvedValue({
      batch: makeBatch({
        id: "batch-resume",
        images: [committedImage()],
        items: [queuedItem()],
      }),
    });
    mocks.startBatchExtraction.mockResolvedValue({
      batch: makeBatch({
        id: "batch-resume",
        images: [committedImage()],
        items: [queuedItem()],
      }),
    });

    render(<BulkIngestionWizard initialBatchId="batch-resume" />);

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-review-step")).toBeInTheDocument();
    });
    expect(mocks.getBatch).toHaveBeenCalledWith("batch-resume");
  });

  it("restores a server-backed ready batch at the review step", async () => {
    mocks.getBatch.mockResolvedValue({
      batch: makeBatch({
        id: "batch-resume",
        images: [committedImage()],
        items: [readyItem()],
      }),
    });

    render(<BulkIngestionWizard initialBatchId="batch-resume" />);

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-review-step")).toBeInTheDocument();
    });
  });

  it("enters review when deleted images accompany a committed image and a queued item", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          deletedImage({ imageId: "img-1" }),
          deletedImage({ imageId: "img-2" }),
          deletedImage({ imageId: "img-3" }),
          committedImage({ imageId: "img-4" }),
        ],
        items: [queuedItem({ imageId: "img-4" })],
      }),
    });
    mocks.startBatchExtraction.mockResolvedValue({
      batch: makeBatch({
        images: [
          deletedImage({ imageId: "img-1" }),
          deletedImage({ imageId: "img-2" }),
          deletedImage({ imageId: "img-3" }),
          committedImage({ imageId: "img-4" }),
        ],
        items: [queuedItem({ imageId: "img-4" })],
      }),
    });

    render(<BulkIngestionWizard />);

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-review-step")).toBeInTheDocument();
    });
  });

  it("does not return to detect after a detail refresh that includes deleted images", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          deletedImage({ imageId: "img-1" }),
          deletedImage({ imageId: "img-2" }),
          deletedImage({ imageId: "img-3" }),
          committedImage({ imageId: "img-4" }),
        ],
        items: [queuedItem({ imageId: "img-4" })],
      }),
    });
    mocks.startBatchExtraction.mockResolvedValue({
      batch: makeBatch({
        images: [
          deletedImage({ imageId: "img-1" }),
          deletedImage({ imageId: "img-2" }),
          deletedImage({ imageId: "img-3" }),
          committedImage({ imageId: "img-4" }),
        ],
        items: [queuedItem({ imageId: "img-4" })],
      }),
    });
    mocks.getBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          deletedImage({ imageId: "img-1" }),
          deletedImage({ imageId: "img-2" }),
          deletedImage({ imageId: "img-3" }),
          committedImage({ imageId: "img-4" }),
        ],
        items: [queuedItem({ imageId: "img-4" })],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-review-step")).toBeInTheDocument();
    });
    expect(mocks.startBatchExtraction).toHaveBeenCalledTimes(1);

    // detail refresh via getBatch returns deleted images; stage must stay in review
    await waitFor(() => {
      expect(mocks.getBatch).toHaveBeenCalledWith("batch-1");
    });
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-review-step")).toBeInTheDocument();
    });
    expect(screen.queryByTestId("bulk-wizard-detect-step")).not.toBeInTheDocument();
  });

  it("still requires detect when a non-deleted uncommitted image is present alongside deleted images", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          deletedImage({ imageId: "img-1" }),
          {
            imageId: "img-2",
            status: "uploaded",
            order: 1,
            sourceImage: { bucket: "b", objectKey: "k" },
            boxes: [],
            detection: {},
            createdAt: "2026-07-03T00:00:00Z",
            updatedAt: "2026-07-03T00:00:00Z",
          },
        ],
      }),
    });

    render(<BulkIngestionWizard />);

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-detect-step")).toBeInTheDocument();
    });
  });

  it("keeps review-to-submit preservation intact when deleted images are present", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [
          deletedImage({ imageId: "img-1" }),
          committedImage({ imageId: "img-2" }),
        ],
        items: [readyItem({ imageId: "img-2" })],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-review-step")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-review-continue"));

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-submit-step")).toBeInTheDocument();
    });
    expect(screen.queryByTestId("bulk-wizard-detect-step")).not.toBeInTheDocument();
  });

  it("transitions to expired UX when a review poll returns BATCH_EXPIRED", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [committedImage()],
        items: [queuedItem()],
      }),
    });
    mocks.startBatchExtraction.mockResolvedValue({
      batch: makeBatch({
        images: [committedImage()],
        items: [queuedItem()],
      }),
    });
    let getBatchCalls = 0;
    mocks.getBatch.mockImplementation(() => {
      getBatchCalls++;
      if (getBatchCalls === 1) {
        return Promise.reject(
          new ApiError("Batch has expired", 409, "BATCH_EXPIRED"),
        );
      }
      return Promise.resolve({ batch: makeBatch({ status: "expired" }) });
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-review-step")).toBeInTheDocument();
    });

    await act(async () => {
      vi.advanceTimersByTime(2500);
    });

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-expired")).toBeInTheDocument();
    });
    expect(screen.getByText(/has expired/i)).toBeInTheDocument();

    vi.useRealTimers();
  });

  it("transitions to expired UX when a submit-step poll returns BATCH_EXPIRED", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [committedImage()],
        items: [readyItem()],
      }),
    });
    let getBatchCalls = 0;
    mocks.getBatch.mockImplementation(() => {
      getBatchCalls++;
      if (getBatchCalls === 1) {
        return Promise.reject(
          new ApiError("Batch has expired", 409, "BATCH_EXPIRED"),
        );
      }
      return Promise.resolve({ batch: makeBatch({ status: "expired" }) });
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-review-step")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByTestId("bulk-review-continue"));
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-submit-step")).toBeInTheDocument();
    });

    await act(async () => {
      vi.advanceTimersByTime(2500);
    });

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-expired")).toBeInTheDocument();
    });

    vi.useRealTimers();
  });

  it("transitions to expired UX when a mutation returns BATCH_EXPIRED", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        images: [committedImage()],
        items: [readyItem()],
      }),
    });
    mocks.submitBatch.mockRejectedValue(
      new ApiError("Batch has expired", 409, "BATCH_EXPIRED"),
    );
    mocks.getBatch.mockResolvedValue({
      batch: makeBatch({ status: "expired" }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-review-step")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByTestId("bulk-review-continue"));
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-submit-step")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-submit-button"));

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-expired")).toBeInTheDocument();
    });
  });

  it("renders completed batch state with summary and start-new-batch control", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        status: "completed",
        ingestionMode: "original",
        images: [committedImage()],
        items: [submittedItem()],
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-complete")).toBeInTheDocument();
    });
    expect(screen.getByText(/Batch completed/i)).toBeInTheDocument();
    expect(
      screen.getByTestId("bulk-wizard-complete-count"),
    ).toHaveTextContent("1 problem(s) created");
    expect(
      screen.getByTestId("bulk-wizard-start-new"),
    ).toBeInTheDocument();
  });

  it("calls onComplete when the finish button is clicked", async () => {
    const onComplete = vi.fn();
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        status: "completed",
        ingestionMode: "original",
        images: [committedImage()],
        items: [submittedItem()],
      }),
    });

    render(<BulkIngestionWizard onComplete={onComplete} />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-complete")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-wizard-finish"));
    expect(onComplete).toHaveBeenCalledTimes(1);
  });

  it("returns to a fresh upload step with mode selection when starting a new batch", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        status: "completed",
        ingestionMode: "original",
        images: [committedImage()],
        items: [submittedItem()],
      }),
    });
    mocks.createBatch.mockResolvedValue({
      batch: makeBatch({ id: "batch-new", status: "active" }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-complete")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-wizard-start-new"));

    // Mode selection is shown again before the next batch is created.
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-mode-original")).toBeInTheDocument();
    });
    const original = screen.getByTestId(
      "bulk-wizard-mode-original",
    ) as HTMLInputElement;
    expect(original.checked).toBe(true);
    expect(mocks.createBatch).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId("bulk-wizard-create-batch"));
    await waitFor(() => {
      expect(mocks.createBatch).toHaveBeenCalledTimes(1);
      expect(mocks.createBatch).toHaveBeenCalledWith("original");
    });
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-upload-input")).toBeInTheDocument();
    });
  });

  it("abandons an active batch on the backend when starting a new batch", async () => {
    // Active batch whose items are all done: deriveStep says "complete"
    // while MongoDB still says active (#726).
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        status: "active",
        ingestionMode: "original",
        images: [committedImage()],
        items: [submittedItem()],
      }),
    });
    mocks.abandonBatch.mockResolvedValue({
      batch: makeBatch({ status: "expired" }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-complete")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-wizard-start-new"));

    await waitFor(() => {
      expect(mocks.abandonBatch).toHaveBeenCalledTimes(1);
      expect(mocks.abandonBatch).toHaveBeenCalledWith("batch-1");
    });
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-mode-original")).toBeInTheDocument();
    });
  });

  it("keeps the retry control and surfaces the error when abandoning fails", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        status: "active",
        ingestionMode: "original",
        images: [committedImage()],
        items: [submittedItem()],
      }),
    });
    mocks.abandonBatch
      .mockRejectedValueOnce(new ApiError("close failed", 500, "INTERNAL_ERROR"))
      .mockResolvedValueOnce({ batch: makeBatch({ status: "expired" }) });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-complete")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("bulk-wizard-start-new"));

    // The close error appears beside the button; the completion view and its
    // retry control stay available (a global error would replace the view).
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-close-error")).toHaveTextContent(
        "close failed",
      );
    });
    expect(screen.getByTestId("bulk-wizard-complete")).toBeInTheDocument();
    const retry = screen.getByTestId(
      "bulk-wizard-start-new",
    ) as HTMLButtonElement;
    expect(retry.disabled).toBe(false);

    // Retrying succeeds without leaving the page.
    fireEvent.click(retry);
    await waitFor(() => {
      expect(mocks.abandonBatch).toHaveBeenCalledTimes(2);
    });
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-mode-original")).toBeInTheDocument();
    });
    expect(mocks.createBatch).not.toHaveBeenCalled();
  });

  it("sends a single abandon request while a close is pending", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        status: "active",
        ingestionMode: "original",
        images: [committedImage()],
        items: [submittedItem()],
      }),
    });
    mocks.abandonBatch.mockImplementation(
      () => new Promise(() => {}), // never resolves: the request stays pending
    );

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-complete")).toBeInTheDocument();
    });

    const startNew = screen.getByTestId(
      "bulk-wizard-start-new",
    ) as HTMLButtonElement;
    fireEvent.click(startNew);
    fireEvent.click(startNew);

    await waitFor(() => {
      expect(mocks.abandonBatch).toHaveBeenCalledTimes(1);
    });
    expect(startNew.disabled).toBe(true);
    expect(screen.queryByTestId("bulk-wizard-mode-original")).not.toBeInTheDocument();
  });

  it("skips abandoning when the batch is already closed", async () => {
    mocks.getActiveBatch.mockResolvedValue({
      batch: makeBatch({
        status: "expired",
      }),
    });

    render(<BulkIngestionWizard />);
    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-expired")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Start a new batch" }));

    await waitFor(() => {
      expect(screen.getByTestId("bulk-wizard-mode-original")).toBeInTheDocument();
    });
    expect(mocks.abandonBatch).not.toHaveBeenCalled();
  });
});
