'use client'

import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { APIError, apiClient } from '@/lib/api/client'

type ProjectScope = 'current' | 'apk'

export type SourceDraft = {
  path: string
  text: string
  original: string
  revisionId: string
}

type TreeNode = { name: string; path: string; children?: TreeNode[] }

function makeTree(paths: string[]) {
  const root: TreeNode[] = []
  const folders = new Map([['', root]])

  for (const path of Array.from(new Set(paths))) {
    const parts = path.split('/')
    const filename = parts.pop()
    if (!filename) continue

    let parent = ''
    for (const name of parts) {
      const folder = parent ? `${parent}/${name}` : name
      if (!folders.has(folder)) {
        const children: TreeNode[] = []
        folders.get(parent)?.push({ name, path: folder, children })
        folders.set(folder, children)
      }
      parent = folder
    }
    folders.get(parent)?.push({ name: filename, path })
  }

  folders.forEach((nodes) => {
    nodes.sort((a, b) => Number(!a.children) - Number(!b.children) || a.name.localeCompare(b.name))
  })
  return root
}

function FileTree({ paths, selected, onSelect }: {
  paths: string[]
  selected?: string
  onSelect?: (path: string) => void
}) {
  const tree = useMemo(() => makeTree(paths), [paths])
  const [expanded, setExpanded] = useState(() => new Set(selected?.split('/').slice(0, -1)
    .map((_, index, parts) => parts.slice(0, index + 1).join('/'))))

  function toggle(path: string) {
    setExpanded((current) => {
      const next = new Set(current)
      if (next.has(path)) next.delete(path)
      else next.add(path)
      return next
    })
  }

  function render(nodes: TreeNode[], depth = 0) {
    return (
      <ul>
        {nodes.map(({ name, path, children }) => {
          const open = expanded.has(path)
          const active = selected === path
          const style = { paddingInlineStart: 8 + depth * 14 }
          const row = 'flex min-w-0 items-center gap-1.5 py-1 pr-2 text-left font-mono text-xs'
          return (
            <li key={path}>
              {children ? (
                <>
                  <button type="button" aria-expanded={open} title={path} onClick={() => toggle(path)}
                    style={style} className={`${row} w-full font-semibold hover:bg-[#f3e1cf]`}>
                    <ExplorerIcon name="chevron" className={open ? 'rotate-90' : ''} />
                    <ExplorerIcon name="folder" />
                    <span className="truncate">{name}</span>
                  </button>
                  {open && render(children, depth + 1)}
                </>
              ) : onSelect ? (
                <button type="button" aria-current={active ? 'true' : undefined} title={path}
                  onClick={() => onSelect(path)} style={style}
                  className={`${row} w-full ${active ? 'bg-[#eed5bd] font-semibold text-clay-900' : 'hover:bg-[#f3e1cf]'}`}>
                  <ExplorerIcon name="file" className="ml-4" />
                  <span className="truncate">{name}</span>
                </button>
              ) : (
                <span className={row} style={style} title={path}>
                  <ExplorerIcon name="file" className="ml-4" />
                  <span className="break-all">{name}</span>
                </span>
              )}
            </li>
          )
        })}
      </ul>
    )
  }

  return render(tree)
}

function ExplorerIcon({ name, className = '' }: {
  name: 'chevron' | 'folder' | 'file'
  className?: string
}) {
  const paths = {
    chevron: 'm6 3 5 5-5 5',
    folder: 'M2 4h5l2 2h5v7H2z',
    file: 'M4 2h5l3 3v9H4zM9 2v4h3',
  }
  return (
    <svg aria-hidden="true" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.25"
      strokeLinecap="round" strokeLinejoin="round" className={`h-3.5 w-3.5 shrink-0 text-clay-700 ${className}`}>
      <path d={paths[name]} />
    </svg>
  )
}

function ProjectExportControls({ appId, revisionId }: { appId: string; revisionId: string }) {
  const [github, setGitHub] = useState(false)
  const [repository, setRepository] = useState('')
  const [branch, setBranch] = useState('main')
  const [token, setToken] = useState('')
  const [working, setWorking] = useState(false)
  const [result, setResult] = useState<{ message: string; url?: string; error?: boolean }>()
  const field = 'min-w-0 flex-1 rounded-md border border-[#dec2a9] bg-[#fffaf4] px-2 py-1.5 text-xs'
  const action = 'rounded-md bg-[#fffaf4] px-2 py-1.5 text-xs font-medium text-clay-900 disabled:opacity-50'

  async function exportProject(sync: boolean) {
    setWorking(true)
    setResult(undefined)
    try {
      if (sync) {
        const { sha, folder, changed } = await apiClient.syncAppToGitHub(appId, revisionId, repository, branch, token)
        setResult({
          message: changed ? `Synced to ${folder}` : 'GitHub is already up to date.',
          url: `https://github.com/${repository}/tree/${sha}/${folder}`,
        })
      } else {
        const url = URL.createObjectURL(await apiClient.downloadAppSource(appId, revisionId))
        const link = document.createElement('a')
        link.href = url
        link.download = 'wally-flutter-project.zip'
        link.click()
        window.setTimeout(() => URL.revokeObjectURL(url), 1000)
      }
    } catch (error) {
      setResult({ message: error instanceof Error ? error.message : 'Wally couldn’t export the project.', error: true })
    } finally {
      setWorking(false)
      if (sync) setToken('')
    }
  }

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap gap-2">
        <button type="button" className={action} disabled={working} onClick={() => void exportProject(false)}>Download source ZIP</button>
        <button type="button" className={action} aria-expanded={github} onClick={() => setGitHub(!github)}>Sync to GitHub</button>
      </div>
      {github && (
        <form className="flex flex-wrap gap-2" onSubmit={(event) => { event.preventDefault(); void exportProject(true) }}>
          <input className={field} aria-label="GitHub repository" placeholder="owner/repository" required
            value={repository} onChange={(event) => setRepository(event.target.value.trim())} />
          <input className={field} aria-label="Existing GitHub branch" placeholder="Existing branch" required
            value={branch} onChange={(event) => setBranch(event.target.value.trim())} />
          <input className={field} aria-label="GitHub access token" placeholder="GitHub token" required type="password" autoComplete="off"
            value={token} onChange={(event) => setToken(event.target.value.trim())} />
          <button className={action} disabled={working}>{working ? 'Working…' : 'Sync project'}</button>
        </form>
      )}
      {result && (
        <p role={result.error ? 'alert' : 'status'} className={`text-xs ${result.error ? 'text-red-800' : 'text-clay-900'}`}>
          {result.message}{result.url && <> · <a href={result.url} target="_blank" rel="noreferrer" className="underline">View on GitHub</a></>}
        </p>
      )}
    </div>
  )
}

export function ProjectSourceView({
  appId, revisionId, previewId, buildId, buildReady, active, filePath, onFilePath, sourceTarget,
  draft, onDraft, onSave, busy,
}: {
  appId: string
  revisionId: string
  previewId: string | null
  buildId?: string
  buildReady: boolean
  active: boolean
  filePath: string
  onFilePath: (path: string) => void
  sourceTarget?: { path: string; line: number }
  draft?: SourceDraft
  onDraft: (draft?: SourceDraft) => void
  onSave: (draft: SourceDraft) => void
  busy: boolean
}) {
  const sourceView = useRef<HTMLPreElement>(null)
  const [choice, setChoice] = useState<{ buildId: string; scope: ProjectScope }>()
  const completedBuild = buildReady ? buildId : undefined
  const scope = completedBuild
    ? (choice?.buildId === completedBuild ? choice.scope : 'current')
    : 'current'

  const project = useQuery({
    queryKey: scope === 'apk'
      ? ['flutter-project', 'apk', completedBuild]
      : ['flutter-project', 'app', appId, revisionId, previewId, buildId],
    queryFn: () => scope === 'apk' && completedBuild
      ? apiClient.getBuildProject(completedBuild)
      : apiClient.getAppProject(appId, revisionId),
    enabled: active,
    staleTime: Infinity,
    retry: (count, error) => count < 1 && !(error instanceof APIError && error.status === 404),
  })
  const files = project.data?.files
  const paths = useMemo(() => files?.map((entry) => entry.path) ?? [], [files])
  const file = files?.find((entry) => entry.path === filePath)
    ?? files?.find((entry) => entry.path === 'lib/main.dart')
    ?? files?.[0]
  useEffect(() => {
    if (!sourceTarget) return
    onFilePath(sourceTarget.path)
    if (completedBuild) setChoice({ buildId: completedBuild, scope: 'current' })
  }, [sourceTarget, completedBuild, onFilePath])

  useEffect(() => {
    if (active && sourceTarget?.path === file?.path) {
      sourceView.current?.querySelector('[data-source-location]')?.scrollIntoView({ block: 'nearest' })
    }
  }, [active, file?.path, sourceTarget])

  const canEdit = scope === 'current' && !!file?.path.startsWith('lib/') && file.path.endsWith('.dart')
  const editing = scope === 'current' && draft?.path === file?.path ? draft : undefined
  const staleDraft = !!editing && editing.revisionId !== revisionId
  const focused = file?.path === sourceTarget?.path ? sourceTarget?.line : undefined
  const lines = focused && file?.text != null ? file.text.split('\n') : undefined
  const filename = file?.path.split('/').at(-1)
  const isPng = filename?.endsWith('.png')
  const binary = file?.base64 && `data:${isPng ? 'image/png' : 'application/octet-stream'};base64,${file.base64}`

  return (
    <section aria-label="Flutter project source" className="min-w-0 overflow-hidden rounded-xl border border-[#e8cdb3] bg-[#fffaf4]">
      <header className="space-y-3 border-b border-[#e8cdb3] bg-[#f3e1cf] p-3 sm:px-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="font-sans text-sm font-semibold text-clay-900">Flutter project</h2>
          {completedBuild && (
            <div role="group" aria-label="Project version" className="flex rounded-lg bg-[#fffaf4] p-0.5">
              {(['current', 'apk'] as const).map((option) => (
                <button key={option} type="button" aria-pressed={scope === option}
                  onClick={() => setChoice({ buildId: completedBuild, scope: option })}
                  className={`rounded-md px-2 py-1 text-xs font-medium ${scope === option ? 'bg-[#804925] text-white' : 'text-clay-800'}`}>
                  {option === 'current' ? 'Current source' : 'Built APK'}
                </button>
              ))}
            </div>
          )}
        </div>
        {scope === 'current' && <ProjectExportControls appId={appId} revisionId={revisionId} />}
      </header>

      {project.isPending && <p role="status" className="p-4 text-sm text-clay-800">Loading project files…</p>}
      {project.error && (
        <div className="p-4 text-sm text-clay-900">
          <p role="alert">{project.error.message}</p>
          {scope === 'apk' && completedBuild && (
            <button type="button" className="mt-2 underline" onClick={() => setChoice({ buildId: completedBuild, scope: 'current' })}>
              View current source
            </button>
          )}
        </div>
      )}
      {file && (
        <div className="[container-type:inline-size]">
          <div className="grid min-w-0 [@container_(min-width:30rem)]:grid-cols-[minmax(10rem,33%)_minmax(0,1fr)]">
            <nav aria-label="Project files"
              className="max-h-52 min-w-0 overflow-auto border-b border-[#e8cdb3] bg-[#fcf0e3] pb-2 text-clay-900 [@container_(min-width:30rem)]:max-h-[62vh] [@container_(min-width:30rem)]:border-b-0 [@container_(min-width:30rem)]:border-r">
              <p className="sticky top-0 z-10 border-b border-[#eedbc8] bg-[#fcf0e3] px-3 py-2 text-xs font-semibold uppercase tracking-wide text-clay-800">
                Explorer
              </p>
              <div className="w-max min-w-full">
                <FileTree paths={paths} selected={file.path} onSelect={onFilePath} />
              </div>
            </nav>
            <div className="flex max-h-[62vh] min-w-0 flex-col">
              <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[#eedbc8] bg-[#fff7ed] px-4 py-2 text-xs text-clay-900">
                <p title={file.path} className="truncate font-mono">{file.path}</p>
                <div className="flex gap-3">
                  {editing ? (
                    <>
                      <button type="button" className="underline disabled:opacity-40"
                        disabled={busy || staleDraft || editing.text === editing.original}
                        onClick={() => onSave(editing)}>Save Dart</button>
                      <button type="button" className="underline disabled:opacity-40"
                        disabled={busy} onClick={() => onDraft()}>Discard draft</button>
                    </>
                  ) : draft ? (
                    <button type="button" className="underline" onClick={() => {
                      if (completedBuild) setChoice({ buildId: completedBuild, scope: 'current' })
                      onFilePath(draft.path)
                    }}>Open Dart draft</button>
                  ) : canEdit && file.text != null && (
                    <button type="button" className="underline disabled:opacity-40" disabled={busy}
                      onClick={() => onDraft({ path: file.path, text: file.text!, original: file.text!, revisionId })}>Edit Dart</button>
                  )}
                </div>
              </div>
              {staleDraft && (
                <p role="status" className="px-4 py-2 text-xs text-clay-800">
                  This draft is based on an earlier version. Copy your changes before discarding it.
                </p>
              )}
              {editing ? (
                <textarea aria-label={`Dart source for ${file.path}`} autoFocus spellCheck={false}
                  className="min-h-[40vh] w-full resize-y bg-[#fffaf4] px-4 py-3 font-mono text-xs leading-relaxed text-ink-900"
                  value={editing.text} readOnly={busy || staleDraft}
                  onChange={(event) => onDraft({ ...editing, text: event.target.value })} />
              ) : file.text != null && (
                <pre ref={sourceView} className="overflow-auto px-4 py-3 font-mono text-xs leading-relaxed text-ink-900">
                  <code>{lines && focused ? lines.map((line, index) => (
                    <span key={index} data-source-location={index + 1 === focused ? true : undefined}
                      className={index + 1 === focused ? 'bg-[#f0d8c0]' : undefined}>
                      {line}{index < lines.length - 1 ? '\n' : ''}
                    </span>
                  )) : file.text}</code>
                </pre>
              )}
              {binary && (
                <div className="space-y-3 overflow-auto p-4 text-sm text-clay-900">
                  {isPng && <img src={binary} alt={filename} className="h-auto max-h-48 max-w-full rounded-lg" />}
                  <a href={binary} download={filename} className="font-medium underline">Download file</a>
                </div>
              )}
            </div>
          </div>
        </div>
      )}
      {!!project.data?.apk_entries?.length && (
        <details className="border-t border-[#e8cdb3] p-4 text-sm text-clay-900">
          <summary className="cursor-pointer font-medium">Files inside the APK ({project.data.apk_entries.length})</summary>
          <div className="mt-2 max-h-64 overflow-auto rounded-lg border border-[#e8cdb3] bg-[#fcf0e3] py-1">
            <FileTree paths={project.data.apk_entries} />
          </div>
        </details>
      )}
    </section>
  )
}
