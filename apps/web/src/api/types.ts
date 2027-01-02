// Response shapes of the guidance API, written from apps/api and libs/domain (no OpenAPI is served;
// W6's contract test compares these against the snapshot when it exists). Only the fields the page
// uses are listed; a server may add more. Nullable means the server sends null, never "missing".

export type Stage = "classifying" | "retrieving" | "analysing" | "verifying" | "composing";
export type StageOrUnknown = Stage | "unknown";

export type Behaviour = string; // answer | abstain | refuse | ask_clarification | redirect_to_signin | ...
export type TextSource = "text_layer" | "ocr";

export type Citation = {
  id: string;
  source_type: string;
  document_id: string | null;
  version: string | null;
  page: number | null;
  bbox: [number, number, number, number] | null;
  quote: string;
  passage_id: string | null;
  read_by: TextSource;
  /** Regulation citations only: null or absent when not known. */
  publisher?: string | null;
  reference_no?: string | null;
  issued_on?: string | null;
  effective_from?: string | null;
  effective_to?: string | null; // exclusive
  clause_ref?: string | null;
  source_url?: string | null;
};

export type AnswerClaim = { text: string; basis: string; citation_ids: string[] };

export type Answer = {
  answer_id: string;
  question_id: string;
  outcome: string;
  support: string;
  claims: AnswerClaim[];
  citations: Citation[];
  missing: string[];
  assumptions: string[];
  next_steps: string[];
  disclaimer: string;
  generated_at: string;
};

export type ChatResponse = {
  behaviour: Behaviour;
  answer: Answer | null;
  message: string;
  disclaimer: string;
  request_id: string;
  /** Structured copies of notices already inside message/disclaimer (additive; may be absent). */
  notices?: string[];
  scan_notice?: boolean;
};

export type ChatRequest = { question: string; document_ids?: string[] };

// ---- auth -------------------------------------------------------------------------------------
export type OtpRequested = { status: string; retry_after: number };
export type VerifyBody = { phone: string; code: string; consent?: { version: string; accepted: boolean } };
export type Verified = { user_id: string; new_user: boolean; expires_at: string };
export type Me = { user_id: string } & Record<string, unknown>;

// ---- documents --------------------------------------------------------------------------------
export type DocKind = "policy" | "claim_form" | "bill" | "other";
export type DocStatus = "queued" | "processing" | "ready" | "needs_review" | "failed";
export type FieldAction = "confirmed" | "corrected" | "rejected";

export type Confirmation = { action: FieldAction; value: string | null; version: number; confirmed_at: string | null };

export type FieldOut = {
  name: string;
  value: string | null;
  page: number | null;
  quote: string | null;
  read_value: string | null;
  read_by: TextSource;
  confidence: number | null;
  bbox: [number, number, number, number] | null;
  confirmation: Confirmation | null;
  version: number; // send as expected_version
  usable_value: string | null;
  needs_confirmation: boolean;
  source_label: string;
};

export type PageOut = { page: number; text_source: string; quality: string; reasons: string[] };

export type DocumentCreated = { id: string; status: DocStatus };
export type DocumentSummary = { id: string; kind: DocKind; status: DocStatus; created_at: string };
export type DocumentList = { documents: DocumentSummary[] };
export type DocumentDetail = DocumentSummary & {
  content_type: string;
  size_bytes: number;
  page_count: number | null;
  error_code: string | null;
  fields: FieldOut[];
  pages: PageOut[];
};
export type FieldRequest = { action: FieldAction; value?: string; expected_version: number };
export type FieldVersion = { version: number; action: FieldAction; value: string | null; read_value: string | null; created_at: string };
export type FieldHistory = { name: string; versions: FieldVersion[] };

// ---- claims -----------------------------------------------------------------------------------
export type ClaimType = "cashless" | "reimbursement" | "pre_authorisation";
export type ClaimStatus = "generating" | "ready" | "failed";
export type ItemState = "todo" | "done" | "not_applicable";

export type ClaimCitation = {
  source: "your_document" | "general_information" | "regulation";
  document_id: string | null;
  page: number | null;
  quote: string;
  passage_id: string | null;
  version: string | null;
  read_by: TextSource;
  /** Regulation citations only: null or absent when not known. */
  publisher?: string | null;
  reference_no?: string | null;
  issued_on?: string | null;
  effective_from?: string | null;
  effective_to?: string | null; // exclusive
  clause_ref?: string | null;
  source_url?: string | null;
};

export type ClaimItem = {
  id: string;
  item_code: string;
  category: string;
  found: boolean;
  label: string;
  detail: string;
  basis: string | null;
  citation: ClaimCitation | null;
  due_date: string | null;
  due_basis: string | null;
  conflict: boolean;
  state: ItemState;
  /** About the cited regulation's version. */
  version_note?: string | null;
};

export type CreateClaimRequest = {
  claim_type: ClaimType;
  policy_document_id?: string | null;
  supporting_document_ids?: string[];
  admission_date?: string | null;
  discharge_date?: string | null;
  event_date?: string | null;
};
export type CreateClaimAccepted = { case_id: string; status: ClaimStatus };

export type ClaimCase = {
  id: string;
  status: ClaimStatus;
  progress: { done: number; total: number } | null;
  message: string | null;
  claim_type: ClaimType;
  policy_document_id: string;
  admission_date: string | null;
  discharge_date: string | null;
  event_date: string | null;
  generated_at: string;
  newer_documents_since: number;
  headings: Record<string, string>;
  items: ClaimItem[];
  notices: string[];
  checklist_note: string;
  tick_note: string;
  disclaimer: string;
};

export type ClaimSummary = { id: string; status: ClaimStatus; claim_type: ClaimType; generated_at: string; counts: Record<string, number>; disclaimer: string };
export type ClaimList = { cases: ClaimSummary[]; disclaimer: string };

// ---- expense check ----------------------------------------------------------------------------
export type ExpenseCategory =
  | "room_rent" | "icu" | "nursing" | "doctor_fees" | "surgery_and_theatre" | "medicines" | "consumables"
  | "diagnostics" | "implants_and_devices" | "ambulance" | "admin_charges" | "other";
/** Money is a decimal string. `days` is sent for room rent and ICU only. */
export type ExpenseLineInput = { category: ExpenseCategory; amount: string; days?: number };
export type ExpenseRequest = {
  policy_document_id: string;
  supporting_document_ids?: string[];
  admission_date?: string | null;
  lines: ExpenseLineInput[];
};
export type ExpenseOutcome = "appears_covered" | "appears_covered_with_limits" | "appears_not_covered" | "cannot_determine";
export type ExpenseLineResult = {
  index: number;
  category: ExpenseCategory;
  amount: string;
  days: number | null;
  outcome: ExpenseOutcome;
  reason_codes: string[];
  limit_amount: string | null;
  above_limit: string | null;
  copay_percent: string | null;
  copay_amount: string | null;
  texts: string[]; // the server's sentences, which already carry the figures
  citation_ids: string[];
};
export type ExpenseCategoryLimit = { category: ExpenseCategory; total: string; limit_amount: string; above_limit: string; citation_ids: string[] };
export type ExpenseNoteCode = "copay" | "deductible" | "sum_insured_exceeded" | "proportionate_deduction" | "unreadable_pages" | "scanned_document";
export type ExpenseAssessment = {
  lines: ExpenseLineResult[];
  category_limits: ExpenseCategoryLimit[];
  bill_notes: { code: ExpenseNoteCode; text: string; citation_ids: string[] }[];
  citations: Citation[];
  notices: string[];
  disclaimer: string;
};
