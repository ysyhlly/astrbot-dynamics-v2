export interface SplitPiece {
  index: number;
  box: number[];
  width: number;
  height: number;
  sticker_id?: string;
  preview_base64?: string;
  selected?: boolean;
  committed?: boolean;
  description?: string;
  saveError?: string;
}

interface SplitReceipt {
  index: number;
  ok: boolean;
  sticker_id?: string;
  created?: boolean;
  error?: string;
}

export interface SplitCommitResponse {
  receipts?: SplitReceipt[];
}

const COMMIT_LIMIT = 64;

type SubmitBatch = (items: { preview_base64?: string; description: string }[]) => Promise<SplitCommitResponse>;

export async function commitSplitPieces(pieces: SplitPiece[], submit: SubmitBatch) {
  const chosen = pieces.filter((p) => p.selected && !p.committed);
  let saved = 0;
  let duplicates = 0;

  for (let start = 0; start < chosen.length; start += COMMIT_LIMIT) {
    const batch = chosen.slice(start, start + COMMIT_LIMIT);
    const receipts = new Map<number, SplitReceipt | null>();
    let fallback = "未收到有效回执，请重试";
    try {
      const result = await submit(batch.map((p) => ({
        preview_base64: p.preview_base64,
        description: p.description || `切片 #${p.index + 1}`,
      })));
      if (Array.isArray(result?.receipts)) {
        // The index belongs to this request, even for a sparse selection or a retry.
        // A repeated index is ambiguous and cannot acknowledge either piece.
        for (const receipt of result.receipts) {
          const i = receipt?.index;
          if (!Number.isInteger(i) || i < 0 || i >= batch.length) continue;
          receipts.set(i, receipts.has(i) ? null : receipt);
        }
      }
    } catch (err) {
      fallback = err instanceof Error ? err.message : "提交失败，请重试";
    }

    batch.forEach((piece, i) => {
      const receipt = receipts.get(i);
      const id = typeof receipt?.sticker_id === "string" ? receipt.sticker_id.trim() : "";
      if (receipt?.ok === true && id) {
        piece.sticker_id = id;
        piece.committed = true;
        piece.selected = false;
        piece.saveError = "";
        saved++;
        if (receipt.created === false) duplicates++;
      } else {
        piece.saveError = receipt?.error || fallback;
      }
    });
  }
  return { saved, duplicates, failed: chosen.length - saved };
}
