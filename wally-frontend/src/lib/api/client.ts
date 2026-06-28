import { API_BASE_URL } from '../constants'
import type {
  GenerateRequest,
  GenerationResponse,
  CreateAppRequest,
  RefineAppRequest,
  BuildRequest,
  App,
  Build,
} from './types'

type GenerationJob = {
  status: 'running' | 'completed'
  result: GenerationResponse | null
}

class APIError extends Error {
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
          'Content-Type': 'application/json',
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

  // App endpoints
  async createApp(request: CreateAppRequest): Promise<App> {
    return this.request<App>('/api/apps', {
      method: 'POST',
      body: JSON.stringify(request),
    })
  }

  async listApps(userId: string): Promise<App[]> {
    return this.request<App[]>(`/api/apps?user_id=${userId}`)
  }

  async getApp(appId: string): Promise<App> {
    return this.request<App>(`/api/apps/${appId}`)
  }

  async refineApp(appId: string, request: RefineAppRequest): Promise<GenerationResponse> {
    return this.request<GenerationResponse>(`/api/apps/${appId}/refine`, {
      method: 'PUT',
      body: JSON.stringify(request),
    })
  }

  async deleteApp(appId: string): Promise<{ message: string }> {
    return this.request(`/api/apps/${appId}`, {
      method: 'DELETE',
    })
  }

  // Build endpoints
  async createBuild(request: BuildRequest): Promise<Build> {
    return this.request<Build>('/api/builds', {
      method: 'POST',
      body: JSON.stringify(request),
    })
  }

  async getBuild(buildId: string): Promise<Build> {
    return this.request<Build>(`/api/builds/${buildId}`)
  }

  async getBuildLogs(buildId: string): Promise<{ build_log: string; error_log: string }> {
    return this.request(`/api/builds/${buildId}/logs`)
  }

  getDownloadURL(buildId: string): string {
    return `${this.baseURL}/api/builds/${buildId}/download`
  }
}

export const apiClient = new APIClient()
