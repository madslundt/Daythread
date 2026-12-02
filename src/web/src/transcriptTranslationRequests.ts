import { languageCodes } from "./languages";
import { ApiError, newId, request } from "./api";
import { profileScope } from "./profiles";
import { interfaceLanguage, source } from "./i18n";

export type SummaryTranslationStructure = {
  version: 1;
  summary_version: string;
  blocks: {
    index: number;
    kind: string;
    start_offset: number;
    end_offset: number;
    original_text: string;
    text: string;
  }[];
};

export type TranscriptTranslationData = {
  language: string;
  available_languages: string[];
  redundant_languages?: string[];
  language_analysis?: {
    dominant_language: string | null;
    dominant_language_share: number;
    language_shares: Record<string, number>;
  };
  recommended_language?: string | null;
  already_in_target_language: boolean;
  regeneration_required?: boolean;
  translation: {
    text: string;
    language: string;
    transcript_version?: string;
    summary_version?: string;
    created_at: string;
    structure?: SummaryTranslationStructure;
  } | null;
};

export type TranslationPassage = {
  start_offset: number;
  end_offset: number;
  transcript_version: string;
};

export type PendingTranslation = { id: string; language: string };
type TranslationJob = { id: string; state: "queued" | "running" | "completed" | "failed" };

// Closing a reading view cancels its requests and polling. Submitted jobs belong to the backend.
export class TranscriptTranslationRequests {
  private controller?: AbortController;
  private readonly scope = profileScope();
  private readonly endpoint: string;
  private readonly storageKey: string;

  constructor(sourceId: string, passage?: TranslationPassage, private readonly content: "transcript" | "summary" = "transcript",
    translationPath?: string, transcriptVersion?: string) {
    const [path, search] = (translationPath ??
      `/v1/${content === "summary" ? "outputs" : "transcripts"}/${encodeURIComponent(sourceId)}/translation`).split("?");
    const query = new URLSearchParams(search);
    if (passage) {
      query.set("start_offset", String(passage.start_offset));
      query.set("end_offset", String(passage.end_offset));
    }
    const version = passage?.transcript_version ?? transcriptVersion;
    if (version) query.set("transcript_version", version);
    this.endpoint = path + (query.size ? `?${query}` : "");
    this.storageKey = `daythread:translation-job:v1:${this.scope.id}:${this.endpoint}`;
  }

  cancel() {
    this.controller?.abort();
  }

  async run(method: "GET" | "POST", language?: string): Promise<TranscriptTranslationData | undefined> {
    return this.perform((signal) => request<TranscriptTranslationData>(this.url(language), { method, signal }, this.scope));
  }

  pending(): PendingTranslation | undefined {
    try {
      const saved = JSON.parse(sessionStorage.getItem(this.storageKey) ?? "null");
      if (typeof saved?.id === "string" && /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i.test(saved.id)
        && typeof saved.language === "string" && saved.language.length <= 35
        && saved.language !== "auto" && /^[a-z]{2,3}(?:-[a-z0-9]{2,8})*$/.test(saved.language)) return saved;
    } catch { /* Session storage may be unavailable. */ }
  }

  begin(language: string): PendingTranslation {
    const job = { id: newId(), language };
    try { sessionStorage.setItem(this.storageKey, JSON.stringify(job)); } catch { /* Keep polling in this view. */ }
    return job;
  }

  forget(job: PendingTranslation) {
    try {
      if (this.pending()?.id === job.id) sessionStorage.removeItem(this.storageKey);
    } catch { /* Session storage may be unavailable. */ }
  }

  async generate(job: PendingTranslation, resume = false): Promise<TranscriptTranslationData | undefined> {
    return this.perform(async (signal) => {
      const status = () => request<TranslationJob>(`/v1/jobs/${encodeURIComponent(job.id)}`, { signal }, this.scope);
      let state: TranslationJob | undefined;
      if (resume) {
        try { state = await status(); }
        catch (error) {
          if (!(error instanceof ApiError) || error.status !== 404) throw error;
        }
      }
      if (!state) {
        const response = await request<TranslationJob | TranscriptTranslationData>(this.url(job.language, job.id),
          { method: "POST", signal }, this.scope);
        if ("available_languages" in response) return response;
        state = response;
      }
      while (state.state === "queued" || state.state === "running") {
        await new Promise((resolve) => setTimeout(resolve, 1000));
        state = await status();
      }
      if (state.state !== "completed") {
        throw new ApiError(this.content === "summary" ? source("Translation failed. The original summary is available.")
          : source("Translation failed. The original transcript is available."), 422);
      }
      return request<TranscriptTranslationData>(this.url(job.language), { signal }, this.scope);
    });
  }

  private url(language?: string, jobId?: string): string {
    const [path, search] = this.endpoint.split("?");
    const parameters = new URLSearchParams(search);
    if (language) parameters.set("language", language);
    if (jobId) parameters.set("job_id", jobId);
    return path + (parameters.size ? `?${parameters}` : "");
  }

  private async perform<T>(operation: (signal: AbortSignal) => Promise<T>): Promise<T | undefined> {
    this.cancel();
    const controller = new AbortController();
    this.controller = controller;
    try {
      const result = await operation(controller.signal);
      return controller.signal.aborted || this.scope.signal.aborted ? undefined : result;
    } catch (error) {
      if (controller.signal.aborted || this.scope.signal.aborted) return undefined;
      throw error;
    }
  }
}

const languageLabels = new Map<string, string>();
export function translationLanguageLabel(code: string): string {
  const locale = interfaceLanguage();
  const key = `${locale}:${code}`;
  const cached = languageLabels.get(key);
  if (cached) return cached;
  let label = code;
  try { label = new Intl.DisplayNames([locale], { type: "language" }).of(code) || code; } catch { /* Preserve unknown language codes. */ }
  languageLabels.set(key, label);
  return label;
}

const translationTargetKey = "daythread:translation-language:v1";

export function preferredTranslationLanguage(): string {
  try {
    const saved = localStorage.getItem(translationTargetKey);
    if (saved && languageCodes.includes(saved)) return saved;
  } catch { /* Translation works when browser storage is unavailable. */ }
  return languageCodes.includes(interfaceLanguage()) ? interfaceLanguage() : "en";
}

export function rememberTranslationLanguage(code: string) {
  if (!languageCodes.includes(code)) return;
  try { localStorage.setItem(translationTargetKey, code); } catch { /* Keep the choice for this visit. */ }
}
