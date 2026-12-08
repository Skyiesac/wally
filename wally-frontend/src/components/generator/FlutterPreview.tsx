'use client'

import { useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { apiClient } from '@/lib/api/client'
import { VisualPreviewEditor, type VisualControls } from './VisualPreviewEditor'
import type { ReactNode } from 'react'
import type { PreviewTextRange } from '@/lib/api/types'

const unavailable = 'Flutter preview is unavailable.'

export function useFlutterPreview(id?: string, refreshingMap = false) {
  const { data, isPending, isFetching, error, refetch } = useQuery({
    queryKey: ['flutter-preview', id],
    enabled: !!id,
    queryFn: () => apiClient.getPreview(id!),
    refetchInterval: (query) => {
      const data = query.state.data
      if (data?.status === 'pending' || (refreshingMap && data?.visual_map_needs_refresh)) return 2000
      return data?.live ? 15000 : false
    },
    // Keep the exact source used by the editor even if the server later expires the preview.
    staleTime: (query) => query.state.data?.generated_code ? Infinity : 0,
    retry: 1,
  })
  return { id, data, error, isFetching, refetch, waiting: !!id && !error && (isPending || data?.status === 'pending') }
}

function PreviewFrame({
  id,
  ranges,
  deviceFrame,
  onTextChange,
  onEditingChange,
  route,
  onRouteChange,
  onFrameReady,
  onFrameError,
  interactive,
  visual,
}: {
  id: string
  ranges?: PreviewTextRange[] | null
  deviceFrame: boolean
  onTextChange?: (range: PreviewTextRange, value: string) => void
  onEditingChange?: (editing: boolean) => void
  route?: string
  onRouteChange?: (route: string) => void
  onFrameReady?: () => void
  onFrameError?: () => void
  interactive: boolean
  visual?: VisualControls
}) {
  const iframe = useRef<HTMLIFrameElement>(null)
  const initialRoute = useRef(route)
  const frameEvents = useRef({ onFrameReady, onFrameError, onRouteChange })
  frameEvents.current = { onFrameReady, onFrameError, onRouteChange }
  const [status, setStatus] = useState<'loading' | 'ready' | 'unavailable'>('loading')
  const [editing, setEditing] = useState(false)
  const [loadAttempt, setLoadAttempt] = useState(0)

  useEffect(() => {
    const timeout = window.setTimeout(() => {
      setStatus('unavailable')
      frameEvents.current.onFrameError?.()
    }, 30000)
    const onMessage = (event: MessageEvent) => {
      if (event.source !== iframe.current?.contentWindow) return
      if (event.data === 'wally-flutter-preview-ready') {
        window.clearTimeout(timeout)
        setStatus('ready')
        frameEvents.current.onFrameReady?.()
      } else if (event.data?.type === 'wally-preview-route' && typeof event.data.hash === 'string') {
        const hash = event.data.hash
        if (hash === '' || (hash.startsWith('#/') && hash.length <= 1000)) {
          frameEvents.current.onRouteChange?.(hash)
        }
      }
    }
    window.addEventListener('message', onMessage)
    return () => {
      window.clearTimeout(timeout)
      window.removeEventListener('message', onMessage)
    }
  }, [loadAttempt])

  useEffect(() => {
    if (!onTextChange || !ranges?.length) return
    const onMessage = (event: MessageEvent) => {
      if (event.source !== iframe.current?.contentWindow ||
          event.data?.type !== 'wally-preview-text' ||
          typeof event.data.value !== 'string') return
      const range = ranges.find((candidate) => candidate.start === event.data.start)
      if (range) onTextChange(range, event.data.value)
    }
    window.addEventListener('message', onMessage)
    return () => window.removeEventListener('message', onMessage)
  }, [onTextChange, ranges])

  const sendCommand = (command: 'enable' | 'disable' | 'undo' | 'cancel') => {
    iframe.current?.contentWindow?.postMessage({ type: 'wally-preview-text-command', command }, '*')
  }

  const toggleEditing = () => {
    sendCommand(editing ? 'disable' : 'enable')
    setEditing(!editing)
    onEditingChange?.(!editing)
  }

  const renderFrame = (overlay?: ReactNode) => (
      <div className={status === 'loading' ? 'invisible absolute pointer-events-none' :
        deviceFrame ? 'mx-auto max-w-[min(365px,max(240px,calc((100dvh-170px)/2)))] overflow-hidden rounded-[2.2rem] border-[7px] border-[#241a15] bg-white ring-2 ring-[#a97854] shadow-[0_20px_44px_rgba(91,53,31,0.25)]' : undefined}>
        {deviceFrame && <div aria-hidden="true" className="relative h-3 bg-[#241a15] after:absolute after:left-1/2 after:top-0 after:h-1.5 after:w-9 after:-translate-x-1/2 after:rounded-full after:bg-[#554032]" />}
        <div className="relative">
          <iframe
            key={loadAttempt}
            ref={iframe}
            title="Flutter app preview"
            tabIndex={interactive && !visual?.enabled ? undefined : -1}
            sandbox="allow-scripts"
            src={apiClient.getPreviewURL(id) + (initialRoute.current ?? '')}
            className={deviceFrame ? 'block aspect-[9/18] w-full bg-white' :
              'mx-auto block h-[680px] w-full max-w-[390px] rounded-xl border border-earth-200 bg-white'}
          />
          {overlay}
        </div>
      </div>
  )

  if (status === 'unavailable') return (
    <>
      <p role="status">The preview built successfully, but it couldn’t load in your browser.</p>
      <button type="button" className="mt-2 text-clay-700 underline" onClick={() => {
        setStatus('loading')
        setLoadAttempt((attempt) => attempt + 1)
      }}>
        Reload preview
      </button>
    </>
  )

  return (
    <>
      {status === 'loading' && <p role="status">Loading Flutter preview…</p>}
      {status === 'ready' && !!ranges?.length && onTextChange && (
        <div className={`mb-3 flex flex-wrap items-center gap-3 ${deviceFrame ? 'justify-center' : ''}`}>
          <button type="button" className="text-clay-800 font-medium underline" onClick={toggleEditing}>
            {editing ? 'Done editing' : 'Edit text'}
          </button>
          {editing && (
            <>
              <button type="button" className="text-clay-700 underline" onClick={() => sendCommand('undo')}>Undo</button>
              <button type="button" className="text-clay-700 underline" onClick={() => sendCommand('cancel')}>Cancel current edit</button>
              <p className={deviceFrame ? 'w-full text-center' : 'w-full'}>Click a text label in the preview to edit it.</p>
            </>
          )}
        </div>
      )}
      {visual ? (
        <VisualPreviewEditor iframe={iframe} controls={visual} frame={renderFrame} interactive={interactive && status === 'ready'} />
      ) : renderFrame()}
    </>
  )
}

export function FlutterPreview({
  preview,
  submitting = false,
  submissionError,
  finalBuild = false,
  deviceFrame = false,
  onRetry,
  onTextChange,
  onEditingChange,
  route,
  onRouteChange,
  onFrameReady,
  onFrameError,
  interactive = true,
  visual,
}: {
  preview: ReturnType<typeof useFlutterPreview>
  submitting?: boolean
  submissionError?: string
  finalBuild?: boolean
  deviceFrame?: boolean
  onRetry?: () => void
  onTextChange?: (range: PreviewTextRange, value: string) => void
  onEditingChange?: (editing: boolean) => void
  route?: string
  onRouteChange?: (route: string) => void
  onFrameReady?: () => void
  onFrameError?: () => void
  interactive?: boolean
  visual?: VisualControls
}) {
  const { id, data, error } = preview
  const waiting = submitting || preview.waiting

  return (
    <section className={deviceFrame ? 'text-center text-sm text-clay-800' :
      'rounded-xl border border-earth-200 bg-white/60 p-4 text-sm text-ink-600'}>
      {!deviceFrame && (
        <>
          <h3 className="font-semibold text-clay-900">{finalBuild ? 'Build preview' : 'Draft preview'}</h3>
          <p className="mb-3">Rendered by Flutter in your browser. Android may display some details differently.</p>
        </>
      )}
      {id && data?.status === 'ready' ? (
        <>
          {data.generated_code && <p role="status" className={deviceFrame ? 'mb-3' : undefined}>Wally fixed an issue in the generated app.</p>}
          <PreviewFrame
            key={id}
            id={id}
            ranges={data.text_ranges}
            deviceFrame={deviceFrame}
            onTextChange={onTextChange}
            onEditingChange={onEditingChange}
            route={route}
            onRouteChange={onRouteChange}
            onFrameReady={onFrameReady}
            onFrameError={onFrameError}
            interactive={interactive}
            visual={visual}
          />
        </>
      ) : (
        <>
          <p role="status">{submissionError || error?.message || data?.message ||
            (waiting ? 'Preparing Flutter preview…' : unavailable)}</p>
          {!waiting && data?.can_retry !== false && onRetry && (
            <button type="button" onClick={onRetry} className="mt-2 text-clay-700 underline">
              Retry preview
            </button>
          )}
        </>
      )}
    </section>
  )
}
