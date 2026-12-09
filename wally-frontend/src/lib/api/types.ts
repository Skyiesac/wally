export type LLMProvider = 'openai' | 'anthropic' | 'gemini'
export type StyleSelection = string | null

export interface StylePreset {
  id: string
  name: string
  description: string
}

export interface RequirementAnswer {
  question: string
  answer: string
  detail?: string
}

export interface ProjectRequirements {
  style_id?: string | null
  answers?: RequirementAnswer[]
  followup_answers?: RequirementAnswer[]
}

export interface ClarificationQuestion {
  question: string
  options: { label: string; description: string }[]
}

export interface ClarificationRequest {
  prompt: string
  provider: LLMProvider
  api_key: string
  style?: StyleSelection
}

export interface ClarificationResponse {
  available: boolean
  questions: ClarificationQuestion[]
  style_id: string | null
}

export type BuildStatus =
  | 'PENDING'
  | 'QUEUED'
  | 'BUILDING'
  | 'SUCCESS'
  | 'FAILED'
  | 'CANCELLED'

export interface ValidationResult {
  is_valid: boolean
  errors: string[]
  warnings: string[]
  component_name: string | null
}

export interface GenerationResponse {
  success: boolean
  generated_code: string | null
  validation: ValidationResult | null
  attempts: number
  errors: string[]
}

export interface App {
  project_key?: string | null
  id: string
  name: string
  description: string
  original_prompt: string
  package_name: string
  created_at: string
}

export interface Build {
  id: string
  app_id: string
  status: BuildStatus
  version: string
  build_number: number
  queued_at: string
  apk_url?: string | null
}

export interface GenerateRequest {
  prompt: string
  provider: LLMProvider
  api_key: string
  user_id: string
  requirements?: ProjectRequirements
}

export interface CreateAppRequest {
  name: string
  description: string
  prompt: string
  generated_code: string
  original_generated_code?: string
  component_name: string
  user_id: string
  requirements?: ProjectRequirements
}

export interface PreviewTextRange {
  start: number
  end: number
  value: string
}

export interface FlutterProject {
  files: { path: string; text: string | null; base64: string | null }[]
  apk_entries: string[] | null
}

export interface RefineAppRequest {
  refinement_prompt: string
  provider: LLMProvider
  api_key: string
  save?: boolean
}

export interface SaveAppSourceRequest {
  base_source: string
  generated_code: string
  prompt: string
}

export interface BuildRequest {
  app_id: string
  user_id: string
  version: string
  provider?: LLMProvider
  api_key?: string
  project_version_id?: string
}

export interface WorkspaceTurn {
  id: string
  action: 'asset_replace' | 'edit' | 'preview' | 'text' | 'restore' | 'visual' | 'code' | 'undo' | 'redo' | 'map' | 'live'
  prompt: string
  status: 'queued' | 'working' | 'success' | 'error'
  reply: string
}

export interface AppWorkspace {
  id: string
  name: string
  original_prompt: string
  requirements?: ProjectRequirements
  version_id: string
  source: string
  preview_id: string | null
  active: WorkspaceTurn | null
  preview_failed: string | null
  visual_map_failed?: string | null
  live_preview_available?: boolean
  live_preview_failed?: string | null
  can_undo: boolean
  can_redo: boolean
  history: WorkspaceTurn[]
  versions: { id: string; number: number; prompt: string }[]
}

export interface WorkspaceEditRequest {
  id: string
  base_version_id: string
  action: WorkspaceTurn['action']
  prompt?: string
  clarification_answers?: RequirementAnswer[]
  style_id?: string | null
  source?: string
  path?: string
  preview_id?: string
  visual?: VisualOperation
  selection?: { widget: string; repeated?: boolean; use_site?: string; scope?: 'instance' | 'shared' }
  asset_ids?: string[]
  version_id?: string
  provider?: LLMProvider
  api_key?: string
}

export interface WSMessage {
  type: 'build_started' | 'build_complete' | 'build_failed'
  build_id: string
  download_url?: string
  error?: string
}

export interface VisualProperty {
  id: string
  label: string
  value: string
  options?: string[]
}

export interface VisualWidget {
  type: string
  component?: string
  custom?: boolean
  path: string
  line: number
  column: number
  start: number
  end: number
  editable: boolean
  properties: VisualProperty[]
  layout: 'horizontal' | 'vertical' | 'stack' | null
  emptySlot: boolean
  insert: boolean
  constant: boolean
  acceptsImage?: boolean
  acceptsFont?: boolean
  canBeConst: boolean
  scope: string
  parent: string | null
  position: number
  count: number | null
  move: boolean
  delete: boolean
  duplicate: boolean
}

export const ASSET_KINDS = ['Image', 'Logo', 'Illustration', 'Icon', 'Font'] as const

export interface ProjectAsset {
  id: string
  name: string
  kind: typeof ASSET_KINDS[number]
  extension: string
  path: string
  family: string | null
  blob_id: string
  revision: string
  referenced: boolean
  archived: boolean
}

export const ASSET_DRAG_TYPE = 'application/x-wally-asset'

export type VisualOperation =
  | { operation: 'asset'; widget: string; asset_id: string }
  | { operation: 'property'; widget: string; property: string; value: string }
  | { operation: 'resize'; widget: string; width: string; height: string }
  | { operation: 'move'; widget: string; target: string; index: number }
  | { operation: 'insert'; component: string; target: string; index: number }
  | { operation: 'delete' | 'duplicate'; widget: string }
