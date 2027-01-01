// Response and request shapes of the staff API (docs/api/library.openapi.json).
export type Role = string; // preparer | approver | admin
export type VersionState = "draft" | "processing" | "in_preparation" | "submitted" | "returned" | "approved" | "superseded" | "withdrawn";

export type StaffOut = { staff_id: string; role: Role; display_name: string };

export type DocumentKind = "regulations" | "rules" | "master_circular" | "circular";
export type TemporalBasis = "event_date" | "current";
export type LineOfBusiness = "health" | "motor" | "life" | "general";
export type DocumentOut = { id: string; title: string; publisher: string; kind: string; temporal_basis: string; line_of_business: string | null };
export type DocumentList = { documents: DocumentOut[] };
export type DocumentCreate = { title: string; publisher: string; kind: DocumentKind; temporal_basis: TemporalBasis; line_of_business?: LineOfBusiness };
export type Created = { id: string };

export type VersionOut = {
  id: string;
  document_id: string;
  reference_no: string | null;
  issued_on: string | null;
  effective_from: string | null;
  declared_effective_to: string | null;
  effective_to: string | null;
  commencement_quote: string | null;
  commencement_page: number | null;
  language: string | null;
  source_url: string | null;
  licence_basis: string | null;
  file_sha256: string | null;
  state: VersionState;
  revision: number;
  content_hash: string | null;
  prepared_by: string | null;
  approved_by: string | null;
  restore_pending: boolean;
  created_at: string | null;
  submitted_at: string | null;
  approved_at: string | null;
  withdrawn_at: string | null;
  review_due: string | null;
  supersedes_version_id: string | null;
};
export type VersionList = { versions: VersionOut[] };

export type PassageOut = {
  id: string;
  version_id: string;
  position: number;
  clause_ref: string | null;
  page: number | null;
  heading: string | null;
  text: string;
  reading_text: string | null;
  text_source: string;
  quality: string;
  included: boolean;
  amendment_pending: boolean;
  effective_from: string | null;
  embedding_missing: boolean;
  edited_by: string | null;
  checked_by: string | null;
};
export type VersionContentOut = { version: VersionOut; document: DocumentOut; passages: PassageOut[]; content_hash: string };
export type DiffOut = { previous_version_id: string | null; previous: PassageOut[]; current: PassageOut[] };

/** All four together; `effective_to` is exclusive. */
export type Dates = { effective_from: string | null; effective_to: string | null; commencement_quote: string | null; commencement_page: number | null };
export type VersionUpdate = {
  reference_no?: string | null;
  issued_on?: string | null;
  language?: string;
  source_url?: string | null;
  licence_basis?: string | null;
  supersedes_version_id?: string | null;
  dates?: Dates;
};
export type PassageEdit = {
  clause_ref?: string | null;
  page?: number | null;
  heading?: string | null;
  text?: string;
  included?: boolean;
  amendment_pending?: boolean;
  effective_from?: string | null;
};

export type JobOut = { job_id: string };
export type Submitted = { content_hash: string };

export type AuditOut = {
  id: number;
  at: string;
  staff_id: string | null;
  action: string;
  document_id: string | null;
  version_id: string | null;
  content_hash: string | null;
  reason_code: string | null;
};
export type AuditList = { events: AuditOut[] };
export type HistoryOut = { versions: VersionOut[]; events: AuditOut[] };
