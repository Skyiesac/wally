import { API_BASE_URL } from '../constants'
import type {
  GenerateRequest,
  GenerationResponse,
  ClarificationRequest,
  ClarificationResponse,
  StylePreset,
  FlutterProject,
  PreviewTextRange,
  CreateAppRequest,
  RefineAppRequest,
  SaveAppSourceRequest,
  BuildRequest,
  App,
  AppWorkspace,
  ProjectAsset,
  VisualWidget,
  WorkspaceEditRequest,
  WorkspaceTurn,
  Build,
} from './types'

type GenerationJob = {
  status: 'running' | 'completed'
  result: GenerationResponse | null
}

export class APIError extends Error {
  constructor(message: string, readonly status?: number) {
    super(message)
  }
}

class APIClient {
  private baseURL: string

  constructor(baseURL: string = API_BASE_URL) {
    this.baseURL = baseURL
  }

  private async request<T>(
    endpoint: string,
    options?: RequestInit
  ): Promise<T> {
    const url = `${this.baseURL}${endpoint}`

    let response: Response
    try {
      response = await fetch(url, {
        ...options,
        headers: {
          'Content-Type': options?.body instanceof Blob ? 'application/octet-stream' : 'application/json',
          ...options?.headers,
        },
      })
    } catch {
      throw new APIError((await this.connectionError()).message)
    }

    if (!response.ok) {
      const type = response.headers.get('content-type') || ''
      if (!type.includes('application/json')) {
        throw new APIError(`Wally’s API returned HTTP ${response.status}. Check the frontend and backend terminals.`, response.status)
      }
      const { detail } = await response.json()
      throw new APIError(typeof detail === 'string' ? detail : `Wally’s API returned HTTP ${response.status}.`, response.status)
    }

    try {
      return await response.json()
    } catch {
      throw new APIError('Wally’s API response ended before valid JSON arrived.')
    }
  }

  private projectKeys = new Map<string, string>()

  saveProjectKey(appId: string, key: string) {
    this.projectKeys.set(appId, key)
    try { localStorage.setItem(`wally:project-key:${appId}`, key) } catch {}
  }

  getProjectKey(appId: string): string | undefined {
    let key = this.projectKeys.get(appId)
    try { key ??= localStorage.getItem(`wally:project-key:${appId}`) ?? undefined } catch {}
    return key
  }

  private projectHeaders(appId: string): Record<string, string> {
    const key = this.getProjectKey(appId)
    return key ? { 'X-Wally-Project-Key': key } : {}
  }

  async listAssets(appId: string): Promise<ProjectAsset[]> {
    return this.request(`/api/apps/${appId}/assets`, { headers: this.projectHeaders(appId), cache: 'no-store' })
  }

  async uploadAsset(appId: string, file: File): Promise<ProjectAsset> {
    const query = new URLSearchParams({ name: file.name })
    return this.request(`/api/apps/${appId}/assets?${query}`, {
      method: 'POST', headers: this.projectHeaders(appId), body: file,
    })
  }

  async updateAsset(appId: string, asset: ProjectAsset, name: string, kind: ProjectAsset['kind']): Promise<ProjectAsset> {
    return this.request(`/api/apps/${appId}/assets/${asset.id}`, {
      method: 'PATCH', headers: { ...this.projectHeaders(appId), 'If-Match': `"${asset.revision}"` }, body: JSON.stringify({ name, kind }),
    })
  }

  async deleteAsset(appId: string, asset: ProjectAsset, confirm: boolean): Promise<{ removed: boolean }> {
    return this.request(`/api/apps/${appId}/assets/${asset.id}?confirm_referenced=${confirm}`, {
      method: 'DELETE', headers: { ...this.projectHeaders(appId), 'If-Match': `"${asset.revision}"` },
    })
  }

  async replaceAsset(appId: string, versionId: string, asset: ProjectAsset, file: File): Promise<{ edit: WorkspaceTurn | null }> {
    const query = new URLSearchParams({ filename: file.name, base_version_id: versionId })
    return this.request(`/api/apps/${appId}/assets/${asset.id}?${query}`, {
      method: 'PUT', headers: { ...this.projectHeaders(appId), 'If-Match': `"${asset.revision}"` }, body: file,
    })
  }

  async assetContent(appId: string, asset: ProjectAsset, signal?: AbortSignal): Promise<Blob> {
    const response = await fetch(`${this.baseURL}/api/apps/${appId}/assets/${asset.id}/content`, {
      headers: this.projectHeaders(appId), cache: 'no-store', signal,
    })
    if (!response.ok) {
      throw new APIError('Wally couldn’t open this asset.', response.status)
    }
    return response.blob()
  }

  private async connectionError(): Promise<Error> {
    const url = this.baseURL ? `${this.baseURL}/health` : '/api/health'
    try {
      const response = await fetch(url, {
        cache: 'no-store',
        signal: AbortSignal.timeout(3000),
      })
      if (response.ok && (await response.json()).status === 'ok') {
        return new Error('Wally’s backend is reachable. The browser lost this request before it got a response. Try again.')
      }
      if (!this.baseURL && response.status === 404) {
        return new Error('This address does not have a Wally API route. Open http://localhost:3000 and try again.')
      }
      return new Error(`Wally’s API health check returned HTTP ${response.status}. Check the frontend and backend terminals.`)
    } catch {
      return new Error('The browser could not reach Wally’s API health check. Reload the page and try again.')
    }
  }

  // Generation endpoints
  async getStyles(): Promise<StylePreset[]> {
    return this.request('/api/generation/styles')
  }

  async clarify(request: ClarificationRequest, cancel: AbortSignal): Promise<ClarificationResponse> {
    return this.request('/api/generation/clarify', {
      method: 'POST',
      body: JSON.stringify(request),
      signal: AbortSignal.any([cancel, AbortSignal.timeout(28000)]),
    })
  }

  async generateCode(request: GenerateRequest): Promise<GenerationResponse> {
    const jobId = Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) =>
      byte.toString(16).padStart(2, '0')
    ).join('')
    const endpoint = `/api/generation/jobs/${jobId}`
    let job = await this.generationJobRequest(endpoint, {
      method: 'PUT',
      body: JSON.stringify(request),
    })
    while (job.status === 'running') {
      await new Promise((resolve) => setTimeout(resolve, 1500))
      job = await this.generationJobRequest(endpoint)
    }
    if (!job.result) throw new Error('Wally finished the job without a generation result.')
    return job.result
  }

  private async generationJobRequest(endpoint: string, options?: RequestInit): Promise<GenerationJob> {
    for (let attempt = 0; ; attempt++) {
      try {
        return await this.request<GenerationJob>(endpoint, {
          ...options,
          cache: 'no-store',
          signal: AbortSignal.timeout(8000),
        })
      } catch (error) {
        const transient = error instanceof APIError &&
          (error.status === undefined || [500, 502, 503, 504].includes(error.status))
        if (!transient || attempt >= 4) throw error
        await new Promise((resolve) => setTimeout(resolve, 1000 * (attempt + 1)))
      }
    }
  }

  async createPreview(request: {
    app_name: string
    generated_code: string
    provider?: string
    api_key?: string
  }): Promise<{ id: string }> {
    return this.request('/api/previews', {
      method: 'POST',
      body: JSON.stringify(request),
      signal: AbortSignal.timeout(8000),
    })
  }

  async getPreview(id: string): Promise<{
    status: 'pending' | 'ready' | 'unavailable'
    message?: string | null
    text_ranges?: PreviewTextRange[] | null
    visual_widgets?: Record<string, VisualWidget> | null
    visual_map_needs_refresh?: boolean
    live?: boolean
    generated_code?: string | null
    can_retry?: boolean
  }> {
    return this.request(`/api/previews/${id}`, {
      cache: 'no-store',
      signal: AbortSignal.timeout(8000),
    })
  }

  getPreviewURL(id: string): string {
    return `${this.baseURL}/api/previews/${id}/index.html`
  }

  // App endpoints
  async createApp(request: CreateAppRequest): Promise<App> {
    const app = await this.request<App>('/api/apps', {
      method: 'POST',
      body: JSON.stringify(request),
    })
    if (app.project_key) this.saveProjectKey(app.id, app.project_key)
    return app
  }

  async listApps(userId: string): Promise<App[]> {
    return this.request<App[]>(`/api/apps?user_id=${userId}`)
  }

  async getApp(appId: string): Promise<App> {
    return this.request<App>(`/api/apps/${appId}`, { headers: this.projectHeaders(appId) })
  }

  async getAppProject(appId: string, revisionId: string): Promise<FlutterProject> {
    return this.request(`/api/apps/${appId}/project?revision_id=${encodeURIComponent(revisionId)}`, { cache: 'no-store', headers: this.projectHeaders(appId) })
  }

  async downloadAppSource(appId: string, revisionId: string): Promise<Blob> {
    const query = new URLSearchParams({ revision_id: revisionId })
    const result = await fetch(`${this.baseURL}/api/apps/${appId}/source.zip?${query}`, {
      headers: this.projectHeaders(appId),
    })
    if (!result.ok) throw new APIError('Wally couldn’t download the source archive.', result.status)
    return result.blob()
  }

  async syncAppToGitHub(appId: string, revisionId: string, repository: string, branch: string, token: string):
    Promise<{ sha: string; folder: string; changed: boolean }> {
    return this.request(`/api/apps/${appId}/github-sync`, {
      method: 'POST', headers: this.projectHeaders(appId),
      body: JSON.stringify({ revision_id: revisionId, repository, branch, token }),
    })
  }

  async getAppWorkspace(appId: string): Promise<AppWorkspace> {
    return this.request(`/api/apps/${appId}/workspace`, { cache: 'no-store', signal: AbortSignal.timeout(8000), headers: this.projectHeaders(appId) })
  }

  async submitWorkspaceEdit(appId: string, request: WorkspaceEditRequest): Promise<WorkspaceTurn> {
    return this.request(`/api/apps/${appId}/edits`, {
      headers: this.projectHeaders(appId),
      method: 'POST',
      body: JSON.stringify(request),
      signal: AbortSignal.timeout(10000),
    })
  }

  async refineApp(appId: string, request: RefineAppRequest): Promise<GenerationResponse> {
    return this.request<GenerationResponse>(`/api/apps/${appId}/refine`, {
      headers: this.projectHeaders(appId),
      method: 'PUT',
      body: JSON.stringify(request),
    })
  }

  async saveAppSource(appId: string, request: SaveAppSourceRequest): Promise<App> {
    return this.request(`/api/apps/${appId}/source`, {
      headers: this.projectHeaders(appId),
      method: 'PUT',
      body: JSON.stringify(request),
    })
  }

  async deleteApp(appId: string): Promise<{ message: string }> {
    return this.request(`/api/apps/${appId}`, {
      headers: this.projectHeaders(appId),
      method: 'DELETE',
    })
  }

  // Build endpoints
  async createBuild(request: BuildRequest): Promise<Build> {
    return this.request<Build>('/api/builds', {
      headers: this.projectHeaders(request.app_id),
      method: 'POST',
      body: JSON.stringify(request),
    })
  }

  async getBuild(buildId: string): Promise<Build> {
    return this.request<Build>(`/api/builds/${buildId}`)
  }

  async getBuildProject(buildId: string): Promise<FlutterProject> {
    return this.request(`/api/builds/${buildId}/project`, { cache: 'no-store' })
  }

  async getBuildLogs(buildId: string): Promise<{ build_log: string; error_log: string }> {
    return this.request(`/api/builds/${buildId}/logs`)
  }

  getDownloadURL(buildId: string): string {
    return `${this.baseURL}/api/builds/${buildId}/download`
  }
}

export const apiClient = new APIClient()
