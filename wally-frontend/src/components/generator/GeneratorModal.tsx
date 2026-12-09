'use client'

import { useEffect, useMemo, useRef, useState, type CSSProperties } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Input } from '@/components/ui/Input'
import { Select } from '@/components/ui/Select'
import { Textarea } from '@/components/ui/Textarea'
import { APIError, apiClient } from '@/lib/api/client'
import { useBuild, useBuildLogs, useCreateApp, useCreateBuild, useGenerateCode } from '@/lib/api/hooks'
import type {
  ClarificationQuestion, LLMProvider, ProjectAsset, RequirementAnswer, StyleSelection, VisualOperation, VisualWidget, WorkspaceEditRequest,
} from '@/lib/api/types'
import { BUILD_STATUS_COLORS, BUILD_STATUS_LABELS, LLM_PROVIDERS } from '@/lib/constants'
import { FlutterPreview, useFlutterPreview } from './FlutterPreview'
import { ProjectSourceView, type SourceDraft } from './ProjectSourceView'
import { ClarificationPanel } from './ClarificationPanel'
import { StyleGallery } from './StyleGallery'
import { AssetPanel } from './AssetPanel'

const USER_ID = process.env.NEXT_PUBLIC_DEMO_USER_ID || 'user-demo-001'
const PROMPT_MAX_LENGTH = 2000
const PROMPT_MAX_HEIGHT = 176
const PROMPT_MIN_HEIGHT = 88
const DEFAULT_CHAT_WIDTH = 35
const MIN_CHAT_WIDTH = 30
const MAX_CHAT_WIDTH = 60
const NO_ASSETS: ProjectAsset[] = []
const NO_WIDGETS: Record<string, VisualWidget> = {}

type ComposerSelection = NonNullable<WorkspaceEditRequest['selection']> & {
  type: string
  preview: string
  version: string
}

function assetMention(name: string) {
  const escaped = name.replace(/[.*+?^$\{\}()|[\]\\]/g, '\\$&')
  return new RegExp(`(?<![\\w@])@(?:"${escaped}"|“${escaped}”|${escaped}(?![\\w-]|\\.[\\w]))`, 'gi')
}

type ChatMessage = { prompt: string; status: 'pending' | 'success' | 'error'; reply: string }

const tabClass = (active: boolean) =>
  'inline-flex items-center justify-center gap-2 rounded-xl px-3 py-2 text-sm font-semibold transition-colors sm:px-4 ' +
  (active ? 'bg-[#804925] text-white shadow-sm' : 'text-clay-900 hover:bg-white/50')

const iconPaths = {
  attach: 'M8 13.5l6.2-6.2a2 2 0 0 1 2.8 2.8L9 18a3.5 3.5 0 0 1-5-5l8.5-8.5a5 5 0 0 1 7 7l-8 8',
  build: 'M6 4l14 8-14 8z',
  chat: 'M20 11.5a7.5 7.5 0 0 1-7.5 7.5H5l1.5-3A7.5 7.5 0 1 1 20 11.5Z',
  close: 'm6 6 12 12M18 6 6 18',
  code: 'm8 7-5 5 5 5m8-10 5 5-5 5',
  download: 'M12 3v12m-4-4 4 4 4-4M5 16v4h14v-4',
  edit: 'm14 6 4 4M5 19l4-.8L20 7l-4-4L5 14.2 4 19z',
  phone: 'M8 3h8a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2Zm3 15h2',
  send: 'm3 5 18 7-18 7 4-7-4-7Zm4 7h14',
  user: 'M15.5 7.5a3.5 3.5 0 1 1-7 0 3.5 3.5 0 0 1 7 0ZM5 20v-2a5 5 0 0 1 5-5h4a5 5 0 0 1 5 5v2',
  wally: 'M12 20V4m0 10C5 14 3 9 4 5c5 0 8 3 8 8m0 1c7 0 9-5 8-9-5 0-8 3-8 8',
}

function BuilderIcon({ name, className = 'h-4 w-4' }: { name: keyof typeof iconPaths; className?: string }) {
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7"
      strokeLinecap="round" strokeLinejoin="round" className={className}>
      <path d={iconPaths[name]} />
    </svg>
  )
}

type BuilderProps = {
  onClose: () => void
  initialAppId?: string
  onAppOpen?: (id: string) => void
  initialPrompt?: string
  initialStyle?: StyleSelection
}

type PendingPrompt = {
  request: string
  styleId: string | null
  questions: ClarificationQuestion[]
  credentials: { provider: LLMProvider; api_key: string }
}
type WorkspaceSession = {
  prompt: string
  appName: string
  provider: LLMProvider
  style: StyleSelection
  tab: 'Preview' | 'Code'
  mobilePanel: 'Chat' | 'Workspace'
  chatWidth: number
  route: string
  editMode: boolean
  selectedWidget?: string
  sourcePath: string
  sourceDraft?: SourceDraft
  apk?: { id: string; revisionId: string }
  lastAction?: { id: string; base: string; action: WorkspaceEditRequest['action'] }
}

const workspaceSessionKey = (id?: string) => `wally:workspace:${id ? `app:${id}` : 'draft'}`

export default function GeneratorModal({ open, ...props }: BuilderProps & { open: boolean }) {
  return open ? <BuilderWorkspace {...props} /> : null
}

function BuilderWorkspace({ onClose, initialAppId, onAppOpen, initialPrompt = '', initialStyle = 'auto' }: BuilderProps) {
  const [appName, setAppName] = useState('')
  const [provider, setProvider] = useState<LLMProvider>('openai')
  const [apiKey, setApiKey] = useState('')
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [prompt, setPrompt] = useState(initialAppId ? '' : initialPrompt)
  const [style, setStyle] = useState<StyleSelection>(initialStyle)
  const [clarification, setClarification] = useState<PendingPrompt>()
  const [analyzing, setAnalyzing] = useState(false)
  const [initialMessage, setInitialMessage] = useState<ChatMessage>()
  const [appId, setAppId] = useState(initialAppId)
  const [displayedId, setDisplayedId] = useState<string>()
  const [failedPreview, setFailedPreview] = useState<string>()
  const [previewAttempts, setPreviewAttempts] = useState<Record<string, number>>({})
  const [submittingAction, setSubmitting] = useState(false)
  const [restoreId, setRestoreId] = useState('')
  const [versionsOpen, setVersionsOpen] = useState(false)
  const [tab, setTab] = useState<'Preview' | 'Code'>('Preview')
  const [mobilePanel, setMobilePanel] = useState<'Chat' | 'Workspace'>('Chat')
  const [chatWidth, setChatWidth] = useState(DEFAULT_CHAT_WIDTH)
  const [resizing, setResizing] = useState(false)
  const [actionError, setActionError] = useState<string>()
  const [editMode, setEditMode] = useState(false)
  const [selectedWidget, setSelectedWidget] = useState<string>()
  const [assetsOpen, setAssetsOpen] = useState(false)
  const [attachmentsOpen, setAttachmentsOpen] = useState(false)
  const [attachedAssets, setAttachedAssets] = useState<string[]>([])
  const [widgetContext, setWidgetContext] = useState<ComposerSelection>()
  const [cursor, setCursor] = useState(0)
  const [mentionIndex, setMentionIndex] = useState(0)
  const [projectKey, setProjectKey] = useState('')
  const [keyCopied, setKeyCopied] = useState(false)
  const [unlockOpen, setUnlockOpen] = useState(false)
  const [sourceTarget, setSourceTarget] = useState<{ path: string; line: number }>()
  const [sourcePath, setSourcePath] = useState('lib/main.dart')
  const [sourceDraft, setSourceDraft] = useState<SourceDraft>()
  const [lastAction, setLastAction] = useState<WorkspaceSession['lastAction']>()
  const [apk, setApk] = useState<WorkspaceSession['apk']>()
  const [currentRoute, setCurrentRoute] = useState('')
  const [sessionRestored, setSessionRestored] = useState(false)
  const openingAppId = useRef(initialAppId)
  const mounted = useRef(false)
  const submitting = useRef(false)
  const analysisRequest = useRef<{ pending: PendingPrompt; controller: AbortController }>()
  const requestedPreview = useRef<string>()
  const requestedMap = useRef<string>()
  const requestedLive = useRef<string>()
  const initialCredentials = useRef<{provider: LLMProvider; api_key: string}>()
  const conversation = useRef<HTMLDivElement>(null)
  const promptRef = useRef<HTMLTextAreaElement>(null)
  const composerRef = useRef<HTMLTextAreaElement>(null)
  const split = useRef<HTMLDivElement>(null)
  const drag = useRef<{ pointer: number; start: number; containerWidth: number; chatWidth: number }>()

  const queryClient = useQueryClient()
  const generate = useGenerateCode()
  const createApp = useCreateApp()
  const createBuild = useCreateBuild()
  const workspace = useQuery({
    queryKey: ['app-workspace', appId],
    queryFn: () => apiClient.getAppWorkspace(appId!),
    enabled: !!appId,
    refetchInterval: (query) => query.state.data?.active ? 2000 : false,
    refetchOnWindowFocus: true,
  })
  const info = workspace.data
  const active = info?.active
  const version = info && { appId: info.id, id: info.version_id, previewId: info.preview_id }
  const assets = useQuery({
    queryKey: ['project-assets', appId],
    queryFn: () => apiClient.listAssets(appId!),
    enabled: !!version,
    retry: (count, error) => count < 1 && !(error instanceof APIError && error.status === 403),
  })
  const library = assets.data ?? NO_ASSETS
  const referenced = library.filter((asset) => attachedAssets.includes(asset.id) || assetMention(asset.name).test(prompt))
  const pendingMention = /(?:^|[\s(])(@"[^"\n]*|@[\w.-]*)$/.exec(prompt.slice(0, cursor))?.[1]
  const matchingAssets = pendingMention && !library.some((asset) => assetMention(asset.name).test(pendingMention))
    ? library.filter((asset) => asset.name.toLowerCase().includes(pendingMention.replace(/^@"?/, '').toLowerCase())).slice(0, 8)
    : NO_ASSETS
  const preview = useFlutterPreview(version?.previewId ?? undefined)
  const currentPreview = useFlutterPreview(displayedId, editMode && !info?.visual_map_failed)
  const updatingFrame = !!displayedId && !!version?.previewId && displayedId !== version.previewId
  const messages = useMemo<ChatMessage[]>(() => info ? [
    { prompt: info.original_prompt, status: 'success', reply: 'Your app was created.' },
    ...info.history.map((entry): ChatMessage => ({
      prompt: entry.prompt,
      status: entry.status === 'queued' || entry.status === 'working' ? 'pending' : entry.status,
      reply: workspace.isError && entry.id === active?.id ? 'Reconnecting to check this request…' : entry.reply,
    })),
  ] : initialMessage ? [initialMessage] : [], [info?.original_prompt, info?.history, initialMessage, workspace.isError, active?.id])
  const build = useBuild(apk?.id ?? null)
  const buildStatus = build.data?.status
  const logs = useBuildLogs(buildStatus === 'FAILED' ? apk?.id ?? null : null)

  const busy = submittingAction || analyzing || !!active || createBuild.isPending
  const building = !!apk && (!buildStatus ? !build.error : ['PENDING', 'QUEUED', 'BUILDING'].includes(buildStatus))
  const dirtyCode = !!sourceDraft && sourceDraft.text !== sourceDraft.original
  const canSend = !busy && !clarification && !dirtyCode && (!appId || !!version)
  const lastTurn = info?.history.find((entry) => entry.id === lastAction?.id)
  const visualWidgets = currentPreview.data?.visual_widgets
  const mapNeedsRefresh = currentPreview.data?.visual_map_needs_refresh
  const mapError = mapNeedsRefresh ? info?.visual_map_failed : undefined
  const staleContext = !!widgetContext && (
    widgetContext.version !== version?.id || widgetContext.preview !== version?.previewId
  )
  const canEditFrame = !!version?.previewId && !!displayedId && !updatingFrame
  const name = info?.name || appName.trim() || 'My Wally App'
  const credentials = { provider, api_key: apiKey.trim() }

  useEffect(() => {
    try {
      const saved = window.sessionStorage.getItem(workspaceSessionKey(openingAppId.current))
      if (!saved) return
      const session = JSON.parse(saved) as WorkspaceSession
      setPrompt((current) => current || session.prompt || '')
      if (session.appName) setAppName(session.appName)
      if (LLM_PROVIDERS.some(({ value }) => value === session.provider)) setProvider(session.provider)
      setStyle((current) => current === 'auto' ? session.style ?? current : current)
      if (session.tab === 'Code') setTab('Code')
      if (session.mobilePanel === 'Workspace') setMobilePanel('Workspace')
      if (Number.isFinite(session.chatWidth)) resizeChat(session.chatWidth)
      if (session.route?.startsWith('#/') && session.route.length <= 1000) setCurrentRoute(session.route)
      if (session.editMode === true) setEditMode(true)
      setSelectedWidget(session.selectedWidget)
      if (session.sourcePath) setSourcePath(session.sourcePath)
      setSourceDraft(session.sourceDraft)
      setApk(session.apk)
      setLastAction(session.lastAction)
    } catch {
      // The workspace can still load when browser storage is unavailable.
    } finally {
      setSessionRestored(true)
    }
  }, [])

  useEffect(() => {
    if (!sessionRestored) return
    const session: WorkspaceSession = {
      prompt, appName, provider, style, tab, mobilePanel, chatWidth, route: currentRoute,
      editMode, selectedWidget, sourcePath, sourceDraft, apk, lastAction,
    }
    try {
      window.sessionStorage.setItem(workspaceSessionKey(appId), JSON.stringify(session))
    } catch {
      // An unavailable or full browser store does not block editing.
    }
  }, [sessionRestored, appId, prompt, appName, provider, style, tab, mobilePanel, chatWidth, currentRoute,
    editMode, selectedWidget, sourcePath, sourceDraft, apk, lastAction])

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      analysisRequest.current?.controller.abort()
    }
  }, [])

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    const previousOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    document.addEventListener('keydown', onKey)
    return () => {
      document.body.style.overflow = previousOverflow
      document.removeEventListener('keydown', onKey)
    }
  }, [onClose])

  useEffect(() => {
    const panel = conversation.current
    if (panel) panel.scrollTop = settingsOpen || versionsOpen ? 0 : panel.scrollHeight
  }, [messages, mobilePanel, settingsOpen, versionsOpen, clarification])

  useEffect(() => {
    const input = promptRef.current
    if (!input) return
    input.style.height = 'auto'
    input.style.height = `${Math.max(PROMPT_MIN_HEIGHT, Math.min(PROMPT_MAX_HEIGHT, input.scrollHeight))}px`
    input.style.overflowY = input.scrollHeight > PROMPT_MAX_HEIGHT ? 'auto' : 'hidden'
  }, [prompt])

  function resizeChat(width: number) {
    setChatWidth(Math.max(MIN_CHAT_WIDTH, Math.min(MAX_CHAT_WIDTH, Math.round(width))))
  }

  function finishResize(pointer: number) {
    if (drag.current?.pointer !== pointer) return
    drag.current = undefined
    setResizing(false)
  }

  async function queueProjectAction(
    request: Omit<WorkspaceEditRequest, 'id' | 'base_version_id'>,
    baseVersionId = version?.id,
    targetAppId = version?.appId,
  ) {
    if (!targetAppId || !baseVersionId || submitting.current) return false
    submitting.current = true
    setSubmitting(true)
    setActionError(undefined)
    const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) =>
      byte.toString(16).padStart(2, '0'),
    ).join('')
    try {
      const turn = await apiClient.submitWorkspaceEdit(targetAppId, { ...request, id, base_version_id: baseVersionId })
      setLastAction({ id: turn.id, base: baseVersionId, action: request.action })
      if (request.action !== 'visual') setSelectedWidget(undefined)
      return true
    } catch (error) {
      setActionError(error instanceof Error ? error.message : 'Wally couldn’t start this request.')
      return false
    } finally {
      await queryClient.invalidateQueries({ queryKey: ['app-workspace', targetAppId] })
      submitting.current = false
      setSubmitting(false)
    }
  }

  useEffect(() => {
    if (!version || version.previewId || active || info?.preview_failed || submitting.current ||
        requestedPreview.current === version.id) return
    requestedPreview.current = version.id
    void queueProjectAction({
      action: 'preview',
      ...(initialCredentials.current ?? {}),
    }, version.id, version.appId)
    initialCredentials.current = undefined
  }, [version?.id, version?.previewId, active, info?.preview_failed])

  useEffect(() => {
    if (lastTurn?.status === 'success' && version?.id !== lastAction?.base) {
      setWidgetContext((context) => context?.version === lastAction?.base ? undefined : context)
      if (lastAction?.action === 'edit') setAttachedAssets([])
    }
    if (lastTurn?.status === 'success' && lastAction?.action === 'code') {
      setSourceDraft((draft) => draft?.revisionId === lastAction.base ? undefined : draft)
    }
  }, [lastTurn?.status, lastAction, version?.id])

  function openComposer() {
    setMobilePanel('Chat')
    requestAnimationFrame(() => composerRef.current?.focus())
  }

  function attachAsset(asset: ProjectAsset) {
    if (!referenced.some((entry) => entry.id === asset.id) && referenced.length >= 8) {
      setActionError('Attach up to eight assets at a time.')
      return
    }
    setAttachedAssets((current) => current.includes(asset.id) ? current : [...current, asset.id])
    setAttachmentsOpen(false)
    openComposer()
  }

  function chooseMention(asset: ProjectAsset) {
    if (!pendingMention) return
    const mention = asset.name.includes(' ') ? `@"${asset.name}" ` : `@${asset.name} `
    const start = cursor - pendingMention.length
    setPrompt(prompt.slice(0, start) + mention + prompt.slice(cursor))
    setCursor(start + mention.length)
    setMentionIndex(0)
    requestAnimationFrame(() => {
      composerRef.current?.focus()
      composerRef.current?.setSelectionRange(start + mention.length, start + mention.length)
    })
  }

  async function refreshAssets() {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ['project-assets', appId] }),
      queryClient.invalidateQueries({ queryKey: ['app-workspace', appId] }),
    ])
  }

  useEffect(() => {
    if (version?.id) void queryClient.invalidateQueries({ queryKey: ['project-assets', appId] })
  }, [version?.id, appId, queryClient])

  async function unlockProject() {
    if (!appId || !projectKey.trim()) return
    apiClient.saveProjectKey(appId, projectKey.trim())
    setProjectKey('')
    setUnlockOpen(false)
    await refreshAssets()
  }

  async function sendPrompt() {
    const request = prompt.trim()
    if (!request || !canSend || submitting.current) return
    if (staleContext) {
      setActionError('Select the widget in the current preview or remove its context chip.')
      return
    }
    setActionError(undefined)
    if (!appId && request.length < 10) {
      setActionError('Describe your app in at least 10 characters.')
      return
    }
    if (credentials.api_key.length < 10 && !widgetContext) {
      setSettingsOpen(true)
      setActionError('Enter an API key to continue.')
      return
    }
    setSettingsOpen(false)
    if (version) {
      setPrompt('')
      const accepted = await queueProjectAction({
        action: 'edit', prompt: request, ...credentials,
        asset_ids: referenced.map((asset) => asset.id),
        ...(widgetContext ? {
          preview_id: widgetContext.preview,
          selection: { widget: widgetContext.widget, scope: widgetContext.scope, repeated: widgetContext.repeated, use_site: widgetContext.use_site },
        } : {}),
      }, version.id, version.appId)
      if (!accepted) setPrompt(request)
      else setAttachedAssets(referenced.map((asset) => asset.id))

      return
    }
    submitting.current = true
    setAnalyzing(true)
    const pending: PendingPrompt = {
      request, credentials,
      styleId: style !== 'auto' ? style : null,
      questions: [],
    }
    const controller = new AbortController()
    analysisRequest.current = { pending, controller }
    try {
      const result = await apiClient.clarify({
        prompt: request, ...credentials, style,
      }, controller.signal)
      if (result.available) {
        pending.styleId = pending.styleId ?? result.style_id
        pending.questions = result.questions
      }
    } catch {
      // The existing generation flow remains available if analysis is offline.
    }
    if (!mounted.current || analysisRequest.current?.controller !== controller) return
    analysisRequest.current = undefined
    submitting.current = false
    setAnalyzing(false)
    if (pending.questions.length) {
      setClarification(pending)
      return
    }
    await generateFromPrompt(pending, [])
  }

  function skipAnalysis() {
    const current = analysisRequest.current
    if (!current) return
    analysisRequest.current = undefined
    current.controller.abort()
    submitting.current = false
    setAnalyzing(false)
    void generateFromPrompt(current.pending, [])
  }

  function finishClarification(answers: RequirementAnswer[]) {
    if (!clarification || submitting.current) return
    const pending = clarification
    setClarification(undefined)
    void generateFromPrompt(pending, answers)
  }

  async function generateFromPrompt(pending: PendingPrompt, answers: RequirementAnswer[]) {
    const { request, credentials: requestedCredentials, styleId } = pending

    const requirements = { style_id: styleId, answers }
    submitting.current = true
    setSubmitting(true)
    setInitialMessage({ prompt: request, status: 'pending', reply: 'Generating your app…' })
    try {
      const result = await generate.mutateAsync({
        prompt: request, user_id: USER_ID, requirements, ...requestedCredentials,
      })
      if (!result.success || !result.generated_code) {
        throw new Error(result.errors.join('\n') || 'Wally couldn’t generate this app. Try rephrasing your request.')
      }
      const app = await createApp.mutateAsync({
        name,
        description: '',
        prompt: request,
        generated_code: result.generated_code,
        component_name: result.validation?.component_name ?? '',
        user_id: USER_ID,
        requirements,
      })
      if (!mounted.current) return
      try {
        window.sessionStorage.removeItem(workspaceSessionKey())
      } catch {
        // The project is saved even if the local draft cannot be cleared.
      }
      setPrompt('')
      initialCredentials.current = requestedCredentials
      setAppId(app.id)
      onAppOpen?.(app.id)
      setMobilePanel('Workspace')
    } catch (error) {
      setInitialMessage({
        prompt: request, status: 'error',
        reply: error instanceof Error ? error.message : 'Wally couldn’t complete this request.',
      })
    } finally {
      submitting.current = false
      setSubmitting(false)
    }
  }

  function prepareEditorMap() {
    if (!displayedId || !canEditFrame || !canSend) return
    requestedMap.current = displayedId
    void queueProjectAction({ action: 'map', preview_id: displayedId })
  }

  useEffect(() => {
    if (displayedId && displayedId === version?.previewId && currentPreview.data?.status === 'unavailable') {
      void workspace.refetch()
    }
  }, [displayedId, version?.previewId, currentPreview.data?.status])

  useEffect(() => {
    if (editMode && canEditFrame && canSend && version && info?.live_preview_available &&
        !info.live_preview_failed && currentPreview.data?.status === 'ready' &&
        !currentPreview.data.live && requestedLive.current !== version.id) {
      requestedLive.current = version.id
      void queueProjectAction({ action: 'live' })
      return
    }
    if (editMode && mapNeedsRefresh && !mapError && requestedMap.current !== displayedId) {
      prepareEditorMap()
    }
  }, [editMode, mapNeedsRefresh, mapError, displayedId, canEditFrame, canSend, version?.id,
    info?.live_preview_available, info?.live_preview_failed, currentPreview.data?.status, currentPreview.data?.live])

  function toggleVisualMode() {
    if (editMode) {
      setEditMode(false)
      setSelectedWidget(undefined)
    } else if (canEditFrame && !busy && !dirtyCode) {
      setEditMode(true)
      if (visualWidgets == null) void currentPreview.refetch()
    }
  }

  function applyVisual(operation: VisualOperation) {
    if (!version?.previewId || !canEditFrame || !canSend) return
    if (operation.operation !== 'property' && operation.operation !== 'resize') setSelectedWidget(undefined)
    void queueProjectAction({ action: 'visual', preview_id: version.previewId, visual: operation })
  }

  function saveCode(draft: SourceDraft) {
    if (busy || draft.revisionId !== version?.id) return
    void queueProjectAction({ action: 'code', path: draft.path, source: draft.text })
  }

  async function startBuild() {
    if (!version || !canSend || building) return
    setActionError(undefined)
    try {
      const result = await createBuild.mutateAsync({
        app_id: version.appId,
        user_id: USER_ID,
        version: '1.0.0',
        project_version_id: version.id,
        ...credentials,
      })
      setApk({ id: result.id, revisionId: version.id })
    } catch (error) {
      setActionError(error instanceof Error ? error.message : 'Wally couldn’t start the APK build.')
      await workspace.refetch()
    }
  }

  if (!appId && !initialMessage) {
    return (
      <div
        className="fixed inset-0 z-50 flex items-center justify-center p-4 sm:p-6"
        role="dialog"
        aria-modal="true"
        aria-label="Wally generator"
      >
        {/* Backdrop */}
        <div
          className="absolute inset-0 bg-ink-900/50 backdrop-blur-sm animate-fade-in"
          onClick={onClose}
        />

        {/* Panel */}
        <div className="relative w-full max-w-2xl paper-card animate-slide-up max-h-[90vh] flex flex-col overflow-hidden">
          {/* Header */}
          <div className="flex items-center justify-between px-6 pt-5 pb-4 border-b border-earth-200/60">
            <div className="flex items-center gap-2">
              <span className="font-display text-xl font-bold text-clay-900">Wally</span>
              <span className="text-xs text-ink-400 font-serif italic">AI app generator</span>
            </div>
            <button
              type="button"
              onClick={onClose}
              aria-label="Close"
              className="w-8 h-8 rounded-full flex items-center justify-center text-ink-400 hover:text-clay-800 hover:bg-earth-100 transition-colors"
            >
              <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                <path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
              </svg>
            </button>
          </div>

          {/* Steps indicator */}
          <div className="flex items-center gap-3 px-6 pt-4">
            {['Describe', 'Review', 'Build'].map((label, index) => (
              <div key={label} className="flex items-center gap-3 flex-1">
                <div className="flex items-center gap-2">
                  <span
                    className={`w-6 h-6 rounded-full flex items-center justify-center text-xs font-semibold transition-colors ${
                      index === 0 ? 'bg-clay-600 text-white' : 'bg-earth-200 text-ink-400'
                    }`}
                  >
                    {index + 1}
                  </span>
                  <span className={`text-xs font-medium ${index === 0 ? 'text-clay-800' : 'text-ink-400'}`}>
                    {label}
                  </span>
                </div>
                {index < 2 && <div className="h-px flex-1 bg-earth-200" />}
              </div>
            ))}
          </div>

          {/* Body */}
          <div className="px-6 py-5 overflow-y-auto">
            {clarification ? (
              <ClarificationPanel questions={clarification.questions} onFinish={finishClarification}
                onCancel={() => setClarification(undefined)} finishLabel="Generate app" />
            ) : (
            <form onSubmit={(event) => { event.preventDefault(); void sendPrompt() }} className="space-y-4 animate-fade-in">
              <div>
                <label htmlFor="builder-prompt" className="block text-sm font-medium text-clay-900 mb-1.5">
                  What should we build?
                </label>
                <textarea
                  id="builder-prompt"
                  ref={promptRef}
                  value={prompt}
                  onChange={(e) => setPrompt(e.target.value)}
                  rows={3}
                  maxLength={PROMPT_MAX_LENGTH}
                  placeholder="e.g. A grocery planner with a weekly shopping list, a quick-add field, and a pantry screen…"
                  className="w-full rounded-xl border border-earth-300 bg-white/70 px-4 py-3 text-sm text-ink-900 placeholder:text-ink-300 focus:outline-none focus:ring-2 focus:ring-clay-400 focus:border-clay-400 transition-shadow resize-none min-h-[88px]"
                  disabled={analyzing}
                />
                <div className="mt-1 flex justify-end text-[11px] text-ink-400">
                  <span className="tabular-nums">
                    {prompt.length.toLocaleString()} / {PROMPT_MAX_LENGTH.toLocaleString()}
                  </span>
                </div>
              </div>

              <StyleGallery value={style} onChange={setStyle} disabled={analyzing} />

              <div className="grid sm:grid-cols-2 gap-4">
                <div>
                  <label htmlFor="builder-app-name" className="block text-sm font-medium text-clay-900 mb-1.5">App name</label>
                  <input
                    id="builder-app-name"
                    maxLength={100}
                    disabled={analyzing}
                    value={appName}
                    onChange={(e) => setAppName(e.target.value)}
                    placeholder="My Wally App"
                    className="w-full rounded-xl border border-earth-300 bg-white/70 px-4 py-2.5 text-sm text-ink-900 placeholder:text-ink-300 focus:outline-none focus:ring-2 focus:ring-clay-400 focus:border-clay-400 transition-shadow"
                  />
                </div>
                <div>
                  <label htmlFor="builder-model" className="block text-sm font-medium text-clay-900 mb-1.5">Model</label>
                  <select
                    id="builder-model"
                    disabled={analyzing}
                    value={provider}
                    onChange={(e) => setProvider(e.target.value as LLMProvider)}
                    className="w-full rounded-xl border border-earth-300 bg-white/70 px-3 py-2.5 text-sm text-ink-900 focus:outline-none focus:ring-2 focus:ring-clay-400 focus:border-clay-400 transition-shadow"
                  >
                    {LLM_PROVIDERS.map((p) => (
                      <option key={p.value} value={p.value}>
                        {p.label}
                      </option>
                    ))}
                  </select>
                </div>
              </div>

              <div>
                <label htmlFor="builder-api-key" className="block text-sm font-medium text-clay-900 mb-1.5">API key</label>
                <input
                  id="builder-api-key"
                  type="password"
                  disabled={analyzing}
                  value={apiKey}
                  onChange={(e) => setApiKey(e.target.value)}
                  placeholder="sk-…"
                  autoComplete="off"
                  className="w-full rounded-xl border border-earth-300 bg-white/70 px-4 py-2.5 text-sm text-ink-900 placeholder:text-ink-300 focus:outline-none focus:ring-2 focus:ring-clay-400 focus:border-clay-400 transition-shadow"
                />
                <p className="mt-1.5 text-xs text-ink-400">
                  Used for generation and follow-up requests in this builder session.
                </p>
              </div>

              {actionError && (
                <div role="alert" className="rounded-xl bg-red-50 border border-red-200 px-4 py-3 text-sm text-red-700 whitespace-pre-line animate-fade-in">
                  {actionError}
                </div>
              )}

              <button
                type="submit"
                disabled={analyzing}
                className="watercolor-btn w-full disabled:opacity-60 disabled:cursor-not-allowed disabled:hover:translate-y-0"
              >
                {analyzing ? 'Checking requirements…' : 'Generate code'}
              </button>
              {analyzing && (
                <button type="button" onClick={skipAnalysis} className="block w-full text-center text-xs text-clay-800 underline">
                  Continue without questions
                </button>
              )}
            </form>
            )}
          </div>
        </div>
      </div>
    )
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={`Wally Builder · ${name}`}
      className="fixed inset-0 z-50 flex h-[100dvh] gap-3 overflow-hidden bg-[#f9eee2] p-2 text-[#332016] sm:p-3"
    >
      <aside className="relative hidden w-44 shrink-0 flex-col gap-8 overflow-hidden rounded-2xl bg-gradient-to-br from-[#fff8ef] to-[#f2dbc4] p-4 xl:flex 2xl:w-52">
        <p className="flex items-center gap-2 whitespace-nowrap font-semibold tracking-tight text-[#472918]">
          <BuilderIcon name="wally" className="h-7 w-7 text-[#985e36]" />
          Wally Builder
        </p>
        <div aria-label="Builder controls" className="space-y-2">
          <button
            type="button"
            onClick={() => { setMobilePanel('Chat'); composerRef.current?.focus() }}
            className="flex w-full items-center gap-3 rounded-xl bg-[#8c5534] px-3 py-2.5 text-left text-sm font-semibold text-white hover:bg-[#754326]"
          >
            <BuilderIcon name="chat" /> Build workspace
          </button>
          <button
            type="button"
            aria-expanded={settingsOpen}
            onClick={() => { setMobilePanel('Chat'); setSettingsOpen(!settingsOpen) }}
            className="flex w-full items-center gap-3 rounded-xl px-3 py-2.5 text-left text-sm font-medium text-[#583823] hover:bg-white/60"
          >
            <BuilderIcon name="edit" /> Settings
          </button>
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="mb-2 flex shrink-0 items-center justify-between gap-2 rounded-xl border border-[#ead3bd] bg-[#fff8ef] p-2 lg:hidden">
          <div role="group" aria-label="Builder panel" className="flex min-w-0 gap-1 rounded-xl bg-[#f5e4d3] p-1">
            {(['Chat', 'Workspace'] as const).map((panel) => (
              <button key={panel} type="button" aria-pressed={mobilePanel === panel}
                onClick={() => setMobilePanel(panel)} className={tabClass(mobilePanel === panel)}>
                {panel}
              </button>
            ))}
          </div>
          <button type="button" aria-label="Close builder" onClick={onClose}
            className="grid h-9 w-9 shrink-0 place-items-center rounded-xl text-clay-800 hover:bg-[#f5e4d3]">
            <BuilderIcon name="close" />
          </button>
        </header>

        {(unlockOpen || (workspace.error instanceof APIError && workspace.error.status === 403)) && (
          <form className="mb-2 flex flex-wrap items-center gap-2 rounded-lg border border-[#ead3bd] bg-[#fff8ef] p-2 text-sm"
            onSubmit={(event) => { event.preventDefault(); void unlockProject() }}>
            <label className="flex min-w-0 flex-1 items-center gap-2">
              Project access key
              <input type="password" value={projectKey} autoComplete="off" onChange={(event) => setProjectKey(event.target.value)}
                className="min-w-0 flex-1 rounded border border-[#dec2a9] px-2 py-1" />
            </label>
            <button disabled={!projectKey.trim()} className={tabClass(true)}>Open project</button>
            {unlockOpen && <button type="button" className={tabClass(false)} onClick={() => setUnlockOpen(false)}>Close</button>}
          </form>
        )}
        {actionError && (
          <p role="alert" className="mb-2 shrink-0 rounded-xl border border-red-200 bg-red-50 px-4 py-2 text-sm text-red-800">
            {actionError}
          </p>
        )}

        <div
          ref={split}
          style={{ '--chat-width': `${chatWidth}%` } as CSSProperties}
          className={`grid min-h-0 flex-1 lg:grid-cols-[minmax(0,var(--chat-width))_12px_minmax(0,1fr)] ${resizing ? 'select-none' : ''}`}
        >
          <section id="builder-chat" aria-label="Builder chat"
            className={`${mobilePanel === 'Chat' ? 'flex' : 'hidden'} min-h-0 min-w-0 flex-col overflow-hidden rounded-2xl border border-[#ead3bd] bg-[#fff8ef] lg:flex`}>
            <header className="flex shrink-0 items-center gap-2 border-b border-[#edd9c7] px-4 py-4 sm:px-5">
              <h1 className="min-w-0 truncate font-sans text-lg font-semibold tracking-tight text-[#3c2418]">{name}</h1>
              <button type="button" onClick={() => setSettingsOpen(!settingsOpen)} aria-expanded={settingsOpen}
                aria-label="App settings" title="App settings"
                className="grid h-8 w-8 shrink-0 place-items-center rounded-lg text-[#754626] hover:bg-[#f4e3d1]">
                <BuilderIcon name="edit" />
              </button>
              {!!info?.versions.length && (
                <button type="button" aria-expanded={versionsOpen} onClick={() => setVersionsOpen(!versionsOpen)}
                  className="rounded-lg px-2 py-1 text-xs font-medium text-clay-800 hover:bg-[#f4e3d1]">
                  Versions
                </button>
              )}
              <span className="ml-auto inline-flex shrink-0 items-center gap-1.5 rounded-full bg-[#f3dfcb] px-2.5 py-1 text-xs font-semibold text-[#624020]">
                <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-[#a46230]" />
                {buildStatus === 'SUCCESS' && apk?.revisionId === version?.id ? 'Built' : 'Draft'}
              </span>
            </header>

            <div ref={conversation} className="min-h-0 flex-1 overflow-y-auto px-4 py-5 sm:px-5">
              {versionsOpen && info && (
                <div className="mb-4 flex flex-wrap items-end gap-2 rounded-xl border border-[#ead3bd] p-3">
                  <label className="min-w-0 flex-1 text-xs font-medium text-clay-900">
                    Project version
                    <select value={restoreId || info.version_id} onChange={(event) => setRestoreId(event.target.value)}
                      className="mt-1 block w-full rounded-lg border border-[#ead3bd] bg-white p-2">
                      {info.versions.map((entry) => (
                        <option key={entry.id} value={entry.id}>
                          {entry.number} · {entry.id === info.version_id ? 'Current' : entry.prompt}
                        </option>
                      ))}
                    </select>
                  </label>
                  <button type="button" disabled={!canSend || !restoreId || restoreId === info.version_id}
                    onClick={async () => {
                      if (await queueProjectAction({ action: 'restore', version_id: restoreId })) setVersionsOpen(false)
                    }}
                    className="rounded-lg bg-[#804925] px-3 py-2 text-xs font-semibold text-white disabled:opacity-50">
                    Restore
                  </button>
                </div>
              )}
              {settingsOpen && (
                <div className="mb-5 space-y-3 rounded-xl border border-[#ead3bd] bg-[#fffaf4] p-4">
                  <Input label="App name" value={appName} onChange={(event) => setAppName(event.target.value)}
                    maxLength={100} disabled={!!version || busy} placeholder="My Wally App" className="!py-2 text-sm" />
                  <Select label="Model" value={provider} onChange={(event) => setProvider(event.target.value as LLMProvider)}
                    options={[...LLM_PROVIDERS]} disabled={busy} className="!py-2 text-sm" />
                  <Input label="API key" type="password" autoComplete="off" value={apiKey}
                    onChange={(event) => setApiKey(event.target.value)} disabled={busy} className="!py-2 text-sm" />
                  {appId && apiClient.getProjectKey(appId) && (
                    <button type="button" className="text-xs text-clay-800 underline" onClick={async () => {
                      try {
                        await navigator.clipboard.writeText(apiClient.getProjectKey(appId) ?? '')
                        setKeyCopied(true)
                      } catch {
                        setActionError('Wally couldn’t copy the project key.')
                      }
                    }}>{keyCopied ? 'Project key copied' : 'Copy project access key'}</button>
                  )}
                </div>
              )}
              <ol className="space-y-5" aria-live="polite">
                {messages.map((message, index) => (
                  <li key={index} className="space-y-3">
                    <div className="relative ml-10 w-fit max-w-[calc(100%-2.5rem)] rounded-2xl bg-[#f4e1ce] px-4 py-3">
                      <span className="absolute -left-10 top-1 grid h-8 w-8 place-items-center rounded-full bg-[#efd5bd] text-[#89502d]">
                        <BuilderIcon name="user" />
                      </span>
                      <p className="sr-only">You</p>
                      <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-[#39271e]">{message.prompt}</p>
                    </div>
                    <div className="relative ml-10 w-fit max-w-[calc(100%-2.5rem)] rounded-2xl border border-[#f0dfcf] bg-[#faf0e3] px-4 py-3">
                      <span className="absolute -left-10 top-1 grid h-8 w-8 place-items-center rounded-full bg-[#a86e45] text-white">
                        <BuilderIcon name="wally" />
                      </span>
                      <p className="sr-only">Wally</p>
                      <p className={`whitespace-pre-wrap break-words text-sm leading-relaxed ${message.status === 'error' ? 'text-red-800' : 'text-[#523727]'}`}>
                        {message.status === 'pending' && (
                          <span aria-hidden="true" className="mr-2 inline-block h-3 w-3 animate-spin rounded-full border-2 border-clay-600 border-t-transparent align-middle" />
                        )}
                        {message.reply}
                      </p>
                    </div>
                  </li>
                ))}
              </ol>
            </div>

            <form onSubmit={(event) => { event.preventDefault(); void sendPrompt() }}
              className="shrink-0 border-t border-[#edd9c7] bg-[#fff7ee] p-3 sm:px-4">
              {dirtyCode && (
                <p className="mb-2 text-xs text-clay-800">Save or discard your Dart draft to continue.</p>
              )}
              {(widgetContext || referenced.length > 0) && (
                <div className="mb-2 flex flex-wrap gap-1" aria-label="Chat context">
                  {widgetContext && (
                    <span className="flex items-center gap-1 rounded-lg bg-[#f0dac5] px-2 py-1 text-xs text-clay-900">
                      {widgetContext.type}{staleContext ? ' · Select again' : ''}
                      {!staleContext && (
                        <select aria-label="Widget edit scope" className="rounded bg-[#fff8ef]" value={widgetContext.scope ?? ''}
                          onChange={(event) => setWidgetContext({ ...widgetContext, scope: (event.target.value || undefined) as ComposerSelection['scope'] })}>
                          <option value="">Selected widget</option>
                          <option value="instance">This instance</option>
                          <option value="shared">All instances</option>
                        </select>
                      )}
                      <button type="button" aria-label="Remove widget context" onClick={() => setWidgetContext(undefined)}>×</button>
                    </span>
                  )}
                  {referenced.map((asset) => (
                    <span key={asset.id} className="flex items-center gap-1 rounded-lg bg-[#f0dac5] px-2 py-1 text-xs text-clay-900">
                      {asset.name}
                      <button type="button" aria-label={`Remove ${asset.name}`} onClick={() => {
                        setAttachedAssets((current) => current.filter((id) => id !== asset.id))
                        setPrompt((current) => current.replace(assetMention(asset.name), ''))
                      }}>×</button>
                    </span>
                  ))}
                </div>
              )}
              {(attachmentsOpen || matchingAssets.length > 0) && (
                <ul aria-label={attachmentsOpen ? 'Attach an asset' : 'Asset suggestions'}
                  className="mb-1 max-h-36 overflow-auto rounded-lg border border-[#ead3bd] bg-[#fffaf4] p-1 text-xs text-clay-900">
                  {(attachmentsOpen ? library : matchingAssets).map((asset, index) => (
                    <li key={asset.id}>
                      <button type="button" className={`w-full rounded px-2 py-1.5 text-left hover:bg-[#f4e3d1] ${!attachmentsOpen && index === mentionIndex ? 'bg-[#f4e3d1]' : ''}`}
                        onMouseDown={(event) => event.preventDefault()}
                        onClick={() => attachmentsOpen ? attachAsset(asset) : chooseMention(asset)}>{asset.name}</button>
                    </li>
                  ))}
                  {attachmentsOpen && !library.length && (
                    <li><button type="button" className="px-2 py-1.5 underline" onClick={() => {
                      setAttachmentsOpen(false); setAssetsOpen(true); setMobilePanel('Workspace')
                    }}>Open the Assets panel</button></li>
                  )}
                </ul>
              )}
              <div className="flex items-end gap-2 rounded-2xl border border-[#dcbfa4] bg-[#fffaf4] p-1.5 focus-within:ring-2 focus-within:ring-clay-200 [&>div]:min-w-0 [&>div]:flex-1">
                {version && (
                  <button type="button" aria-label="Attach an asset" aria-expanded={attachmentsOpen}
                    className="grid h-10 w-8 shrink-0 place-items-center rounded text-clay-800 hover:bg-[#f4e3d1]"
                    onClick={() => setAttachmentsOpen(!attachmentsOpen)}><BuilderIcon name="attach" /></button>
                )}
                <Textarea ref={composerRef} aria-label={version ? 'Request a change' : 'Describe your app'} value={prompt}
                  disabled={analyzing || !!clarification}
                  onChange={(event) => {
                    setPrompt(event.target.value); setCursor(event.target.selectionStart); setMentionIndex(0)
                  }} onSelect={(event) => setCursor(event.currentTarget.selectionStart)} maxLength={PROMPT_MAX_LENGTH} rows={2}
                  onKeyDown={(event) => {
                    if (matchingAssets.length && !attachmentsOpen && !event.nativeEvent.isComposing) {
                      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
                        event.preventDefault()
                        const direction = event.key === 'ArrowDown' ? 1 : -1
                        setMentionIndex((index) => (index + direction + matchingAssets.length) % matchingAssets.length)
                        return
                      }
                      if ((event.key === 'Enter' || event.key === 'Tab') && !event.shiftKey) {
                        event.preventDefault()
                        chooseMention(matchingAssets[mentionIndex] ?? matchingAssets[0])
                        return
                      }
                      if (event.key === 'Escape') setCursor(0)
                    }
                    if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
                      event.preventDefault()
                      void sendPrompt()
                    }
                  }}
                  placeholder={version ? 'Ask about your app or request a change…' : 'Describe the app you want to build…'}
                  className="!block !border-0 !bg-transparent !px-2 !py-1.5 text-sm !shadow-none !ring-0"
                />
                <button type="submit" disabled={!canSend || !prompt.trim()}
                  aria-label={version ? 'Send' : 'Generate app'} title={version ? 'Send' : 'Generate app'}
                  className="ml-auto grid h-10 w-10 shrink-0 place-items-center rounded-xl bg-[#804925] text-white hover:bg-[#6a391f] disabled:cursor-not-allowed disabled:opacity-40">
                  <BuilderIcon name="send" className="h-5 w-5" />
                  <span className="sr-only">{version ? 'Send' : 'Generate app'}</span>
                </button>
              </div>
            </form>
          </section>

          <div
            role="separator"
            aria-label="Resize chat and workspace"
            aria-controls="builder-chat builder-preview"
            aria-orientation="vertical"
            aria-valuemin={MIN_CHAT_WIDTH}
            aria-valuemax={MAX_CHAT_WIDTH}
            aria-valuenow={chatWidth}
            aria-valuetext={`Chat width ${chatWidth}%`}
            tabIndex={0}
            title="Drag to resize or use the arrow keys. Double-click to reset."
            className={`group hidden touch-none cursor-col-resize items-center justify-center rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-clay-500 lg:flex ${resizing ? 'bg-clay-200' : 'hover:bg-clay-100'}`}
            onPointerDown={(event) => {
              const containerWidth = split.current?.getBoundingClientRect().width
              if (event.button !== 0 || !containerWidth || drag.current) return
              drag.current = { pointer: event.pointerId, start: event.clientX, containerWidth, chatWidth }
              event.currentTarget.setPointerCapture(event.pointerId)
              event.currentTarget.focus()
              setResizing(true)
            }}
            onPointerMove={(event) => {
              const start = drag.current
              if (start?.pointer !== event.pointerId) return
              resizeChat(start.chatWidth + (event.clientX - start.start) * 100 / start.containerWidth)
            }}
            onPointerUp={(event) => finishResize(event.pointerId)}
            onPointerCancel={(event) => finishResize(event.pointerId)}
            onLostPointerCapture={(event) => finishResize(event.pointerId)}
            onDoubleClick={() => resizeChat(DEFAULT_CHAT_WIDTH)}
            onKeyDown={(event) => {
              const nextWidth = {
                ArrowLeft: chatWidth - 2,
                ArrowRight: chatWidth + 2,
                Home: MIN_CHAT_WIDTH,
                End: MAX_CHAT_WIDTH,
              }[event.key]
              if (nextWidth === undefined) return
              event.preventDefault()
              resizeChat(nextWidth)
            }}
          >
            <span aria-hidden="true" className="h-11 w-1 rounded-full bg-[#c49975] group-hover:bg-[#9b6240]" />
          </div>

          <section id="builder-preview" aria-label="App workspace"
            className={`${mobilePanel === 'Workspace' ? 'flex' : 'hidden'} min-h-0 min-w-0 flex-col overflow-hidden rounded-2xl border border-[#ead3bd] bg-[#fbf0e4] lg:flex`}>
            <header className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[#edd9c7] bg-[#fff7ee] px-3 py-3 sm:px-4">
              <div role="group" aria-label="Workspace view" className="flex gap-1 rounded-2xl bg-[#f3e1cf] p-1">
                {(['Preview', 'Code'] as const).map((view) => (
                  <button key={view} type="button" aria-pressed={tab === view}
                    onClick={() => setTab(view)} className={tabClass(tab === view)}>
                    <BuilderIcon name={view === 'Preview' ? 'phone' : 'code'} />
                    {view}
                  </button>
                ))}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                {version && (
                  <button type="button" aria-expanded={assetsOpen} onClick={() => setAssetsOpen(!assetsOpen)}
                    className={tabClass(assetsOpen)}>Assets</button>
                )}
                {tab === 'Preview' && version && (
                  <>
                    <button type="button" aria-pressed={editMode} onClick={toggleVisualMode}
                      disabled={!editMode && (!canEditFrame || busy || dirtyCode)}
                      className={`${tabClass(editMode)} disabled:opacity-45`}>
                      <BuilderIcon name="edit" />
                      Edit Mode
                    </button>
                    {editMode && (
                      <div role="group" aria-label="Visual edit history" className="flex gap-2 text-xs">
                        {(['undo', 'redo'] as const).map((action) => (
                          <button key={action} type="button" disabled={!canSend || !info?.[`can_${action}`]}
                            onClick={() => { setSelectedWidget(undefined); void queueProjectAction({ action }) }}
                            className="rounded-md px-1.5 py-1 font-medium capitalize text-clay-800 hover:bg-[#f3e1cf] disabled:opacity-40">
                            {action}
                          </button>
                        ))}
                      </div>
                    )}
                  </>
                )}
                {buildStatus === 'SUCCESS' && apk && (
                  <a href={apiClient.getDownloadURL(apk.id)} download aria-label="Download APK" title="Download APK"
                    className="grid h-9 w-9 place-items-center rounded-xl text-[#754626] hover:bg-[#f3e1cf]">
                    <BuilderIcon name="download" className="h-5 w-5" />
                  </a>
                )}
                <button type="button" onClick={startBuild} disabled={!version || !canSend || building}
                  className="inline-flex items-center gap-2 rounded-xl bg-[#804925] px-3 py-2.5 text-sm font-semibold text-white hover:bg-[#6a391f] disabled:cursor-not-allowed disabled:opacity-45">
                  <BuilderIcon name="build" />
                  {createBuild.isPending ? 'Queueing…' : 'Build APK'}
                </button>
                <button type="button" aria-label="Close builder" onClick={onClose}
                  className="hidden h-9 w-9 place-items-center rounded-xl text-[#754626] hover:bg-[#f3e1cf] lg:grid">
                  <BuilderIcon name="close" />
                </button>
              </div>
            </header>

            {version && assetsOpen && (
              <AssetPanel appId={version.appId} revisionId={version.id} assets={library} busy={!canSend}
                loading={assets.isPending} error={assets.error} onRefresh={refreshAssets} onAttach={attachAsset}
                onEdit={(edit) => setLastAction({ id: edit.id, base: version.id, action: edit.action })}
                onUnlock={() => setUnlockOpen(true)} />
            )}
            {((lastAction && ['visual', 'code', 'undo', 'redo', 'asset_replace'].includes(lastAction.action) && lastTurn?.status === 'error') ||
                (actionError && (editMode || tab === 'Code'))) && (
              <p role="alert" className="shrink-0 border-b border-[#edd9c7] bg-[#fff7ee] px-4 py-2 text-sm text-red-800">
                {actionError || lastTurn?.reply}
              </p>
            )}
            {apk && (
              <div className="flex shrink-0 flex-wrap items-center gap-2 border-b border-[#edd9c7] bg-[#fffaf4] px-4 py-2 text-sm">
                <span className="font-medium text-clay-900">
                  {apk.revisionId === version?.id ? 'APK build' : 'APK for an earlier version'}
                </span>
                <span role="status" className={`rounded-full px-2 py-0.5 text-xs ${BUILD_STATUS_COLORS[buildStatus ?? 'QUEUED']}`}>
                  {build.error ? 'Status unavailable' : BUILD_STATUS_LABELS[buildStatus ?? 'QUEUED']}
                </span>
                {buildStatus === 'FAILED' && (
                  <details className="text-red-800">
                    <summary className="cursor-pointer">Build log</summary>
                    <pre className="mt-2 max-h-32 overflow-auto whitespace-pre-wrap break-words text-xs">
                      {logs.data?.error_log || 'Loading the build log…'}
                    </pre>
                  </details>
                )}
              </div>
            )}

            <div className="relative isolate flex min-h-0 flex-1 flex-col overflow-hidden bg-[radial-gradient(ellipse_at_48%_30%,#fff8ef_5%,#faeddf_72%,#f7e5d4_100%)] before:pointer-events-none before:absolute before:-bottom-[24%] before:-left-[16%] before:-z-10 before:h-[48%] before:w-[85%] before:rotate-[16deg] before:rounded-[50%] before:bg-[#efd7c1] after:pointer-events-none after:absolute after:-bottom-[25%] after:-right-[28%] after:-z-10 after:h-[55%] after:w-[94%] after:-rotate-[18deg] after:rounded-[50%] after:bg-[#efd7c1]/70">
              {tab === 'Preview' && (busy || updatingFrame) && (
                <p role="status" className="pointer-events-none absolute right-3 top-2 z-10 rounded-full border border-[#ead3bd] bg-[#fff8ef] px-3 py-1 text-xs text-clay-800 shadow-sm">
                  {updatingFrame ? 'Opening updated preview…' : workspace.isError && active
                    ? 'Reconnecting to check this request…' : active?.reply || 'Preparing your app…'}
                </p>
              )}
              <div hidden={tab !== 'Preview'}
                onClick={(event) => { if (event.target === event.currentTarget) setSelectedWidget(undefined) }}
                className={`relative min-h-0 flex-1 overflow-y-auto px-4 py-8 sm:px-6 ${resizing ? 'pointer-events-none' : ''}`}>
                {sessionRestored && Array.from(new Set([displayedId, version?.previewId].filter((id): id is string => !!id))).map((id) => {
                  const candidate = id === version?.previewId
                  const staging = candidate && updatingFrame
                  const framePreview = candidate ? preview : currentPreview
                  const widgets = framePreview.data?.visual_widgets ?? NO_WIDGETS
                  return (
                    <div key={id} aria-hidden={staging || undefined}
                      className={staging ? 'pointer-events-none absolute inset-0 overflow-hidden px-4 py-8 opacity-0 sm:px-6' : undefined}>
                      <FlutterPreview key={previewAttempts[id] ?? 0}
                        preview={framePreview} deviceFrame
                        interactive={!staging}
                        route={currentRoute}
                        onRouteChange={staging ? undefined : setCurrentRoute}
                        onFrameReady={candidate ? () => { setDisplayedId(id); setFailedPreview(undefined) } : undefined}
                        onFrameError={staging ? () => setFailedPreview(id) : undefined}
                        visual={{
                          enabled: editMode && tab === 'Preview' && Object.keys(widgets).length > 0,
                          disabled: !canSend || !candidate || staging,
                          widgets,
                          selectedId: selectedWidget,
                          onSelect: setSelectedWidget,
                          onChange: applyVisual,
                          onPrompt: (widget, metadata, repeated, useSite) => {
                            if (!version?.previewId || id !== version.previewId) return
                            setWidgetContext({ widget, type: metadata.type, repeated, use_site: useSite, version: version.id, preview: id })
                            openComposer()
                          },
                          onSource: (path) => {
                            setSourceTarget({ path, line: selectedWidget ? widgets[selectedWidget]?.line ?? 1 : 1 })
                            setTab('Code')
                          },
                        }} />
                    </div>
                  )
                })}
                {editMode && !busy && !updatingFrame && currentPreview.data?.status === 'ready' &&
                    !Object.keys(visualWidgets ?? NO_WIDGETS).length && (
                  <div className="mx-auto mt-3 w-fit rounded-md bg-[#fff7ee] px-3 py-2 text-sm text-clay-900">
                    {currentPreview.isFetching ? (
                      <p role="status">Checking for editable widgets…</p>
                    ) : currentPreview.error || visualWidgets === undefined ? (
                      <>
                        <p role="status">Wally couldn’t load editing data for this preview.</p>
                        <button type="button" className="underline" onClick={() => void currentPreview.refetch()}>
                          Check again
                        </button>
                      </>
                    ) : visualWidgets === null ? (
                      <>
                        <p role="status">This preview was built without editing data.</p>
                        <button type="button" disabled={!canSend} className="underline disabled:opacity-45"
                          onClick={() => void queueProjectAction({ action: 'preview' })}>
                          Prepare editable preview
                        </button>
                      </>
                    ) : (
                      <p role="status">This preview has no supported widgets. You can edit its Dart files in Code.</p>
                    )}
                  </div>
                )}
                {editMode && !busy && mapNeedsRefresh && (mapError || actionError) && (
                  <div className="mx-auto mt-3 w-fit rounded-md bg-[#fff7ee] px-3 py-2 text-sm text-clay-900">
                    {mapError && <p role="alert">{mapError}</p>}
                    <button type="button" className="underline" disabled={!canSend}
                      onClick={prepareEditorMap}>Retry editing data</button>
                  </div>
                )}
                {failedPreview && updatingFrame && (
                  <div className="relative z-10 mx-auto mb-3 w-fit rounded-lg bg-[#fff8ef] px-3 py-2 text-sm text-clay-900">
                    <p role="alert">The updated preview couldn’t load.</p>
                    <button type="button" className="underline" onClick={() => {
                      setCurrentRoute('')
                      setFailedPreview(undefined)
                      setPreviewAttempts((attempts) => ({ ...attempts, [failedPreview]: (attempts[failedPreview] ?? 0) + 1 }))
                    }}>Reload updated preview</button>
                    {preview.data?.live && (
                      <button type="button" disabled={!canSend} className="ml-3 underline disabled:opacity-45"
                        onClick={() => void queueProjectAction({ action: 'preview' })}>
                        Use compiled preview
                      </button>
                    )}
                  </div>
                )}
                {!displayedId && !version?.previewId && (
                  <div className="py-12 text-center text-sm text-clay-800">
                    <p role="status">{workspace.error?.message || info?.preview_failed || 'Your app preview will appear here.'}</p>
                    {version && !busy && (
                      <button type="button" className="mt-2 underline" onClick={() => queueProjectAction({
                        action: 'preview', ...(credentials.api_key ? credentials : {}),
                      })}>Retry preview</button>
                    )}
                  </div>
                )}
              </div>
              <div hidden={tab !== 'Code'} className="min-h-0 flex-1 overflow-auto p-4 sm:p-6">
                {version ? (
                  <ProjectSourceView appId={version.appId} revisionId={version.id} previewId={version.previewId}
                    buildId={apk?.id}
                    buildReady={buildStatus === 'SUCCESS'} active={tab === 'Code'}
                    filePath={sourcePath} onFilePath={setSourcePath} sourceTarget={sourceTarget}
                    draft={sourceDraft} onDraft={setSourceDraft}
                    onSave={saveCode} busy={busy} />
                ) : (
                  <p className="py-12 text-center text-sm text-clay-800">Your generated Dart code will appear here.</p>
                )}
              </div>
            </div>
          </section>
        </div>
      </div>
    </div>
  )
}
