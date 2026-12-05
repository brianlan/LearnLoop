import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError } from "@/api/client";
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
  retryItem,
  revalidateVariation,
  attestVariation,
  saveImageBoxes,
  startBatchExtraction,
  submitBatch,
  undoDeleteBatchItem,
  updateItemDraft,
  uploadBatchImages,
} from "@/api/bulkIngestion";
import type {
  BulkBatch,
  BulkDraft,
  BulkImageBox,
  BulkWizardStep,
  IngestionMode,
  VariationOriginalPayload,
} from "@/types/bulkIngestion";
import { expandBoxWithMargins } from "@/utils/boxGeometry";
import { BulkUploadStep } from "./BulkUploadStep";
import { BulkDetectStep } from "./BulkDetectStep";
import { BulkReviewStep } from "./BulkReviewStep";
import { BulkSubmitStep } from "./BulkSubmitStep";
import type { EditTarget } from "./BulkReviewStep.editing";

export type { BulkWizardStep };

const BATCH_EXPIRED_STATUS = 409;
const BATCH_EXPIRED_CODE = "BATCH_EXPIRED";
const GRAPH_DSL_INVALID_STATUS = 400;
const GRAPH_DSL_INVALID_CODE = "GRAPH_DSL_INVALID";

function isBatchExpiredError(err: unknown): err is ApiError {
  return (
    err instanceof ApiError &&
    err.status === BATCH_EXPIRED_STATUS &&
    err.code === BATCH_EXPIRED_CODE
  );
}

function isGraphDslInvalidError(err: unknown): err is ApiError {
  return (
    err instanceof ApiError &&
    err.status === GRAPH_DSL_INVALID_STATUS &&
    err.code === GRAPH_DSL_INVALID_CODE
  );
}

const SUBMISSION_IN_PROGRESS_STATUS = 409;
const SUBMISSION_IN_PROGRESS_CODE = "SUBMISSION_IN_PROGRESS";

function isSubmissionInProgressError(err: unknown): err is ApiError {
  return (
    err instanceof ApiError &&
    err.status === SUBMISSION_IN_PROGRESS_STATUS &&
    err.code === SUBMISSION_IN_PROGRESS_CODE
  );
}

interface BulkIngestionWizardProps {
  initialBatchId?: string;
  onComplete?: () => void;
  onCancel?: () => void;
  tagSuggestions?: string[];
}

function deriveStep(batch: BulkBatch): BulkWizardStep {
  if (batch.status === "expired") {
    return "complete";
  }
  if (batch.status !== "active") {
    return "complete";
  }
  if (batch.images.length === 0) {
    return "upload";
  }
  if (hasPendingImages(batch)) {
    return "detect";
  }
  if (
    batch.items.some(
      (item) =>
        item.status === "queued" ||
        item.status === "extracting" ||
        item.status === "failed" ||
        item.status === "ready",
    )
  ) {
    return "review";
  }
  if (
    batch.items.some(
      (item) => item.status === "submit-failed",
    )
  ) {
    return "submit";
  }
  return "complete";
}

function hasPendingImages(batch: BulkBatch): boolean {
  return batch.images.some(
    (image) => image.status !== "committed" && image.status !== "deleted",
  );
}

function canPreserveSubmitStep(batch: BulkBatch): boolean {
  if (batch.status !== "active") return false;
  if (hasPendingImages(batch)) return false;
  return batch.items.some(
    (item) =>
      item.status === "ready" ||
      item.status === "submit-failed" ||
      item.status === "submitted",
  );
}

function canPreserveReviewStep(batch: BulkBatch): boolean {
  if (batch.status !== "active") return false;
  if (hasPendingImages(batch)) return false;
  return batch.items.some(
    (item) => item.status !== "deleted" && item.status !== "submitted",
  );
}

export function BulkIngestionWizard({
  initialBatchId,
  onComplete,
  onCancel,
  tagSuggestions = [],
}: BulkIngestionWizardProps) {
  const [batch, setBatch] = useState<BulkBatch | null>(null);
  const [step, setStep] = useState<BulkWizardStep>("upload");
  const [mode, setMode] = useState<IngestionMode>("original");
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string>("");
  const [uploadError, setUploadError] = useState<string>("");
  // The user's latest unfinished batch expired by inactivity (#728): shown
  // above the Create form until a new batch is created or it is dismissed.
  const [expiredNotice, setExpiredNotice] = useState(false);
  // Close-failure stays beside the Start-a-new-batch button so the button
  // remains available for retry (a global error would replace the view).
  const [closeError, setCloseError] = useState<string>("");
  const [isClosingBatch, setIsClosingBatch] = useState(false);
  const extractionStartedForBatch = useRef<Set<string>>(new Set());
  const latestBatchRef = useRef<BulkBatch | null>(null);

  const setBatchAndStep = useCallback((nextBatch: BulkBatch) => {
    const latest = latestBatchRef.current;
    if (
      latest?.id === nextBatch.id &&
      latest.revision !== undefined &&
      nextBatch.revision !== undefined &&
      nextBatch.revision < latest.revision
    ) return;
    latestBatchRef.current = nextBatch;
    setBatch(nextBatch);
    setStep((currentStep) => {
      if (currentStep === "submit" && canPreserveSubmitStep(nextBatch)) {
        return "submit";
      }
      if (currentStep === "review" && canPreserveReviewStep(nextBatch)) {
        return "review";
      }
      return deriveStep(nextBatch);
    });
  }, []);

  const handleContinueToSubmit = useCallback(() => {
    setStep("submit");
  }, []);

  const handleBackToReview = useCallback(() => {
    setStep("review");
  }, []);

  const handleExpiredBatch = useCallback(async () => {
    if (!batch) {
      setError("This batch has expired.");
      return;
    }
    try {
      const response = await getBatch(batch.id);
      setBatchAndStep(response.batch);
      setError("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "This batch has expired.");
    }
  }, [batch, setBatchAndStep]);

  const handleMutationError = useCallback(
    async (err: unknown, fallbackMessage: string) => {
      if (isBatchExpiredError(err)) {
        await handleExpiredBatch();
      } else {
        setError(err instanceof Error ? err.message : fallbackMessage);
      }
    },
    [handleExpiredBatch],
  );

  useEffect(() => {
    let cancelled = false;

    async function loadBatch() {
      try {
        const response = initialBatchId
          ? await getBatch(initialBatchId)
          : await getActiveBatch();
        if (!cancelled) {
          setBatchAndStep(response.batch);
          setError("");
        }
      } catch (err) {
        if (cancelled) return;
        if (err instanceof ApiError && err.status === 404) {
          latestBatchRef.current = null;
          setBatch(null);
          setStep("upload");
          setError("");
          setExpiredNotice(err.details?.reason === "BATCH_EXPIRED");
        } else {
          setError(err instanceof Error ? err.message : "Failed to load batch");
        }
      } finally {
        if (!cancelled) setIsLoading(false);
      }
    }

    loadBatch();
    return () => {
      cancelled = true;
    };
  }, [initialBatchId, setBatchAndStep]);

  const handleCreateBatch = useCallback(async () => {
    setIsLoading(true);
    setError("");
    setUploadError("");
    try {
      const response = await createBatch(mode);
      setExpiredNotice(false);
      setBatchAndStep(response.batch);
    } catch (err) {
      if (isSubmissionInProgressError(err)) {
        // Another tab is mid-submit (#726): keep Create available and show
        // the retryable message inline, like the abandon retry.
        setUploadError(err.message);
      } else {
        setError(err instanceof Error ? err.message : "Failed to create batch");
      }
    } finally {
      setIsLoading(false);
    }
  }, [mode, setBatchAndStep]);

  // "Start a new batch" returns to a fresh upload step so the mode selector
  // is shown before the next batch is created (mode always precedes
  // creation and defaults back to Original). An active batch is closed on
  // the backend first (#726) so it can never shadow the next one on reload.
  // Pending state disables the control so overlapping clicks cannot send
  // two closures or reset the wizard after a replacement was created.
  const handleStartNewBatch = useCallback(async () => {
    if (isClosingBatch) return;
    setCloseError("");
    setUploadError("");
    if (batch?.status === "active") {
      setIsClosingBatch(true);
      try {
        await abandonBatch(batch.id);
      } catch (err) {
        setCloseError(
          err instanceof Error ? err.message : "Failed to close the previous batch",
        );
        return;
      } finally {
        setIsClosingBatch(false);
      }
    }
    latestBatchRef.current = null;
    setBatch(null);
    setStep("upload");
    setMode("original");
  }, [batch, isClosingBatch]);

  const handleUploadFiles = useCallback(
    async (files: FileList | null) => {
      const fileArray = Array.from(files ?? []);
      if (fileArray.length === 0 || !batch) return;

      setIsLoading(true);
      setUploadError("");
      try {
        const response = await uploadBatchImages(batch.id, fileArray);
        setBatchAndStep(response.batch);
      } catch (err) {
        if (isBatchExpiredError(err)) {
          await handleExpiredBatch();
        } else {
          setUploadError(
            err instanceof Error ? err.message : "Failed to upload images",
          );
        }
      } finally {
        setIsLoading(false);
      }
    },
    [batch, setBatchAndStep],
  );

  const handleDetect = useCallback(
    async (imageId: string) => {
      if (!batch) return;
      setError("");
      try {
        const response = await detectImageBoxes(batch.id, imageId);
        const detectedImage = response.batch.images.find(
          (image) => image.imageId === imageId,
        );
        const imageWidth = detectedImage?.sourceImage?.width;
        const imageHeight = detectedImage?.sourceImage?.height;

        if (
          detectedImage &&
          detectedImage.status === "ready" &&
          detectedImage.boxes.length > 0 &&
          typeof imageWidth === "number" &&
          typeof imageHeight === "number"
        ) {
          const expandedBoxes = detectedImage.boxes.map((box) =>
            expandBoxWithMargins(box, imageWidth, imageHeight),
          );
          try {
            const saveResponse = await saveImageBoxes(
              batch.id,
              imageId,
              expandedBoxes,
              detectedImage.subject,
            );
            setBatchAndStep(saveResponse.batch);
          } catch (saveErr) {
            // Retain the unexpanded detection response and surface the save error.
            setBatchAndStep(response.batch);
            await handleMutationError(saveErr, "Failed to save expanded boxes");
          }
        } else {
          setBatchAndStep(response.batch);
        }
      } catch (err) {
        await handleMutationError(err, "Failed to detect boxes");
      }
    },
    [batch, handleMutationError, setBatchAndStep],
  );

  const handleSaveBoxes = useCallback(
    async (imageId: string, boxes: BulkImageBox[], subject?: string | null) => {
      if (!batch) return;
      setError("");
      try {
        const response = await saveImageBoxes(batch.id, imageId, boxes, subject);
        setBatchAndStep(response.batch);
      } catch (err) {
        await handleMutationError(err, "Failed to save boxes");
      }
    },
    [batch, handleMutationError, setBatchAndStep],
  );

  const handleCommit = useCallback(
    async (imageId: string) => {
      if (!batch) return;
      setError("");
      try {
        const response = await commitImage(batch.id, imageId);
        setBatchAndStep(response.batch);
      } catch (err) {
        await handleMutationError(err, "Failed to commit image");
      }
    },
    [batch, handleMutationError, setBatchAndStep],
  );

  const handleDeleteImage = useCallback(
    async (imageId: string) => {
      if (!batch) return;
      setError("");
      try {
        const response = await deleteImage(batch.id, imageId);
        setBatchAndStep(response.batch);
      } catch (err) {
        await handleMutationError(err, "Failed to delete image");
      }
    },
    [batch, handleMutationError, setBatchAndStep],
  );

  const handleRefreshBatch = useCallback(
    async (batchId: string) => {
      try {
        const response = await getBatch(batchId);
        setBatchAndStep(response.batch);
      } catch (err) {
        if (isBatchExpiredError(err)) {
          await handleExpiredBatch();
        }
        // Polling failures are intentionally not surfaced as blocking errors.
      }
    },
    [handleExpiredBatch, setBatchAndStep],
  );

  const handleUpdateItemDraft = useCallback(
    async (
      itemId: string,
      changes: Partial<BulkDraft>,
      options: { target: EditTarget; expectedRevision: number },
    ) => {
      if (!batch) return;
      try {
        // Empty graphDsl is sent as null: the backend compares candidate/
        // draft content with None-vs-"" strictness, so sending "" would
        // count as a semantic change and falsely invalidate the candidate
        // on tags-only saves (#613 edit contract, FR-tags-no-revalidation).
        const normalized = { ...changes, graphDsl: changes.graphDsl || null };
        const response =
          options.target === "candidate"
            ? await editVariationCandidate(batch.id, itemId, {
                expectedRevision: options.expectedRevision,
                text: normalized.text ?? undefined,
                problemType: normalized.problemType ?? undefined,
                graphDsl: normalized.graphDsl,
                correctAnswer: normalized.correctAnswer ?? undefined,
                tags: normalized.tags,
              })
            : await updateItemDraft(
                batch.id,
                itemId,
                normalized,
                options.expectedRevision,
              );
        setBatchAndStep(response.batch);
        // The batch read can include another write after this save. Return its
        // content too, so the editor can reject a revision it did not save.
        const item = response.batch.items.find((entry) => entry.itemId === itemId);
        if (!item) throw new Error("Saved item missing from batch response");
        return { item };
      } catch (err) {
        if (isBatchExpiredError(err)) {
          await handleExpiredBatch();
        }
        // Reject to the caller so the review step keeps the editor mounted and
        // reports the failure per item instead of replacing the whole wizard.
        throw err;
      }
    },
    [batch, handleExpiredBatch, setBatchAndStep],
  );

  const handleGenerateVariation = useCallback(
    async (
      itemId: string,
      original: VariationOriginalPayload,
      expectedRevision: number,
    ) => {
      if (!batch) return;
      try {
        const response = await generateVariation(batch.id, itemId, {
          expectedRevision,
          original,
        });
        setBatchAndStep(response.batch);
      } catch (err) {
        if (isBatchExpiredError(err)) {
          await handleExpiredBatch();
        }
        // Reject to the caller so the review step reports the failure per item.
        throw err;
      }
    },
    [batch, handleExpiredBatch, setBatchAndStep],
  );

  const handleRevalidateVariation = useCallback(
    async (itemId: string, expectedRevision: number) => {
      if (!batch) return;
      try {
        const response = await revalidateVariation(
          batch.id,
          itemId,
          expectedRevision,
        );
        setBatchAndStep(response.batch);
      } catch (err) {
        if (isBatchExpiredError(err)) {
          await handleExpiredBatch();
        }
        // Reject to the caller so the review step reports the failure per item.
        throw err;
      }
    },
    [batch, handleExpiredBatch, setBatchAndStep],
  );

  const handleAttestVariation = useCallback(
    async (itemId: string, expectedRevision: number) => {
      if (!batch) return;
      try {
        const response = await attestVariation(
          batch.id,
          itemId,
          expectedRevision,
        );
        setBatchAndStep(response.batch);
      } catch (err) {
        if (isBatchExpiredError(err)) {
          await handleExpiredBatch();
        }
        // Reject to the caller so the review step reports the failure per item.
        throw err;
      }
    },
    [batch, handleExpiredBatch, setBatchAndStep],
  );

  const handleRetryItem = useCallback(
    async (itemId: string) => {
      if (!batch) return;
      setError("");
      try {
        const response = await retryItem(batch.id, itemId);
        setBatchAndStep(response.batch);
      } catch (err) {
        await handleMutationError(err, "Failed to retry item");
      }
    },
    [batch, handleMutationError, setBatchAndStep],
  );

  const handleDeleteItem = useCallback(
    async (itemId: string) => {
      if (!batch) return;
      setError("");
      try {
        const response = await deleteBatchItem(batch.id, itemId);
        setBatchAndStep(response.batch);
      } catch (err) {
        await handleMutationError(err, "Failed to delete item");
      }
    },
    [batch, handleMutationError, setBatchAndStep],
  );

  const handleUndoDeleteItem = useCallback(
    async (itemId: string) => {
      if (!batch) return;
      setError("");
      try {
        const response = await undoDeleteBatchItem(batch.id, itemId);
        setBatchAndStep(response.batch);
      } catch (err) {
        await handleMutationError(err, "Failed to restore item");
      }
    },
    [batch, handleMutationError, setBatchAndStep],
  );

  const handleSubmit = useCallback(
    async (batchId: string) => {
      setError("");
      try {
        await submitBatch(batchId);
      } catch (err) {
        if (isBatchExpiredError(err) || isGraphDslInvalidError(err)) {
          const response = await getBatch(batchId);
          setBatchAndStep(response.batch);
          return;
        }
        throw err;
      }
      const response = await getBatch(batchId);
      setBatchAndStep(response.batch);
    },
    [setBatchAndStep],
  );

  useEffect(() => {
    if (step !== "review" || !batch || batch.status !== "active") return;
    if (!batch.items.some((item) => item.status === "queued")) return;
    const batchId = batch.id;
    if (extractionStartedForBatch.current.has(batchId)) return;
    extractionStartedForBatch.current.add(batchId);

    let cancelled = false;
    async function kickoff() {
      try {
        await startBatchExtraction(batchId);
        if (!cancelled) {
          const response = await getBatch(batchId);
          if (!cancelled) setBatchAndStep(response.batch);
        }
      } catch (err) {
        if (cancelled) return;
        if (isBatchExpiredError(err)) {
          await handleExpiredBatch();
          return;
        }
        setError(
          err instanceof Error ? err.message : "Failed to start extraction",
        );
      }
    }
    kickoff();
    return () => {
      cancelled = true;
    };
  }, [step, batch?.id, handleExpiredBatch]);

  if (isLoading) {
    return (
      <div data-testid="bulk-wizard-loading" style={{ padding: "24px", textAlign: "center" }}>
        Loading...
      </div>
    );
  }

  if (error) {
    return (
      <div
        data-testid="bulk-wizard-error"
        style={{
          padding: "24px",
          color: "var(--color-error, #dc2626)",
          textAlign: "center",
        }}
      >
        {error}
        {onCancel && (
          <div style={{ marginTop: "16px" }}>
            <button type="button" onClick={onCancel}>
              Cancel
            </button>
          </div>
        )}
      </div>
    );
  }

  if (batch?.status === "expired") {
    return (
      <div data-testid="bulk-wizard-expired" style={{ padding: "24px", textAlign: "center" }}>
        <p>This batch has expired.</p>
        <p style={{ fontSize: "0.9em", color: "var(--color-text-muted)" }}>
          Your work could not be saved. Start a new ingestion session.
        </p>
        <button type="button" onClick={handleStartNewBatch} style={{ marginTop: "16px" }}>
          Start a new batch
        </button>
      </div>
    );
  }

  if (batch?.status === "completed" || step === "complete") {
    const submittedCount =
      batch?.items.filter((item) => item.status === "submitted").length ?? 0;
    return (
      <div data-testid="bulk-wizard-complete" style={{ padding: "24px", textAlign: "center" }}>
        <p>{batch?.status === "completed" ? "Batch completed." : "All items submitted."}</p>
        <p
          data-testid="bulk-wizard-complete-count"
          style={{ fontSize: "0.9em", color: "var(--color-text-muted)" }}
        >
          {submittedCount} problem(s) created
        </p>
        <div style={{ display: "flex", flexDirection: "column", alignItems: "center", gap: "8px", marginTop: "16px" }}>
          {closeError && (
            <p data-testid="bulk-wizard-close-error" style={{ color: "var(--color-error, #dc2626)" }}>
              {closeError}
            </p>
          )}
          <div style={{ display: "flex", gap: "12px", justifyContent: "center" }}>
            <button
              type="button"
              onClick={handleStartNewBatch}
              data-testid="bulk-wizard-start-new"
              disabled={isClosingBatch}
            >
              Start a new batch
            </button>
            {onComplete && (
              <button type="button" onClick={onComplete} data-testid="bulk-wizard-finish">
                Finish
              </button>
            )}
          </div>
        </div>
      </div>
    );
  }

  const steps: { key: BulkWizardStep; label: string }[] = [
    { key: "upload", label: "Upload" },
    { key: "detect", label: "Detect" },
    { key: "review", label: "Review" },
    { key: "submit", label: "Submit" },
    { key: "complete", label: "Complete" },
  ];

  return (
    <div
      data-testid="bulk-ingestion-wizard"
      style={{
        maxWidth: "800px",
        margin: "0 auto",
        padding: "24px",
      }}
    >
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          marginBottom: "32px",
          gap: "8px",
        }}
      >
        {steps.map((s, index, arr) => {
          const stepIndex = steps.findIndex((st) => st.key === step);
          const isActive = s.key === step;
          const isCompleted = stepIndex > index;
          return (
            <div key={s.key} style={{ display: "flex", alignItems: "center" }}>
              <div
                style={{
                  padding: "8px 16px",
                  borderRadius: "20px",
                  fontSize: "13px",
                  fontWeight: 500,
                  backgroundColor: isActive
                    ? "var(--color-primary)"
                    : isCompleted
                      ? "var(--color-success, #16a34a)"
                      : "var(--color-border)",
                  color: isActive || isCompleted ? "white" : "var(--color-text-muted)",
                }}
              >
                {s.label}
              </div>
              {index < arr.length - 1 && (
                <div
                  style={{
                    width: "24px",
                    height: "2px",
                    backgroundColor: isCompleted
                      ? "var(--color-success, #16a34a)"
                      : "var(--color-border)",
                    margin: "0 4px",
                  }}
                />
              )}
            </div>
          );
        })}
      </div>

      <div
        style={{
          backgroundColor: "var(--color-surface)",
          borderRadius: "12px",
          boxShadow: "0 1px 3px rgba(0, 0, 0, 0.1)",
          border: "1px solid var(--color-border)",
          padding: "24px",
        }}
      >
        {step === "upload" && (
          <BulkUploadStep
            batch={batch}
            isLoading={isLoading}
            error={uploadError}
            mode={mode}
            expiredNotice={expiredNotice}
            onDismissExpiredNotice={() => setExpiredNotice(false)}
            onModeChange={setMode}
            onCreateBatch={handleCreateBatch}
            onUpload={handleUploadFiles}
          />
        )}

        {step === "detect" && batch && (
          <BulkDetectStep
            batch={batch}
            isLoading={isLoading}
            onDetect={handleDetect}
            onSaveBoxes={handleSaveBoxes}
            onCommit={handleCommit}
            onDelete={handleDeleteImage}
          />
        )}

        {step === "review" && batch && (
          <BulkReviewStep
            batch={batch}
            isLoading={isLoading}
            onRefresh={handleRefreshBatch}
            onUpdateDraft={handleUpdateItemDraft}
            onGenerate={handleGenerateVariation}
            onRevalidate={handleRevalidateVariation}
            onAttest={handleAttestVariation}
            onRetry={handleRetryItem}
            onDelete={handleDeleteItem}
            onUndoDelete={handleUndoDeleteItem}
            onContinue={handleContinueToSubmit}
            tagSuggestions={tagSuggestions}
          />
        )}

        {step === "submit" && batch && (
          <BulkSubmitStep
            batch={batch}
            isLoading={isLoading}
            onSubmit={handleSubmit}
            onRefresh={handleRefreshBatch}
            onRetry={handleRetryItem}
            onDelete={handleDeleteItem}
            onBackToReview={handleBackToReview}
          />
        )}
      </div>

      {onCancel && (
        <div style={{ marginTop: "16px", textAlign: "right" }}>
          <button type="button" onClick={onCancel}>
            Cancel
          </button>
        </div>
      )}
    </div>
  );
}
