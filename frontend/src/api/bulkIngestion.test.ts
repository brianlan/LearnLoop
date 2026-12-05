import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import {
  abandonBatch,
  commitImage,
  createBatch,
  deleteBatchItem,
  deleteImage,
  detectImageBoxes,
  editVariationCandidate,
  generateVariation,
  getActiveBatch,
  getBatch,
  revalidateVariation,
  attestVariation,
  retryItem,
  saveImageBoxes,
  startBatchExtraction,
  submitBatch,
  undoDeleteBatchItem,
  updateItemDraft,
  uploadBatchImages,
} from "./bulkIngestion";
import type { BatchResponse } from "@/types/bulkIngestion";

function makeBatchResponse(id = "batch-1"): BatchResponse {
  return {
    batch: {
      id,
      userId: "user-1",
      status: "active",
      ingestionMode: "original",
      images: [],
      items: [],
      createdAt: "2026-07-03T00:00:00Z",
      updatedAt: "2026-07-03T00:00:00Z",
      expiresAt: "2026-07-04T00:00:00Z",
    },
  };
}

describe("bulk ingestion API client", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  describe("createBatch", () => {
    it("creates an Original batch by default with the ingestionMode payload", async () => {
      const response = makeBatchResponse("batch-new");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const result = await createBatch();

      expect(mockFetch).toHaveBeenCalledTimes(1);
      expect(mockFetch).toHaveBeenCalledWith("/api/v1/ingestion-batches", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ ingestionMode: "original" }),
      });
      expect(result).toEqual(response);
    });

    it("sends the selected variant mode on batch creation", async () => {
      const response = makeBatchResponse("batch-variant");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      await createBatch("transfer-variant");

      expect(mockFetch).toHaveBeenCalledWith("/api/v1/ingestion-batches", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ ingestionMode: "transfer-variant" }),
      });
    });
  });

  describe("getActiveBatch", () => {
    it("fetches the active batch", async () => {
      const response = makeBatchResponse();
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const result = await getActiveBatch();

      expect(mockFetch).toHaveBeenCalledTimes(1);
      expect(mockFetch).toHaveBeenCalledWith("/api/v1/ingestion-batches/active", {
        credentials: "include",
      });
      expect(result).toEqual(response);
    });
  });

  describe("abandonBatch", () => {
    it("posts to the abandon endpoint", async () => {
      const response = makeBatchResponse("batch-2");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const result = await abandonBatch("batch-2");

      expect(mockFetch).toHaveBeenCalledTimes(1);
      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-2/abandon",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: undefined,
        },
      );
      expect(result).toEqual(response);
    });
  });

  describe("getBatch", () => {
    it("fetches a batch by id", async () => {
      const response = makeBatchResponse("batch-2");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const result = await getBatch("batch-2");

      expect(mockFetch).toHaveBeenCalledTimes(1);
      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-2",
        { credentials: "include" },
      );
      expect(result).toEqual(response);
    });
  });

  describe("uploadBatchImages", () => {
    it("uploads images as multipart/form-data", async () => {
      const response = makeBatchResponse("batch-1");
      let capturedBody: FormData | undefined;
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const files = [
        new File(["image1"], "a.png", { type: "image/png" }),
        new File(["image2"], "b.jpg", { type: "image/jpeg" }),
      ];

      await uploadBatchImages("batch-1", files);

      expect(mockFetch).toHaveBeenCalledTimes(1);
      const callArgs = mockFetch.mock.calls[0] as [string, RequestInit];
      expect(callArgs[0]).toBe("/api/v1/ingestion-batches/batch-1/images");
      expect(callArgs[1].method).toBe("POST");
      expect(callArgs[1].credentials).toBe("include");
      capturedBody = callArgs[1].body as FormData;
      expect(capturedBody.getAll("images")).toHaveLength(2);
    });

    it("sends PDF files through the same multipart upload path", async () => {
      const response = makeBatchResponse("batch-1");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const files = [
        new File(["pdf-bytes"], "doc.pdf", { type: "application/pdf" }),
      ];

      await uploadBatchImages("batch-1", files);

      const callArgs = mockFetch.mock.calls[0] as [string, RequestInit];
      const body = callArgs[1].body as FormData;
      const uploaded = body.getAll("images");
      expect(uploaded).toHaveLength(1);
      expect((uploaded[0] as File).name).toBe("doc.pdf");
      expect((uploaded[0] as File).type).toBe("application/pdf");
    });
  });

  describe("detectImageBoxes", () => {
    it("posts to the detect endpoint", async () => {
      const response = makeBatchResponse("batch-1");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const result = await detectImageBoxes("batch-1", "img-1");

      expect(mockFetch).toHaveBeenCalledTimes(1);
      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-1/images/img-1/detect",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: undefined,
        },
      );
      expect(result).toEqual(response);
    });
  });

  describe("saveImageBoxes", () => {
    it("patches boxes and subject", async () => {
      const response = makeBatchResponse("batch-1");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const boxes = [{ boxId: "box-1", x: 0, y: 0, width: 10, height: 10 }];
      const result = await saveImageBoxes("batch-1", "img-1", boxes, "math");

      expect(mockFetch).toHaveBeenCalledTimes(1);
      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-1/images/img-1",
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: JSON.stringify({ boxes, subject: "math" }),
        },
      );
      expect(result).toEqual(response);
    });
  });

  describe("commitImage", () => {
    it("posts to the commit endpoint", async () => {
      const response = makeBatchResponse("batch-1");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const result = await commitImage("batch-1", "img-1");

      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-1/images/img-1/commit",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: undefined,
        },
      );
      expect(result).toEqual(response);
    });
  });

  describe("deleteImage", () => {
    it("deletes the image", async () => {
      const response = makeBatchResponse("batch-1");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const result = await deleteImage("batch-1", "img-1");

      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-1/images/img-1",
        {
          method: "DELETE",
          credentials: "include",
        },
      );
      expect(result).toEqual(response);
    });
  });

  describe("startBatchExtraction", () => {
    it("posts to the extract endpoint", async () => {
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve({ batchId: "batch-1", status: "extracting" }),
      });
      vi.stubGlobal("fetch", mockFetch);

      const result = await startBatchExtraction("batch-1");

      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-1/extract",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: undefined,
        },
      );
      expect(result).toEqual({ batchId: "batch-1", status: "extracting" });
    });
  });

  describe("updateItemDraft", () => {
    it("patches item draft fields", async () => {
      const response = makeBatchResponse("batch-1");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const draft = { text: "updated", correctAnswer: "5" };
      const result = await updateItemDraft("batch-1", "item-1", draft);

      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-1/items/item-1",
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: JSON.stringify(draft),
        },
      );
      expect(result).toEqual(response);
    });

    it("includes expectedRevision for variant-batch edits", async () => {
      const response = makeBatchResponse("batch-1");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      await updateItemDraft("batch-1", "item-1", { text: "updated" }, 4);

      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-1/items/item-1",
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: JSON.stringify({ text: "updated", expectedRevision: 4 }),
        },
      );
    });
  });

  describe("retryItem", () => {
    it("posts to the item retry endpoint", async () => {
      const response = makeBatchResponse("batch-1");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const result = await retryItem("batch-1", "item-1");

      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-1/items/item-1/retry",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: undefined,
        },
      );
      expect(result).toEqual(response);
    });
  });

  describe("deleteBatchItem", () => {
    it("deletes the item", async () => {
      const response = makeBatchResponse("batch-1");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const result = await deleteBatchItem("batch-1", "item-1");

      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-1/items/item-1",
        {
          method: "DELETE",
          credentials: "include",
        },
      );
      expect(result).toEqual(response);
    });
  });

  describe("undoDeleteBatchItem", () => {
    it("posts to the undo-delete endpoint", async () => {
      const response = makeBatchResponse("batch-1");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const result = await undoDeleteBatchItem("batch-1", "item-1");

      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-1/items/item-1/undo-delete",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: undefined,
        },
      );
      expect(result).toEqual(response);
    });
  });

  describe("submitBatch", () => {
    it("posts to the submit endpoint", async () => {
      const response = {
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
      };
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const result = await submitBatch("batch-1");

      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-1/submit",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: undefined,
        },
      );
      expect(result).toEqual(response);
    });
  });

  describe("generateVariation", () => {
    it("posts the confirmed source with expectedRevision to the generate endpoint", async () => {
      const response = makeBatchResponse("batch-1");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const request = {
        expectedRevision: 3,
        original: {
          text: "What is 3+3?",
          problemType: "short-answer",
          correctAnswer: "6",
          graphDsl: null,
          subject: "math",
        },
      };
      const result = await generateVariation("batch-1", "item-1", request);

      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-1/items/item-1/variation/generate",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: JSON.stringify(request),
        },
      );
      expect(result).toEqual(response);
    });
  });

  describe("editVariationCandidate", () => {
    it("patches the candidate with expectedRevision", async () => {
      const response = makeBatchResponse("batch-1");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const request = {
        expectedRevision: 5,
        text: "Edited candidate text",
        tags: ["algebra"],
      };
      const result = await editVariationCandidate("batch-1", "item-1", request);

      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-1/items/item-1/variation/candidate",
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: JSON.stringify(request),
        },
      );
      expect(result).toEqual(response);
    });
  });

  describe("revalidateVariation", () => {
    it("posts expectedRevision to the revalidate endpoint", async () => {
      const response = makeBatchResponse("batch-1");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const result = await revalidateVariation("batch-1", "item-1", 7);

      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-1/items/item-1/variation/revalidate",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: JSON.stringify({ expectedRevision: 7 }),
        },
      );
      expect(result).toEqual(response);
    });
  });

  describe("attestVariation", () => {
    it("posts expectedRevision to the attest endpoint", async () => {
      const response = makeBatchResponse("batch-1");
      const mockFetch = vi.fn().mockResolvedValue({
        ok: true,
        json: () => Promise.resolve(response),
      });
      vi.stubGlobal("fetch", mockFetch);

      const result = await attestVariation("batch-1", "item-1", 7);

      expect(mockFetch).toHaveBeenCalledWith(
        "/api/v1/ingestion-batches/batch-1/items/item-1/variation/attest",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: JSON.stringify({ expectedRevision: 7 }),
        },
      );
      expect(result).toEqual(response);
    });
  });
});
