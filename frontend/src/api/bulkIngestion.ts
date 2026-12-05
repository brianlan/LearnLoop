import { api } from "./client";
import type {
  BatchResponse,
  BulkDraft,
  BulkImageBox,
  EditVariationCandidateRequest,
  GenerateVariationRequest,
  IngestionMode,
  SubmitSummaryResponse,
} from "@/types/bulkIngestion";

export async function createBatch(
  ingestionMode: IngestionMode = "original",
): Promise<BatchResponse> {
  return api.post<BatchResponse>("/ingestion-batches", { ingestionMode });
}

export async function getActiveBatch(): Promise<BatchResponse> {
  return api.get<BatchResponse>("/ingestion-batches/active");
}

// Explicitly close the current batch so "Start a new batch" never leaves an
// orphaned active batch behind (#726).
export async function abandonBatch(batchId: string): Promise<BatchResponse> {
  return api.post<BatchResponse>(
    `/ingestion-batches/${batchId}/abandon`,
    undefined,
  );
}

export async function getBatch(batchId: string): Promise<BatchResponse> {
  return api.get<BatchResponse>(`/ingestion-batches/${batchId}`);
}

export async function uploadBatchImages(
  batchId: string,
  images: File[],
): Promise<BatchResponse> {
  const formData = new FormData();
  for (const image of images) {
    formData.append("images", image);
  }
  return api.postFormData<BatchResponse>(
    `/ingestion-batches/${batchId}/images`,
    formData,
  );
}

export async function detectImageBoxes(
  batchId: string,
  imageId: string,
): Promise<BatchResponse> {
  return api.post<BatchResponse>(
    `/ingestion-batches/${batchId}/images/${imageId}/detect`,
    undefined,
  );
}

export async function saveImageBoxes(
  batchId: string,
  imageId: string,
  boxes: BulkImageBox[],
  subject?: string | null,
): Promise<BatchResponse> {
  return api.patch<BatchResponse>(
    `/ingestion-batches/${batchId}/images/${imageId}`,
    { boxes, subject },
  );
}

export async function commitImage(
  batchId: string,
  imageId: string,
): Promise<BatchResponse> {
  return api.post<BatchResponse>(
    `/ingestion-batches/${batchId}/images/${imageId}/commit`,
    undefined,
  );
}

export async function deleteImage(
  batchId: string,
  imageId: string,
): Promise<BatchResponse> {
  return api.delete<BatchResponse>(
    `/ingestion-batches/${batchId}/images/${imageId}`,
  );
}

export async function startBatchExtraction(
  batchId: string,
): Promise<{ batchId: string; status: string }> {
  return api.post<{ batchId: string; status: string }>(
    `/ingestion-batches/${batchId}/extract`,
    undefined,
  );
}

export async function updateItemDraft(
  batchId: string,
  itemId: string,
  draft: Partial<BulkDraft>,
  expectedRevision?: number,
): Promise<BatchResponse> {
  return api.patch<BatchResponse>(
    `/ingestion-batches/${batchId}/items/${itemId}`,
    expectedRevision === undefined ? draft : { ...draft, expectedRevision },
  );
}

export async function retryItem(
  batchId: string,
  itemId: string,
): Promise<BatchResponse> {
  return api.post<BatchResponse>(
    `/ingestion-batches/${batchId}/items/${itemId}/retry`,
    undefined,
  );
}

export async function deleteBatchItem(
  batchId: string,
  itemId: string,
): Promise<BatchResponse> {
  return api.delete<BatchResponse>(
    `/ingestion-batches/${batchId}/items/${itemId}`,
  );
}

export async function undoDeleteBatchItem(
  batchId: string,
  itemId: string,
): Promise<BatchResponse> {
  return api.post<BatchResponse>(
    `/ingestion-batches/${batchId}/items/${itemId}/undo-delete`,
    undefined,
  );
}

export async function submitBatch(
  batchId: string,
): Promise<SubmitSummaryResponse> {
  return api.post<SubmitSummaryResponse>(
    `/ingestion-batches/${batchId}/submit`,
    undefined,
  );
}

export async function generateVariation(
  batchId: string,
  itemId: string,
  request: GenerateVariationRequest,
): Promise<BatchResponse> {
  return api.post<BatchResponse>(
    `/ingestion-batches/${batchId}/items/${itemId}/variation/generate`,
    request,
  );
}

export async function editVariationCandidate(
  batchId: string,
  itemId: string,
  request: EditVariationCandidateRequest,
): Promise<BatchResponse> {
  return api.patch<BatchResponse>(
    `/ingestion-batches/${batchId}/items/${itemId}/variation/candidate`,
    request,
  );
}

export async function revalidateVariation(
  batchId: string,
  itemId: string,
  expectedRevision: number,
): Promise<BatchResponse> {
  return api.post<BatchResponse>(
    `/ingestion-batches/${batchId}/items/${itemId}/variation/revalidate`,
    { expectedRevision },
  );
}

// Keep-validation attestation (#648): restore READY from needs-validation
// by explicitly accepting the stale PASS report instead of revalidating.
export async function attestVariation(
  batchId: string,
  itemId: string,
  expectedRevision: number,
): Promise<BatchResponse> {
  return api.post<BatchResponse>(
    `/ingestion-batches/${batchId}/items/${itemId}/variation/attest`,
    { expectedRevision },
  );
}
